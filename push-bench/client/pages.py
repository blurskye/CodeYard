"""Signed-in document timing and real repository-to-issues navigation, without load generators."""
from contextlib import ExitStack, contextmanager, nullcontext
from time import monotonic
from urllib.parse import urljoin, urlsplit

import os


@contextmanager
def fresh_tab(browser, state, scripts, observe):
    context = browser.new_context(service_workers="block", storage_state=state,
                                  java_script_enabled=scripts)
    try:
        context.on("response", observe)
        context.set_default_timeout(20000)
        yield context.new_page()
    finally:
        context.close()


def interaction(page, home, issues, title, mode, upstream, number=1, profile=None, prefix=""):
    # Use the real anchor. In the early trial Chrome may follow it before
    # hydration. Only a verified same-document transition counts as hydrated.
    start = monotonic()
    response = page.goto(home, wait_until="commit" if mode == "early" else "load")
    assert response and response.status == 200 and response.url == home
    origin = page.evaluate("performance.timeOrigin")
    if mode == "settled" and not upstream:
        page.locator('#dioxus-root[data-hydrated="true"]').wait_for(state="attached")
    path = urlsplit(issues).path
    link = page.locator(f'a[href="{path}"]:visible, a[href="{issues}"]:visible')
    # Adjacent label and count spans can have the combined text "Issues1".
    # Match the visible link by its exact destination, allowing that suffix.
    tab = link.filter(has_text="Issues").first
    if mode == "nojs" and not tab.is_visible():
        # Record an unavailable control only when its exact anchor exists
        # and the menu is waiting for JavaScript. Never force a hidden click.
        anchor = page.locator(f'a[href="{path}"], a[href="{issues}"]').filter(has_text="Issues")
        assert anchor.count() == 1 and anchor.is_hidden()
        menu = page.locator("overflow-menu:not([data-ready])").filter(has=anchor)
        assert menu.count() == 1 and menu.is_hidden()
        assert anchor.evaluate("a => getComputedStyle(a).visibility") == "hidden"
        return dict(path="hidden-menu")
    tab.wait_for(state="visible")
    ready = monotonic()
    if profile:
        profile.navigation(response)
        profile.start(prefix + "issues")

    def transition(reply):
        if reply.url != issues:
            return False
        request = reply.request
        return request.is_navigation_request() or request.headers.get("x-codeyard-navigation") == "navigate"

    with page.expect_response(transition) as pending:
        click = monotonic()
        tab.click()
    reply = pending.value
    assert reply.status == 200
    item = page.get_by_role("link", name=title, exact=True).first
    item.wait_for(state="visible")
    visible = monotonic()
    assert page.url == issues and urljoin(issues, item.get_attribute("href")) == issues + f"/{number}"
    native = reply.request.is_navigation_request()
    assert native == (page.evaluate("performance.timeOrigin") != origin)
    mime = reply.headers["content-type"].split(";")[0]
    if native:
        assert mime == "text/html" and (mode != "settled" or upstream)
    else:
        assert not upstream and mode != "nojs" and mime == "application/vnd.codeyard.page+json"
        assert page.locator('#dioxus-root[data-hydrated="true"]').count() == 1

    if profile:
        profile.navigation(reply)

    def elapsed(a, b):
        return round((b-a)*1000, 3)

    return dict(path="document" if native else "model", ready_ms=elapsed(start, ready),
                click_ms=elapsed(click, visible), total_ms=elapsed(start, visible))


def measure(browser, signed_in, fixture, profile, titles, forge):
    states = [page.context.storage_state() for page in signed_in]
    for page in signed_in:
        page.context.close()
    order = list(range(8))
    if os.environ["DB_ORDER"] == "reverse":
        order.reverse()
    # Cold means an empty browser cache, not a fresh server or database.
    for cold in (True, False):
        for scripts in (True, False):
            phase = ("cold" if cold else "warm") + ("-chrome" if scripts else "-nojs")
            with ExitStack() as stack:
                def tab(n):
                    return fresh_tab(browser, states[n % 3], scripts, forge.observe_unavailable)

                if not cold:
                    tabs = [stack.enter_context(tab(n)) for n in range(3)]
                    for n, page in enumerate(tabs):
                        forge.stage("warmup")
                        forge.browse(page, fixture, 5*n)
                for route in (0, 4):
                    name = phase + "-" + forge.documents(fixture, route)[0]
                    forge.stage(name)
                    profile.start(name)
                    visits = profile.row["pages"] = []
                    for _ in range(1 if cold else 4):
                        for n in order:
                            with tab(n) if cold else nullcontext(tabs[n % 3]) as page:
                                visits.append(forge.browse(page, fixture, 5*n + route))
                                if route == 4:
                                    page.get_by_role("link", name=titles[n], exact=True).first.wait_for(state="visible")
                    profile.end()
                    forge.checkpoint()

    for mode in ("nojs", "early", "settled"):
        forge.stage("click-" + mode)
        profile.start(forge.data["stage"])
        clicks = profile.row["clicks"] = []
        for n in order:
            with fresh_tab(browser, states[n % 3], mode != "nojs", forge.observe_unavailable) as page:
                home = forge.documents(fixture, 5*n)[1]
                issues = forge.documents(fixture, 5*n + 4)[1]
                result = interaction(page, home, issues, titles[n], mode, forge.upstream)
                clicks.append(dict(slot=n, **result))
                forge.checkpoint()
        profile.end()
        forge.checkpoint()
