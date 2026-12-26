"""A skipped send must promptly release controls even with auto-refresh off."""
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app_shell.server import AppShellHandler
from tests import BROWSERS
from tests.support.desktop import desktop_page
from yara_app.project_adapter import ProjectAdapter, WorkerStatus
from yara_app.worker_queue import WorkerQueue


@pytest.fixture
def worker_page(monkeypatch):
    if not BROWSERS.exists():
        pytest.skip('local Chromium not installed')
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(3500)
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('state.autoRefresh = false')
        diag['profiles']['items'][0]['target_count'] = 1
        diag['worker'] = {'running': True, 'pid': 321, 'started_at': 123.25}
        diag['worker_queue']['current'] = {'profile': 'alpha', 'label': 'alpha', **diag['worker']}
        pending = []
        page.route('**/api/worker-exit?*', lambda route: pending.append(route))
        with page.expect_request('**/api/worker-exit?*'):
            page.evaluate('refresh()')
        yield page, diag, pending
        assert not any(method == 'POST' for method, *_ in calls)


def test_unsuccessful_exit_wait_rearms_only_on_next_refresh(worker_page):
    page, diag, pending = worker_page
    with page.expect_request_finished(lambda r: r == pending[0].request):
        pending[0].fulfill(json={'ok': True, 'data': {'changed': False}})
    page.evaluate('new Promise(done => requestAnimationFrame(done))')
    assert len(pending) == 1
    page.evaluate('refresh()')
    assert len(pending) == 2
    diag['worker'] = {'running': False}
    diag['worker_queue']['current'] = None
    pending[1].fulfill(json={'ok': True, 'data': {'changed': True}})
    page.wait_for_selector('#launch-selected:enabled')
    assert not page.locator('#profiles-list [data-profile-action="stop"]').count()


@pytest.mark.parametrize("view", ["profiles", "overview"])
def test_worker_exit_refreshes_recipient_details_once_when_visible(worker_page, view):
    page, diag, pending = worker_page
    target = {'name': 'Alice', 'state': {'streak_count': 3, 'ready': True}}
    diag['profiles']['items'][0]['targets'] = [target]
    page.evaluate('refresh({full:true})')
    page.click('[data-view="profiles"]')
    field = page.locator('[data-streak-input]')
    field.fill('12')
    if view == 'overview':
        page.click('[data-view="overview"]')
    target['state'].update(ready=False, streak_count=4, cooldown_left_text='20 мин')
    diag['worker'] = {'running': False}
    diag['worker_queue']['current'] = None
    # Regular live responses have no cards or recipient details.
    live = {**diag, 'profiles': {'total': 2}}
    page.route('**/api/live*', lambda route: route.fulfill(json={'ok': True, 'data': live}))
    reads = []
    page.on('request', lambda request: reads.append(request.url) if '/api/diagnostics?' in request.url else None)
    pending[0].fulfill(json={'ok': True, 'data': {'changed': True}})
    page.wait_for_function('!state.workerWatch && !state.refreshInFlight')
    if view == 'overview':
        assert not reads
        page.click('[data-view="profiles"]')
        page.wait_for_function('!state.refreshInFlight')
    assert field.input_value() == '12'
    assert field.evaluate('el => el.defaultValue') == '4'
    assert '20 мин' in page.inner_text('#targets-list')
    page.evaluate('refresh()')
    assert len(reads) == 1


def test_delayed_overview_cannot_revive_exited_worker_when_fresh_read_fails(worker_page):
    page, diag, pending = worker_page
    delayed = []
    page.route('**/api/profile-overview?*', lambda route: delayed.append(route), times=1)
    with page.expect_request('**/api/profile-overview?*'):
        page.evaluate('() => { refresh().catch(() => {}); }')
    diag['worker'] = {'running': False}
    diag['worker_queue']['current'] = None
    page.route('**/api/live?fresh=1*', lambda route: route.abort('connectionreset'), times=1)
    pending[0].fulfill(json={'ok': True, 'data': {'changed': True}})
    page.wait_for_function('state.refreshQueuedFresh')
    delayed[0].fulfill(json={'ok': True, 'data': {
        'profile_key': 'alpha', 'worker_running': True, 'readiness': {'kind': 'ok'}, 'queue': {},
        'run': {'profile_name': 'alpha', 'outcome': {'label': 'Прежний итог'}, 'notification': {'ok': True}},
    }})
    page.wait_for_function("document.documentElement.dataset.connection === 'offline' && !state.refreshInFlight")
    assert 'Прежний итог' not in page.inner_text('#home-last-result')
    assert not page.text_content('#home-notification')
    assert page.get_attribute('#home-current-state', 'data-running') != 'true'
    assert page.is_disabled('#launch-selected')
    assert page.get_attribute('#home-next-step', 'data-destination') == 'retry'
    assert not page.locator('#profiles-list [data-profile-action="stop"]').count()
    assert 'Обновите' in page.text_content('#worker-queue-status')
    page.click('#home-next-step')
    page.wait_for_selector('#launch-selected:enabled')
    assert 'alpha' in page.inner_text('#home-last-result')


