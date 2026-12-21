"""Use the desktop pipe and real processes with temporary, offline stand-ins."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.request import Request, urlopen

import psutil
import pytest

from yara_app.auth_flow import record_session_validation
from yara_app.project_adapter import ProjectAdapter

ROOT = Path(__file__).resolve().parents[1]


def wait_until(condition):
    deadline = time.monotonic() + 10
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f'Timed out waiting for {condition}')
        time.sleep(0.05)


@contextmanager
def desktop(adapter):
    root = adapter.base_dir
    state = adapter.control_dir / 'app_shell_server.json'
    lock = adapter.control_dir / 'app_shell_server.lock'
    state.unlink(missing_ok=True)
    env = dict(os.environ, YARA_BASE_DIR=str(root), PYTHONPATH=str(ROOT), TG_DISABLE_NOTIFICATIONS='1')
    with subprocess.Popen(
        [sys.executable, str(root / 'app_shell/server.py'), '--desktop', '--port', '5980'],
        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        **adapter._windows_subprocess_kwargs(),
    ) as backend:
        try:
            wait_until(lambda: state.exists() and state.stat().st_size or backend.poll() is not None)
            assert backend.poll() is None
            url = json.loads(state.read_text(encoding='utf-8'))['url']

            def action(name):
                request = Request(url + 'api/action', data=json.dumps({'action': name}).encode(),
                                  headers={'Content-Type': 'application/json'})
                with urlopen(request, timeout=15) as response:
                    return json.load(response)['data']

            yield action
        finally:
            backend.stdin.close()
            try:
                assert backend.wait(timeout=10) == 0
            except subprocess.TimeoutExpired:
                backend.kill()
                raise
            assert not lock.exists()


def test_window_close_reopen_and_stop_with_offline_children(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    (tmp_path / 'app_shell').mkdir()
    shutil.copyfile(ROOT / 'app_shell/server.py', tmp_path / 'app_shell/server.py')
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts/worker_queue_runner.py').write_text(
        "from pathlib import Path\nPath('unexpected-dispatch').touch()\n")
    adapter.telegram_config_path.write_text(json.dumps({'token': 'dummy', 'allowed_chat_ids': [1]}))
    adapter.main_script_path.parent.mkdir(exist_ok=True)
    adapter.main_script_path.write_text(
        "import time\nfrom pathlib import Path\nPath('worker-ready').touch()\n"
        "for _ in range(600):\n"
        "    if Path('done').exists(): break\n"
        "    time.sleep(0.05)\n")
    adapter.telegram_script_path.write_text(
        "import time\nfrom pathlib import Path\nfrom yara_app.project_adapter import ProjectAdapter\n"
        "ProjectAdapter(Path.cwd()).start_worker()\n"
        "with open('bot-starts', 'a') as f: f.write('x')\n"
        "time.sleep(30)\n")
    try:
        with desktop(adapter) as action:
            bot = action('start_telegram')
            wait_until(lambda: (tmp_path / 'worker-ready').exists())
            worker = adapter.get_worker_status()
            assert worker.running
        assert adapter.get_worker_status().pid == worker.pid
        assert adapter.get_telegram_bot_status().pid == bot['pid']
        # A long-running bot must not prevent log rotation on Windows.
        log = adapter.telegram_log_path
        log.write_text('before', encoding='utf-8')
        rotated = log.with_name(log.name + '.1')
        log.replace(rotated)
        assert rotated.read_text(encoding='utf-8') == 'before'
        adapter.worker_queue().enqueue_locked(adapter.get_profiles()[0])
        with desktop(adapter) as action:
            assert action('start_telegram')['pid'] == bot['pid']
            assert not action('stop_telegram')['running']
            assert not adapter.get_telegram_bot_status().running
            assert adapter.get_worker_status().pid == worker.pid
            (tmp_path / 'done').touch()
            wait_until(lambda: not adapter.get_worker_status().running)
            assert not action('stop_all')['worker']['running']
        assert (tmp_path / 'bot-starts').read_text() == 'x'
        assert not (tmp_path / 'unexpected-dispatch').exists()
        assert not adapter.worker_queue().read()['waiting']
        assert not adapter.get_control_state()['stop_requested']
    finally:
        (tmp_path / 'done').touch()
        if adapter.get_telegram_bot_status().running:
            adapter.stop_telegram_bot()


def test_close_during_stop_finishes_the_request_and_releases_the_next_run(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    (tmp_path / 'app_shell').mkdir()
    shutil.copyfile(ROOT / 'app_shell/server.py', tmp_path / 'app_shell/server.py')
    adapter.main_script_path.parent.mkdir(exist_ok=True)
    adapter.main_script_path.write_text(
        "import json,time\nfrom pathlib import Path\n"
        "for _ in range(500):\n"
        "    if json.loads(Path('control/control_state.json').read_text())['stop_requested']:\n"
        "        time.sleep(0.85)\n"
        "        break\n"
        "    time.sleep(0.03)\n")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with desktop(adapter) as action:
            assert action('start_worker')['running']
            pending = pool.submit(action, 'stop_all')
            wait_until(lambda: adapter.get_control_state()['stop_requested'])
        assert not pending.result(timeout=2)['worker']['running']
    state = adapter.get_control_state()
    assert not state['stop_requested'] and not state['last_run_pid']
    assert not state['paused']


def enqueue_profile(adapter, key):
    url = json.loads((adapter.control_dir / 'app_shell_server.json').read_text())['url']
    revision = adapter.get_profile_overview(key, compact=True)['launch_revision']
    payload = {'action': 'start', 'profile_key': key, 'launch_revision': revision}
    request = Request(url + 'api/profile-action', data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=10) as response:
        assert json.load(response)['data']['queued']


def resource_sample(process):
    assert process.is_running()
    cpu = process.cpu_times()
    io = process.io_counters()
    return dict(cpu=cpu.user + cpu.system, reads=io.read_count, writes=io.write_count,
                rss=process.memory_info().rss, threads=process.num_threads())


@pytest.mark.parametrize('exit_code', [0, 42], ids=['missing-result', 'crash'])
def test_dispatcher_continues_after_desktop_exit(tmp_path, exit_code):
    """Set HEART_QA_IDLE_SECONDS=10800 and use -s -k crash for a three-hour run."""
    seconds = int(os.getenv('HEART_QA_IDLE_SECONDS', '1')) if exit_code else 0
    assert 0 <= seconds <= 86400
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    (tmp_path / 'app_shell').mkdir()
    shutil.copyfile(ROOT / 'app_shell/server.py', tmp_path / 'app_shell/server.py')
    (tmp_path / 'scripts').mkdir()
    runner = Path('scripts/worker_queue_runner.py')
    # Record only our temporary dispatcher's PID, without enumerating other processes.
    # Exercise the two-hour warning in the short test too, after both enqueue events.
    fast_warning = exit_code and 0 < seconds < 7200
    hook = "    import os\n    Path('dispatcher.pid').write_text(str(os.getpid()))\n"
    if fast_warning:
        hook += "    import yara_app.worker_queue as queue\n    queue.LONG_RUN_SECONDS = 1\n"
    (tmp_path / runner).write_text((ROOT / runner).read_text(encoding='utf-8').replace(
        '    main()\n', hook + '    main()\n'
    ), encoding='utf-8')
    profiles = ['one', 'two', 'three']
    adapter.profiles_path.write_text(json.dumps({key: [{'name': key, 'url': '@' + key}] for key in profiles}))
    adapter.update_control_state({'active_profile': 'one'})
    for key in profiles[1:]:
        root = adapter._bot_profile_root(key)
        marker = root / 'browser/user_data/Default/Network/Cookies'
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        record_session_validation(root / 'state', valid=True, source='test')
    adapter.main_script_path.parent.mkdir(exist_ok=True)
    with ExitStack() as stack:
        # EOF releases the worker even if the test process dies during the long wait.
        listener = stack.enter_context(socket.socket())
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        listener.settimeout(10)
        adapter.main_script_path.write_text(
            "import json,os,socket,sys,time\nfrom pathlib import Path\n"
            "key = sys.argv[1]\n"
            "with open('started', 'a') as f: f.write(key+'\\n')\n"
            "if key == 'one':\n"
            f"    with socket.create_connection({listener.getsockname()!r}, timeout={seconds + 60}) as conn:\n"
            "        conn.recv(1)\n"
            "elif key == 'two':\n"
            "    time.sleep(0.2)\n"
            f"    os._exit({exit_code})\n"
            "else:\n"
            "    rid = next(a.split('=', 1)[1] for a in sys.argv if a.startswith('--queue-run-id='))\n"
            "    state = Path('profiles') / key / 'artifacts' / 'run_state.json'\n"
            "    state.parent.mkdir(parents=True, exist_ok=True)\n"
            "    state.write_text(json.dumps(dict(profile_name=key, run_id=rid, status='skipped', completed_at=time.time())))\n"
        )
        with desktop(adapter) as action:
            assert action('start_worker')['running']
            stack.enter_context(listener.accept()[0])
            for key in profiles[1:]:
                enqueue_profile(adapter, key)
        pid_file = tmp_path / 'dispatcher.pid'
        wait_until(lambda: pid_file.exists() and pid_file.stat().st_size)
        dispatcher = psutil.Process(int(pid_file.read_text()))
        status = adapter.get_worker_status()
        assert status.running and status.pid
        worker = psutil.Process(status.pid)
        if seconds:
            processes = {'dispatcher': dispatcher, 'worker': worker}
            before = {name: resource_sample(p) for name, p in processes.items()}
            time.sleep(seconds)
            for name, process in processes.items():
                sample = resource_sample(process)
                print(name, seconds, {k: round(v - before[name][k], 4) for k, v in sample.items()}, flush=True)
        journal = adapter.common_logs_dir / 'worker_queue.log'
        if fast_warning or seconds > 7201:
            wait_until(lambda: 'более двух часов' in journal.read_text(encoding='utf-8'))
        text = journal.read_text(encoding='utf-8')
        for key in profiles[1:]:
            assert text.count(f'Профиль {key} добавлен в очередь') == 1
        assert text.count('более двух часов') <= 1
        assert (tmp_path / 'started').read_text().splitlines() == ['one']
        assert [item['profile'] for item in adapter.worker_queue().read()['waiting']] == profiles[1:]
    wait_until(lambda: len(adapter.worker_queue().read()['history']) == 2)
    dispatcher.wait(timeout=10)
    assert (tmp_path / 'started').read_text().splitlines() == profiles
    queue = adapter.worker_queue().read()
    interrupted, skipped = queue['history']
    assert interrupted['profile'] == 'two' and interrupted['status'] == 'interrupted'
    if os.name == 'nt':
        assert interrupted['exit_code'] == exit_code
    assert skipped['profile'] == 'three' and skipped['run_status'] == 'skipped'
    assert not queue['waiting'] and not queue['current']
    assert not adapter.get_worker_status().running
