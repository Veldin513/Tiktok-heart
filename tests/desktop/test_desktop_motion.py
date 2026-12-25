"""Verify animation behavior on the isolated desktop page with a simulated API."""
import pytest

from tests import BROWSERS
from tests.support.desktop import desktop_page

pytestmark = pytest.mark.skipif(not BROWSERS.exists(), reason='local Chromium not installed')


def test_home_animates_profile_change_without_replaying_on_refresh(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, _, _):
        page.emulate_media(reduced_motion='no-preference')
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.evaluate('''() => {
            window.homeEffects = [];
            document.addEventListener("animationstart", event => {
                if (event.animationName === "home-update") homeEffects.push(event.target.id);
            });
        }''')
        assert page.evaluate('''() => ["home-last-result", "queue-value", "home-readiness", "home-queue-status"]
            .filter(id => pendingEffects.has(document.getElementById(id)))''') == []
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
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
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


def test_navigation_follows_menu_axis_and_skips_diagonal_travel(window):
    page, calls, _ = window
    page.emulate_media(reduced_motion='no-preference')
    move = """view => {
        for (const a of document.querySelectorAll('.view.active, .nav-highlight')) {
            a.getAnimations().forEach(animation => animation.finish());
        }
        activateView(view);
        const marker = document.querySelector('.nav-highlight');
        const pane = document.querySelector('.view.active');
        for (const element of [pane, marker]) {
            for (const animation of element.getAnimations()) {
                animation.pause();
                animation.currentTime = 0;
            }
        }
        const offset = element => {
            const m = new DOMMatrix(getComputedStyle(element).transform);
            return [Math.sign(m.m41), Math.sign(m.m42)];
        };
        return [offset(pane), offset(marker)];
    }"""
    page.set_viewport_size({'width': 1280, 'height': 820})
    assert page.evaluate(move, 'browser') == [[0, 1], [0, -1]]
    page.set_viewport_size({'width': 760, 'height': 680})
    assert page.evaluate(move, 'overview') == [[-1, 0], [1, 0]]
    assert page.evaluate(move, 'logs') == [[1, 0], [0, 0]]
    assert not any(method == 'POST' for method, *_ in calls)


def test_rapid_navigation_leaves_only_the_last_section_interactive(window):
    page, calls, _ = window
    settled = """() => [...document.querySelectorAll('.view, .nav-highlight, #page-title > span')]
        .every(el => !el.getAnimations().length)"""
    for motion in ('no-preference', 'reduce'):
        page.emulate_media(reduced_motion=motion)
        page.keyboard.press('Control+6')
        page.evaluate('scrollTo(0, document.documentElement.scrollHeight)')
        for key in ('8', '4', '1', '3'):
            page.keyboard.press('Control+' + key)
        if motion == 'reduce':
            assert page.evaluate(settled)
        else:
            page.wait_for_function(settled, timeout=1500)
        assert page.locator('.view:visible').evaluate_all('views => views.map(v => v.id)') == ['view-messages']
        assert page.locator('.nav-item[aria-current="page"]').get_attribute('data-view') == 'messages'
        assert page.evaluate('scrollY === 0 && document.activeElement.id === "view-messages"')
        assert page.locator('.nav-highlight').bounding_box() == page.locator('.nav-item.active').bounding_box()
        assert page.locator('#view-messages').evaluate('v => getComputedStyle(v).opacity') == '1'
        page.click('#message-editor')
        assert page.locator('#message-editor').evaluate('el => document.activeElement === el')
    assert not any(method == 'POST' for method, *_ in calls)


def test_theme_and_icon_interpolate_together_and_respect_reduced_motion(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, _):
        page.emulate_media(reduced_motion='no-preference')
        page.evaluate('applyTheme("light")')
        button = page.locator('#theme-toggle')
        for target in ['dark', 'light']:
            colors = button.evaluate("""button => {
                const glyph = button.querySelector('.theme-glyph');
                const bg = () => getComputedStyle(document.body).backgroundColor;
                const start = bg();
                button.click();
                const transitions = [...document.body.getAnimations(), ...glyph.getAnimations({subtree:true})]
                  .filter(a => ['background-color', 'opacity', 'transform'].includes(a.transitionProperty));
                for (const a of transitions) {
                  a.pause();
                  a.currentTime = a.effect.getTiming().duration / 2;
                }
                const mid = bg();
                const opacity = ['::before','::after'].map(p => Number(getComputedStyle(glyph,p).opacity));
                for (const a of transitions) a.finish();
                return [start, mid, bg(), opacity];
            }""")
            assert len(set(colors[:3])) == 3
            assert all(0 < value < 1 for value in colors[3])
            assert page.locator('html').get_attribute('data-theme') == target
            assert button.get_attribute('aria-label') == 'Тёмная тема'
            assert button.get_attribute('title') == ('Включить светлую тему' if target == 'dark' else 'Включить тёмную тему')
            page.wait_for_function('!document.documentElement.classList.contains("theme-changing")', timeout=2000)
        button.evaluate('b => { b.click(); b.click(); b.click(); }')
        assert button.get_attribute('aria-pressed') == 'true'
        assert page.evaluate('localStorage.getItem("tiktok-heart-theme")') == 'dark'
        page.emulate_media(reduced_motion='reduce')
        button.click()
        assert button.get_attribute('aria-pressed') == 'false'
        assert page.evaluate("""() => !document.documentElement.classList.contains('theme-changing') &&
            !document.body.getAnimations().length && !document.querySelector('.theme-glyph').getAnimations({subtree:true}).length""")
        assert not any(method == 'POST' for method, *_ in calls)


