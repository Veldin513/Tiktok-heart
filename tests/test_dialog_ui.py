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
