"""Exercise cold starts and migration with a fully intercepted dummy browser origin."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BROWSERS = ROOT / '.playwright-browsers'
pytestmark = pytest.mark.skipif(os.name != 'nt' or not BROWSERS.exists(), reason='Windows and local Chromium')

_COLD_BOOT = """
import sys
from pathlib import Path

source, base, mode = sys.argv[1:]
sys.path[:0] = [source, str(Path(source) / 'tests')]
from playwright.sync_api import sync_playwright
from yara_app import native_login
from yara_app.profile_keys import ProfileProtection
from yara_app.profile_vault import browser_vault_status, vault_path
from yara_app.runtime_paths import browser_profile_needs_recovery

app = Path(base)
browser = app / 'profiles/default/browser'
data = browser / 'user_data'
native_login.chrome_profile_running = lambda path: False
manager = ProfileProtection(app)
if mode == 'create':
    browser.mkdir(parents=True)
    manager.prepare_browser()
elif mode == 'old':
    from legacy_profiles import legacy_installation
    from yara_app.project_adapter import ProjectAdapter
    adapter = ProjectAdapter(app)
    adapter.ensure_runtime_files()
    legacy_installation(adapter)
    assert manager.config()['version'] == 1
elif mode == 'migrate':
    from scripts.session_access import migrate_settings
    assert manager.config()['version'] == 1
    assert browser_vault_status(browser)['sealed']
    original = vault_path(browser).read_bytes()
    migrate_settings(app)
    assert manager.config()['version'] == 2
    assert vault_path(browser).read_bytes() == original
    sys.exit(0)
else:
    assert manager.config()['version'] == (1 if mode == 'read_old' else 2)
    assert manager.key()
    assert browser_vault_status(browser)['sealed']

with native_login.browser_lease(browser):
    assert not browser_profile_needs_recovery(data)
    with sync_playwright() as runtime:
        ctx = runtime.chromium.launch_persistent_context(
            str(data), headless=True, offline=True, service_workers='block',
            args=['--disable-background-networking', '--disable-component-update'])
        try:
            ctx.route('**/*', lambda route: route.fulfill(content_type='text/html', body='<title>Local test</title>'))
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto('https://heart.invalid/', timeout=8000)
            if mode in ('create', 'old'):
                page.evaluate('''() => {
                    localStorage.setItem("sample", "saved");
                    document.cookie = "test_marker=ok; Max-Age=3600; Secure; SameSite=Strict; Path=/";
                }''')
            assert page.evaluate('localStorage.getItem("sample") === "saved"')
            assert page.evaluate('document.cookie === "test_marker=ok"')
        finally:
            ctx.close()
assert browser_vault_status(browser)['sealed']
assert not (data / 'Local State').exists()
assert not (data / 'Default/Network/Cookies').exists()
assert not any(f.is_file() for f in (data / 'Default/Local Storage').rglob('*'))
"""


@pytest.mark.parametrize('upgrade', [False, True], ids=['current', 'from-2.3.0'])
def test_cold_restart_preserves_disposable_chromium_session(tmp_path, upgrade):
    app = tmp_path / 'app'
    app.mkdir()
    # Read the full archive once before explicit migration, then twice without
    # the old store, to exercise both full and compact session formats.
    modes = ('old', 'read_old', 'migrate', 'reload', 'restart') if upgrade else ('create', 'reload')
    for mode in modes:
        local = tmp_path / mode
        local.mkdir()
        key_dir = tmp_path / 'old-store' if mode in ('old', 'read_old', 'migrate') else local / 'keys'
        env = {**os.environ, 'PLAYWRIGHT_BROWSERS_PATH': str(BROWSERS), 'TG_DISABLE_NOTIFICATIONS': '1',
               'TG_TOKEN': '', 'TG_CHAT_IDS': '', 'YARA_BASE_DIR': str(app), 'USERPROFILE': str(local),
               'LOCALAPPDATA': str(local), 'APPDATA': str(local), 'HEART_KEYS_DIR': str(key_dir), 'YARA_PROJECT_ROOT': str(app)}
        result = subprocess.run([sys.executable, '-I', '-B', '-c', _COLD_BOOT, str(ROOT), str(app), mode],
                                capture_output=True, cwd=local, env=env, timeout=45,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        assert not result.returncode, (mode, result.stderr.decode(errors='replace'))
        assert not (local / 'keys').exists()
