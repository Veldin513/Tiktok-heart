"""Verify animation behavior on the isolated desktop page with a simulated API."""
import pytest
from test_desktop_profile_flow import WEB, desktop_page

pytestmark = pytest.mark.skipif(not (WEB.parents[1] / '.playwright-browsers').exists(), reason='local Chromium not installed')


def test_home_animates_profile_change_without_replaying_on_refresh(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))
    with desktop_page() as (page, _, _):
        page.emulate_media(reduced_motion='no-preference')
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('''() => {
            window.homeEffects = [];
            document.addEventListener("animationstart", event => {
                if (event.animationName === "home-update") homeEffects.push(event.target.id);
            });
        }''')
        page.select_option('#launch-profile', 'beta')
        page.wait_for_function('homeEffects.includes("home-last-result") && homeEffects.includes("queue-value")', timeout=3000)
        assert page.locator('#launch-selected').is_enabled()
        page.evaluate('homeEffects.length = 0')
        page.evaluate('refresh()')
        page.evaluate('renderHomeQueue()')
        page.evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        assert page.evaluate('homeEffects') == []
        page.emulate_media(reduced_motion='reduce')
        page.select_option('#launch-profile', 'alpha')
        page.wait_for_function('document.querySelector("#home-last-result").textContent.includes("alpha")')
        page.evaluate('new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))')
        assert page.evaluate('homeEffects') == []


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_motion_respects_system_preference_and_leaves_actions_available(monkeypatch, theme):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(WEB.parents[1] / '.playwright-browsers'))
    with desktop_page() as (page, _, _):
        page.evaluate('theme => applyTheme(theme)', theme)
        page.emulate_media(reduced_motion='no-preference')
        page.click('[data-view="messages"]')
        assert page.locator('#view-overview').is_hidden()
        assert page.locator('#view-messages').evaluate('el => getComputedStyle(el).animationName') != 'none'
        assert page.locator('#view-messages .panel').first.evaluate('el => getComputedStyle(el).animationName') == 'none'
        page.evaluate('() => { confirmAction({title: "Тест", message: "Подтвердить?"}); }')
        dialog = page.locator('#confirm-dialog')
        assert dialog.evaluate('el => getComputedStyle(el).animationName') != 'none'
        assert dialog.evaluate('el => getComputedStyle(el, "::backdrop").animationName') != 'none'
        page.keyboard.press('Escape')
        assert dialog.is_hidden()
        toast = page.locator('#toast')
        page.evaluate('() => toast("Тест")')
        assert toast.is_visible()
        assert toast.evaluate('el => getComputedStyle(el).transitionDuration') != '0s'
        toast.evaluate('el => el.classList.remove("show")')
        toast.wait_for(state='hidden')
        page.emulate_media(reduced_motion='reduce')
        page.evaluate('() => { toast("Готово"); confirmAction({title: "Тест", message: "Повторить?"}); }')
        assert dialog.evaluate('el => getComputedStyle(el, "::backdrop").animationName') == 'none'
        for selector in ['.brand-mark', '#view-messages', '#confirm-dialog', '#toast']:
            assert page.locator(selector).evaluate(
                'el => getComputedStyle(el).animationName === "none" && getComputedStyle(el).transitionDuration === "0s"'
            )
        page.click('#confirm-dialog [value="cancel"]')
        assert dialog.is_hidden()
        assert toast.is_visible() and toast.inner_text() == 'Готово'
        assert toast.evaluate('el => getComputedStyle(el).pointerEvents') == 'none'
        toast.evaluate('el => el.classList.remove("show")')
        assert toast.is_hidden()
