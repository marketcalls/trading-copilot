import pytest
from tests.browser.conftest import Session
pytestmark = pytest.mark.browser

def test_debug(session: Session) -> None:
    page = session.page
    page.goto(session.server.base_url + "/learning")
    page.evaluate("""() => { window.__ev = []; for (const n of ['htmx:beforeRequest','htmx:load','htmx:afterSettle','htmx:afterSwap']) document.addEventListener(n, e => window.__ev.push(n + ':' + (e.detail && e.detail.elt ? (e.detail.elt.id || e.detail.elt.tagName) : '') + ':' + (e.target.id||e.target.tagName))); }""")
    page.focus("#learning-tab-proposals")
    page.keyboard.press("ArrowRight")
    page.keyboard.press("Enter")
    page.wait_for_selector("[data-testid=learning-panel-best-practices]")
    page.wait_for_timeout(500)
    print(page.evaluate("() => window.__ev"))
    print(page.evaluate("() => document.activeElement.outerHTML.slice(0,200)"))
