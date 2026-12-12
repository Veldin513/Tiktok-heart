"""Use the desktop pipe and real processes with temporary, offline stand-ins."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request, urlopen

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


def test_dispatcher_continues_after_desktop_exit(tmp_path):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    (tmp_path / 'app_shell').mkdir()
    shutil.copyfile(ROOT / 'app_shell/server.py', tmp_path / 'app_shell/server.py')
    (tmp_path / 'scripts').mkdir()
    shutil.copyfile(ROOT / 'scripts/worker_queue_runner.py', tmp_path / 'scripts/worker_queue_runner.py')
    adapter.profiles_path.write_text(json.dumps({key: [{'name': key, 'url': '@' + key}] for key in ['one', 'two']}))
    adapter.update_control_state({'active_profile': 'one'})
    adapter.main_script_path.parent.mkdir(exist_ok=True)
    adapter.main_script_path.write_text(
        "import sys,time\nfrom pathlib import Path\n"
        "with open('started', 'a') as f: f.write(sys.argv[1]+'\\n')\n"
        "if sys.argv[1]=='one':\n"
        "    for _ in range(400):\n"
        "        if Path('done').exists(): break\n"
        "        time.sleep(0.05)\n")
    try:
        with desktop(adapter) as action:
            assert action('start_worker')['running']
            wait_until(lambda: (tmp_path / 'started').exists())
            url = json.loads((adapter.control_dir / 'app_shell_server.json').read_text())['url']
            revision = adapter.get_profile_overview('two', compact=True)['launch_revision']
            payload = {'action': 'start', 'profile_key': 'two', 'launch_revision': revision}
            request = Request(url + 'api/profile-action', data=json.dumps(payload).encode(),
                              headers={'Content-Type': 'application/json'})
            with urlopen(request, timeout=10) as response:
                assert json.load(response)['data']['queued']
        assert adapter.get_worker_status().running
        assert (tmp_path / 'started').read_text().splitlines() == ['one']
        (tmp_path / 'done').touch()
        wait_until(lambda: bool(adapter.worker_queue().read()['history']))
        assert (tmp_path / 'started').read_text().splitlines() == ['one', 'two']
        assert not adapter.worker_queue().read()['waiting']
        assert not adapter.get_worker_status().running
    finally:
        (tmp_path / 'done').touch()