def test_exit_during_delayed_status_keeps_next_worker_and_waits_for_new_read(worker_page):
    page, diag, pending = worker_page
    reads = []
    page.route('**/api/live?*', lambda route: reads.append(route))
    with page.expect_request('**/api/live?*'):
        page.evaluate('() => { refresh().then(result => window.readResult = result); }')
    pending[0].fulfill(json={'ok': True, 'data': {'changed': True}})
    page.wait_for_function('state.refreshQueuedFresh')
    with page.expect_request('**/api/live?fresh=1*'):
        reads[0].fulfill(json={'ok': True, 'data': diag})
    assert page.evaluate('window.readResult === undefined')
    diag['worker']['started_at'] = 999.5
    diag['worker_queue']['current'] = {'profile': 'beta', 'label': 'beta', **diag['worker']}
    with page.expect_request('**/api/worker-exit?*'):
        reads[1].fulfill(json={'ok': True, 'data': diag})
    page.wait_for_function('window.readResult === true && !state.refreshInFlight')
    stop = page.locator('#profiles-list [data-profile-action="stop"]')
    assert stop.get_attribute('data-profile-key') == 'beta'
    assert stop.get_attribute('data-started-at') == '999.5'
    assert 'beta' in page.inner_text('#home-current-state')
    assert len(pending) == 2 and len(reads) == 2
    pending[1].fulfill(json={'ok': True, 'data': {'changed': False}})


def test_overview_rejects_result_and_notification_of_another_profile(worker_page):
    page, _, pending = worker_page
    pending[0].fulfill(json={'ok': True, 'data': {'changed': False}})
    page.route('**/api/profile-overview?*', lambda route: route.fulfill(json={'ok': True, 'data': {
        'profile_key': 'alpha', 'readiness': {'kind': 'ok'}, 'queue': {'profile_key': 'alpha'},
        'run': {'profile_name': 'beta', 'outcome': {'label': 'Итог beta'}, 'notification': {'ok': True}},
    }}))
    page.evaluate('loadHomeProfile()')
    assert 'beta' not in page.inner_text('#home-last-result')
    assert not page.text_content('#home-notification')
    assert page.is_disabled('#launch-selected')
    assert page.get_attribute('#home-next-step', 'data-destination') == 'retry'


def test_exit_wait_releases_on_real_offline_child_without_blocking_status(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    adapter.ensure_runtime_files()
    script = adapter.main_script_path
    script.parent.mkdir(exist_ok=True, parents=True)
    script.write_text('import sys\nsys.stdin.read()\n', encoding='utf-8')
    waiting = threading.Event()
    wait = WorkerQueue.wait_for_process

    def started(pid):
        waiting.set()
        wait(pid)

    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(started))
    with subprocess.Popen([sys.executable, str(script), 'default'], cwd=tmp_path, stdin=subprocess.PIPE,
                          **adapter._windows_subprocess_kwargs()) as child, ThreadPoolExecutor(max_workers=1) as pool:
        stamp = time.time()
        adapter.update_control_state({'last_run_pid': child.pid, 'last_run_started_at': stamp})
        done = pool.submit(adapter.wait_for_worker_exit, child.pid, stamp)
        try:
            assert waiting.wait(3)
            assert adapter.get_worker_status().running and not done.done()
        finally:
            child.stdin.close()
        assert done.result(timeout=5)
        assert not adapter.get_worker_status().running