def test_large_journal_animates_only_visible_rows_without_moving_scroll(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, calls, _):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.emulate_media(reduced_motion='no-preference')
        page.evaluate('state.autoRefresh = false')
        lines = [{'text': f'20.12.2026 10:50:12 [INFO] Проверяем чат №{i}', 'kind': 'info'} for i in range(900)]
        data = {'name': 'log', 'profile_key': 'alpha', 'filter': 'all', 'lines': lines, 'line_limit': 900}
        page.route('**/api/logs?**', lambda r: r.fulfill(json={'ok': True, 'data': data}))
        page.keyboard.press('Control+8')
        page.click('#tab-events')
        page.wait_for_function("document.querySelectorAll('#logs .log-line').length === 900", timeout=4000)
        result = page.evaluate("""() => {
            const output = document.querySelector('#logs');
            output.scrollTop = 5000;
            const rect = Element.prototype.getBoundingClientRect;
            let reads = 0;
            Element.prototype.getBoundingClientRect = function() {
                if (this.parentElement === output) reads++;
                return rect.call(this);
            };
            try {
                document.querySelector('#theme-toggle').click();
            } finally {
                Element.prototype.getBoundingClientRect = rect;
            }
            const rows = [...output.children];
            const box = output.getBoundingClientRect();
            const coverage = rows.every(row => {
                const r = row.getBoundingClientRect();
                return row.classList.contains('theme-visible') ===
                    (r.top < Math.min(box.bottom, innerHeight) && r.bottom > Math.max(box.top, 0));
            });
            const animated = rows.filter(row => row.getAnimations({subtree:true}).length);
            const ancestors = [];
            for (let p = output; p; p = p.parentElement) {
                if (p.getAnimations().some(a => a.transitionProperty === 'color')) ancestors.push(p.id || p.tagName);
            }
            const color = animated.some(row => row.getAnimations({subtree:true}).some(a => a.transitionProperty === 'color'));
            return [animated.length, animated.includes(rows[0]), animated.includes(rows.at(-1)), ancestors,
                    color, coverage, reads];
        }""")
        assert 0 < result[0] < 50 and not any(result[1:3])
        assert result[3] == [], 'Animating inherited colors restyles the entire log on every frame'
        assert result[4], 'Visible entries should still fade with the theme'
        assert result[5], 'Every visible row, including both partially visible edges, must be marked'
        assert result[6] <= result[0] + 11, 'At most ten lookup reads and the first row below the view'
        page.wait_for_function('!document.querySelector(".theme-changing, .theme-visible")', timeout=2000)
        assert page.locator('#logs').evaluate('el => el.scrollTop') == 5000
        assert not any(method == 'POST' for method, *_ in calls)


def test_status_pill_does_not_restart_the_same_animation(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(BROWSERS))
    with desktop_page() as (page, _, _):
        page.wait_for_function('state.fullDiagnosticsLoaded && !state.refreshInFlight')
        page.emulate_media(reduced_motion='no-preference')
        page.evaluate('setPill("#schedule-pill", "Фоновое обновление", "info")')
        assert not page.evaluate('pendingEffects.has(document.querySelector("#schedule-pill"))')
        page.click('[data-view="services"]')
        page.click('#service-dispatch > summary')
        assert page.evaluate("""async () => {
            const node = document.querySelector("#schedule-pill");
            setPill("#schedule-pill", "Ожидает", "warn");
            await new Promise(requestAnimationFrame);
            const first = pendingEffects.get(node);
            setPill("#schedule-pill", "Ожидает", "warn");
            const kept = first && first === pendingEffects.get(node) && node.classList.contains("changed");
            setPill("#schedule-pill", "Готово", "ok");
            return Boolean(kept && first !== pendingEffects.get(node) && node.classList.contains("ok"));
        }""")
