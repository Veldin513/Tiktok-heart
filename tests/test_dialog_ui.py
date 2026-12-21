"""Dialogs on a local page with a simulated API."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


@pytest.fixture(autouse=True)
def local_browser(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))


def test_one_answer_cannot_confirm_two_requests():
    with desktop_page() as (page, _, _):
        page.evaluate("""() => {
            window.answers = Promise.all([
                confirmAction({title: 'First', message: 'First action'}),
                confirmAction({title: 'Second', message: 'Second action'})
            ]);
        }""")
        assert page.locator('#confirm-title').inner_text() == 'First'
        assert page.locator('#confirm-message').inner_text() == 'First action'
        page.click('#confirm-accept')
        assert page.evaluate('answers') == [True, False]


def test_second_request_during_close_cannot_replace_the_first_answer():
    with desktop_page() as (page, _, _):
        answers = page.evaluate("""() => {
            const first = confirmAction({title: 'First', message: 'First action'});
            document.querySelector('#confirm-dialog').close('confirm');
            const second = confirmAction({title: 'Second', message: 'Second action'});
            return Promise.all([first, second]);
        }""")
        assert answers == [True, False]
        assert page.locator('#confirm-dialog').is_hidden()


def test_enter_on_open_does_not_confirm_stop_and_escape_returns_focus():
    with desktop_page() as (page, calls, _):
        stop = page.locator('#view-overview [data-action="stop_all"]')
        stop.focus()
        page.keyboard.press('Enter')
        page.locator('#confirm-dialog').wait_for()
        page.keyboard.press('Enter')
        page.locator('#confirm-dialog').wait_for(state='hidden')
        page.wait_for_function('!document.querySelector("#view-overview [data-action=stop_all]").disabled')
        assert not any(path == '/api/action' for _, path, _ in calls)
        assert stop.evaluate('button => button === document.activeElement')
        page.keyboard.press('Enter')
        page.locator('#confirm-dialog').wait_for()
        page.keyboard.press('Escape')
        page.wait_for_function('!document.querySelector("#view-overview [data-action=stop_all]").disabled')
        assert stop.evaluate('button => button === document.activeElement')
        assert not any(path == '/api/action' for _, path, _ in calls)


def test_shortcuts_do_not_switch_view_behind_dialog_and_tab_then_enter_confirms():
    with desktop_page() as (page, _, _):
        page.evaluate("""() => {
            window.answer = confirmAction({title: 'First', message: 'First action'});
        }""")
        page.keyboard.press('Control+2')
        assert page.locator('#view-overview').is_visible()
        page.keyboard.press('Tab')
        assert page.locator('#confirm-accept').evaluate('button => button === document.activeElement')
        page.keyboard.press('Enter')
        assert page.evaluate('answer') is True


def test_long_text_wraps_and_latest_toast_waits_for_confirmation():
    with desktop_page() as (page, _, _):
        page.set_viewport_size({'width': 380, 'height': 620})
        page.evaluate("""() => {
            window.answer = confirmAction({title: 'First', message: 'x'.repeat(160)});
            toast('Old');
            toast('New');
        }""")
        assert page.locator('#confirm-dialog').evaluate('el => el.scrollWidth <= el.clientWidth')
        notice = page.locator('#toast')
        assert notice.is_hidden()
        page.keyboard.press('Escape')
        assert page.evaluate('answer') is False
        notice.wait_for(state='visible', timeout=2000)
        assert notice.get_attribute('role') == 'status'
        assert notice.inner_text() == 'New'


@pytest.mark.parametrize('theme', ['dark', 'light'])
def test_restart_prompt_keeps_warning_and_both_choices_visible_at_high_zoom(theme):
    with desktop_page() as (page, calls, diag):
        page.set_default_timeout(3000)
        page.emulate_media(reduced_motion='reduce')
        page.evaluate('theme => applyTheme(theme)', theme)
        diag['state']['dry_run'] = False
        diag['profiles']['items'][0]['launch_revision'] = 'test-alpha'
        page.evaluate('refresh({full:true})')
        page.keyboard.press('Control+Shift+r')
        page.locator('#confirm-dialog').wait_for()
        assert 'Возможна отправка' in page.inner_text('#confirm-message')
        for width, height in [(490, 340), (360, 290), (640, 410)]:
            page.set_viewport_size(dict(width=width, height=height))
            _assert_dialog_fits(page)
            assert page.evaluate('document.activeElement.value') == 'cancel'
        page.keyboard.press('Escape')
        assert not any(method == 'POST' for method, *_ in calls)


def _assert_dialog_fits(page):
    assert page.locator('#confirm-dialog').evaluate("""dialog => {
        const box = dialog.getBoundingClientRect();
        return dialog.scrollWidth <= dialog.clientWidth && dialog.scrollHeight <= dialog.clientHeight + 1 &&
            [...dialog.querySelectorAll('h2, p, button')].every(el => {
                const r = el.getBoundingClientRect();
                return r.top >= box.top && r.bottom <= box.bottom && r.height >= (el.matches('h2') ? 18 : 28)
                    && r.left >= box.left && r.right <= box.right && el.scrollWidth <= el.clientWidth + 1;
            });
    }""")


def test_overflowing_confirmation_can_be_read_from_keyboard_and_next_prompt_starts_at_top():
    with desktop_page() as (page, calls, _):
        page.set_default_timeout(2500)
        page.emulate_media(reduced_motion='reduce')
        page.set_viewport_size(dict(width=320, height=290))
        page.add_style_tag(content='html { scrollbar-gutter: stable; }')
        for _ in range(2):
            page.evaluate("""() => {
                window.answer = confirmAction({title: 'Восстановить список всех профилей?',
                    message: 'Копия ' + 'очень длинное имя '.repeat(24) + 'Проверьте права перед снятием паузы.',
                    confirmLabel: 'Восстановить профили'});
            }""")
            _assert_dialog_fits(page)
            warning = page.locator('#confirm-message')
            assert warning.evaluate('el => el.scrollTop === 0 && el.scrollHeight > el.clientHeight')
            page.keyboard.press('PageDown')
            page.wait_for_function('document.querySelector("#confirm-message").scrollTop > 0')
            page.keyboard.press('PageUp')
            assert warning.evaluate('el => el.scrollTop === 0')
            page.keyboard.press('End')
            assert warning.evaluate('el => el.scrollHeight - el.clientHeight - el.scrollTop < 1')
            page.keyboard.press('Home')
            assert warning.evaluate('el => el.scrollTop === 0')
            assert page.evaluate('document.activeElement.value') == 'cancel'
            page.keyboard.press('Tab')
            assert page.evaluate('document.activeElement.id') == 'confirm-accept'
            page.keyboard.press('End')
            page.keyboard.press('Escape')
            assert page.evaluate('answer') is False
        assert not any(method == 'POST' for method, *_ in calls)