def test_exit_handler_waits_only_for_verified_current_launch(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    waits = []
    status = WorkerStatus(True, 321, started_at=123.25)
    monkeypatch.setattr(adapter, 'get_worker_status', lambda: status)
    monkeypatch.setattr(WorkerQueue, 'wait_for_process', staticmethod(waits.append))
    handler = object.__new__(AppShellHandler)
    handler.adapter = adapter
    replies = []
    handler._send_json = replies.append
    monkeypatch.setattr(AppShellHandler, '_live_cache', {'worker': {'running': True}})
    for pid, stamp in [(322, 123.25), (321, 123.2), (321, 123.25)]:
        handler.path = f'/api/worker-exit?pid={pid}&started_at={stamp}'
        handler.do_GET()
    assert waits == [321]
    assert replies == [{'ok': True, 'data': {'changed': True}}] * 3
    assert AppShellHandler._live_cache is None


def test_stale_stop_does_not_cancel_new_job_or_stop_other_run(tmp_path, monkeypatch):
    adapter = ProjectAdapter(tmp_path)
    monkeypatch.setattr(adapter, 'get_profile_worker_status', lambda _key: WorkerStatus(True, 42, started_at=20))
    stopped = []
    monkeypatch.setattr(adapter, 'stop_worker', lambda: stopped.append(True))
    monkeypatch.setattr(adapter, 'worker_queue', lambda: pytest.fail('must not cancel pending jobs'))
    with pytest.raises(ValueError, match='завершился'):
        adapter.stop_displayed_worker('alpha', 42, 10)
    assert not stopped
    adapter.stop_displayed_worker('alpha', 42, 20)
    assert stopped == [True]


@pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')
def test_late_exit_cannot_hide_stop_for_the_next_worker(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('state.autoRefresh = false')
        pending = []
        page.route('**/api/worker-exit*', lambda route: pending.append(route))
        page.click('[data-view="profiles"]')
        for key, pid in [('alpha', 121), ('beta', 222)]:
            diag['worker'] = {'running': True, 'pid': pid, 'started_at': 800 + pid}
            diag['worker_queue']['current'] = {'profile': key, 'label': key, **diag['worker']}
            with page.expect_request('**/api/worker-exit*', timeout=2000):
                page.evaluate('refresh()')
        assert len(pending) == 2
        calls.clear()
        with page.expect_request_finished(lambda r: r == pending[0].request):
            pending[0].fulfill(json={'ok': True, 'data': {'changed': True}})
        page.evaluate('new Promise(done => requestAnimationFrame(done))')
        assert not calls
        stop = page.locator('#profiles-list [data-profile-action="stop"]')
        assert stop.get_attribute('data-profile-key') == 'beta'
        assert stop.get_attribute('data-pid') == '222'
        diag['worker'] = {'running': False}
        diag['worker_queue']['current'] = None
        pending[1].fulfill(json={'ok': True, 'data': {'changed': True}})
        stop.wait_for(state='detached', timeout=2000)


@pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')
@pytest.mark.parametrize('view', ['profiles', 'overview'])
def test_skip_releases_stop_and_start_without_polling(monkeypatch, view):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, diag):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('state.autoRefresh = false')
        diag['profiles']['items'][0].update(target_count=1, launch_revision='rev-alpha')
        page.evaluate('refresh({full:true})')
        pending = []
        launched = []
        worker = {'running': True, 'pid': 321, 'started_at': 123.25}

        def start(route):
            launched.append(route.request.post_data_json)
            diag['worker'] = worker
            diag['worker_queue']['current'] = {'profile': 'alpha', 'label': 'alpha', **worker}
            route.fulfill(json={'ok': True, 'data': worker})

        def overview(route):
            active = bool(diag['worker'].get('running'))
            outcome = {'code': 'running' if active else 'skipped', 'label': 'В работе' if active else 'Пропущено'}
            route.fulfill(json={'ok': True, 'data': {
                'label': 'alpha', 'worker_running': active, 'launch_revision': 'rev-alpha',
                'queue': {'target_count': 1, 'ready_count': 0, 'next_send_in_s': 300},
                'readiness': {'kind': 'ok', 'label': 'Можно запустить'},
                'run': {'outcome': outcome, 'reason': '' if active else 'cooldown'},
            }})

        page.route('**/api/profile-action', start)
        page.route('**/api/profile-overview*', overview)
        page.route('**/api/worker-exit*', lambda route: pending.append(route))
        profile = page.locator('#profiles-list [data-profile-key="alpha"] .profile-run-actions button')
        if view == 'profiles':
            page.click('[data-view="profiles"]')
        start_button = profile if view == 'profiles' else page.locator('#launch-selected')
        start_button.click(timeout=2000)
        page.wait_for_function('document.querySelector("#profiles-list [data-profile-action=stop]")', timeout=2000)
        assert profile.text_content() == 'Остановить'
        page.wait_for_function('!state.refreshInFlight')
        page.evaluate('refresh()')
        assert len(pending) == 1
        assert 'pid=321' in pending[0].request.url and 'started_at=123.25' in pending[0].request.url
        calls.clear()
        diag['worker'] = {'running': False}
        diag['worker_queue']['current'] = None
        pending[0].fulfill(json={'ok': True, 'data': {'changed': True}})
        page.wait_for_function('!document.querySelector("#profiles-list [data-profile-action=stop]")', timeout=2000)
        page.wait_for_function('!state.refreshInFlight')
        assert profile.text_content() == 'Запустить'
        assert start_button.is_enabled()
        assert page.locator('[data-action="stop_worker"]').get_attribute('hidden') is not None
        assert len(pending) == len(launched) == 1
        assert sum(path == '/api/live' for _, path, _ in calls) == 1
        if view == 'overview':
            assert 'Пропущено' in page.locator('#home-last-result').inner_text()
