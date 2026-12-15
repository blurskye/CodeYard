"""Signed-in document timing and real repository-to-issues navigation, without load generators."""
from contextlib import contextmanager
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


def observe_hydration(page, marked):
    # Diagnostic only, after the ordinary runs. Keep the native promise and
    # never retain imported values, arguments, page content or responses.
    page.add_init_script("""
        (() => {
            if (window !== top) return;
            const events = [], tasks = [];
            const append = list => {
                for (const task of list)
                    if (tasks.length < 64) tasks.push([task.startTime, task.duration]);
            };
            const observer = new PerformanceObserver(list => append(list.getEntries()));
            observer.observe({type: 'longtask', buffered: true});
            window.__readHydrationTimes = () => {
                append(observer.takeRecords());
                return {events, tasks};
            };
            if (!%s) return;
            const stream = WebAssembly.instantiateStreaming;
            WebAssembly.instantiateStreaming = function(response, imports) {
                const glue = imports?.['./codeyard_bg.js'];
                if (glue) {
                    const names = {
                        __wbindgen_init_externref_table: 'start',
                        __wbg_getElementById_cc94972b404e4eaa: 'lookup',
                        __wbg_initialize_6d1129af221f598b: 'initialize',
                        __wbg_hydrate_9015c87a434d814e: 'hydrate'
                    };
                    for (const [key, name] of Object.entries(names)) {
                        const original = glue[key];
                        if (typeof original !== 'function') continue;
                        glue[key] = function(...args) {
                            const begin = performance.now();
                            const result = Reflect.apply(original, this, args);
                            if (events.length < 64)
                                events.push([name, begin, performance.now()]);
                            return result;
                        };
                    }
                    events.push(['stream', performance.now(), performance.now()]);
                }
                return Reflect.apply(stream, this, arguments);
            };
        })();
    """ % ("true" if marked else "false"))



def interaction(page, home, issues, title, mode, upstream):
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
    trace = startup(page, upstream) if mode == "settled" else None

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
    assert page.url == issues and urljoin(issues, item.get_attribute("href")) == issues + "/1"
    native = reply.request.is_navigation_request()
    assert native == (page.evaluate("performance.timeOrigin") != origin)
    mime = reply.headers["content-type"].split(";")[0]
    if native:
        assert mime == "text/html" and (mode != "settled" or upstream)
    else:
        assert not upstream and mode != "nojs" and mime == "application/vnd.codeyard.page+json"
        assert page.locator('#dioxus-root[data-hydrated="true"]').count() == 1

    def elapsed(a, b):
        return round((b-a)*1000, 3)

    return dict(trace=trace, path="document" if native else "model", ready_ms=elapsed(start, ready),
                click_ms=elapsed(click, visible), total_ms=elapsed(start, visible))


# A test-only observer timestamps the actual DOM mutation before the driver
# notices it. Do not intercept fetches or export URLs, cookies or DOM text.
def observe_ready(page, issues, upstream):
    import json
    selector = ('overflow-menu[data-ready] a[href="' + urlsplit(issues).path + '"]'
                if upstream else '#dioxus-root[data-hydrated="true"]')
    page.add_init_script("""
        (() => {
            const tracker = new MutationObserver(() => {
                if (document.querySelector(%s)) {
                    performance.mark('bench-mounted');
                    tracker.disconnect();
                }
            });
            tracker.observe(document, {subtree: true, attributes: true,
                attributeFilter: ['data-ready', 'data-hydrated']});
        })();
    """ % json.dumps(selector))


def startup(page, upstream):
    trace = page.evaluate("""() => {
        const [nav] = performance.getEntriesByType('navigation');
        const markers = performance.getEntriesByName('bench-mounted');
        const resources = performance.getEntriesByType('resource');
        const wasm = resources.filter(r => new URL(r.name).pathname.endsWith('.wasm'));
        return {first: nav.responseStart, html: nav.responseEnd,
            dom: nav.domContentLoadedEventEnd, load: nav.loadEventEnd,
            marks: markers.length, mounted: markers[0]?.startTime,
            sampled: performance.now(), wasm: wasm.map(r => ({
                start: r.startTime, first: r.responseStart, end: r.responseEnd,
                transfer: r.transferSize, encoded: r.encodedBodySize, decoded: r.decodedBodySize
            }))};
    }""")
    assert trace['marks'] == 1 and trace['mounted'] > 0
    assert len(trace['wasm']) == (0 if upstream else 1)
    return trace


def wasm_cost(profile, base, forge, reverse):
    from pathlib import Path
    from hashlib import sha256
    from subprocess import check_output
    from tempfile import TemporaryDirectory
    from itertools import permutations
    import re

    assert re.fullmatch(r'http://127\.0\.0\.1:[0-9]+', base)
    root = Path(os.environ["WEBUI_DIST"])
    generation = (root / "current").read_text().strip()
    assert re.fullmatch(r"[a-f0-9]{32}", generation)
    folder = root / "assets" / generation
    sidecar, = (folder / "assets").glob("*.wasm.gz")
    binary = sidecar.with_suffix("")
    path = "/" + binary.relative_to(root).as_posix()
    assert re.fullmatch(r"/assets/[0-9a-f]{32}/assets/[\w.-]+\.wasm", path)
    assert 0 < binary.stat().st_size <= 64 << 20
    digest = sha256(binary.read_bytes()).hexdigest()
    forge.data["module"] = dict(sha256=digest, size=binary.stat().st_size,
                                gzip=sidecar.stat().st_size, generation=generation)
    # Same public module, separate from browser timing. Decode every
    # response and require the signed-in fixture's exact pinned module.
    orders = list(permutations(('identity', 'gzip', 'br')))
    if reverse:
        orders.reverse()
    trials = forge.data['module_cost'] = []
    with TemporaryDirectory() as tmp:
        module = Path(tmp)/'asset'
        for order in orders:
            for accept in order:
                before = forge.bench.observe(profile.pid, profile.postmaster)
                text = check_output([
                    'curl', '-q', '-fsS', '--noproxy', '*', '--max-time', '20',
                    '--max-filesize', '16000000', '--compressed', '-H', 'Accept-Encoding: '+accept,
                    '-o', module, '-w', '%{http_code} %{content_type} %{time_starttransfer} '
                    '%{time_total} %{size_download} [%header{content-encoding}]', base+path,
                ], text=True, timeout=25)
                after = forge.bench.observe(profile.pid, profile.postmaster)
                status, mime, first, elapsed, size, encoding = text.split()
                assert status == '200' and mime == 'application/wasm'
                assert encoding == ('[]' if accept == 'identity' else '['+accept+']')
                assert module.stat().st_size == binary.stat().st_size and sha256(module.read_bytes()).hexdigest() == digest
                trials.append(dict(encoding=accept, size=int(size), ms=1000*float(elapsed),
                                   first=1000*float(first), cpu_ticks=after['app_ticks']-before['app_ticks']))
                forge.checkpoint()


def measure(browser, signed_in, fixture, profile, titles, forge):
    states = [page.context.storage_state() for page in signed_in]
    for page in signed_in:
        page.context.close()
    reverse = os.environ["DB_ORDER"] == "reverse"
    order = list(range(8))
    if reverse:
        order.reverse()
    forge.stage('startup')
    profile.start('startup')
    rows = profile.row['clicks'] = []
    for n in order:
        home = forge.documents(fixture, 5*n)[1]
        issues = forge.documents(fixture, 5*n + 4)[1]
        with fresh_tab(browser, states[n % 3], True, forge.observe_unavailable) as page:
            observe_ready(page, issues, forge.upstream)
            codings = []

            def module_response(response):
                if urlsplit(response.url).path.endswith(".wasm"):
                    assert response.status == 200
                    codings.append(response.headers.get("content-encoding", "identity"))

            page.on("response", module_response)
            for cache in ('cold', 'warm'):
                codings.clear()
                result = interaction(page, home, issues, titles[n], 'settled', forge.upstream)
                if not forge.upstream:
                    assert len(codings) == 1
                rows.append(dict(slot=n, cache=cache, codings=list(codings), **result))
                forge.checkpoint()
    profile.end()
    for mode in ('nojs', 'early'):
        forge.stage('click-' + mode)
        profile.start('click-' + mode)
        rows = profile.row['clicks'] = []
        for n in order:
            home = forge.documents(fixture, 5*n)[1]
            issues = forge.documents(fixture, 5*n + 4)[1]
            with fresh_tab(browser, states[n % 3], mode != 'nojs', forge.observe_unavailable) as page:
                result = interaction(page, home, issues, titles[n], mode, forge.upstream)
                rows.append(dict(slot=n, **result))
                forge.checkpoint()
        profile.end()
    if not forge.upstream:
        forge.stage('module')
        wasm_cost(profile, fixture.base, forge, reverse)

        forge.stage('hydration')
        rows = forge.data['hydration'] = []
        for n in order:
            home = forge.documents(fixture, 5*n)[1]
            issues = forge.documents(fixture, 5*n + 4)[1]
            for marked in ((False, True) if (n + reverse) % 2 == 0 else (True, False)):
                with fresh_tab(browser, states[n % 3], True, forge.observe_unavailable) as page:
                    observe_ready(page, issues, False)
                    observe_hydration(page, marked)
                    for cache in ('cold', 'warm'):
                        result = interaction(page, home, issues, titles[n], 'settled', False)
                        observed = page.evaluate("window.__readHydrationTimes()")
                        rows.append(dict(slot=n, cache=cache, marked=marked, **observed, **result))
                        forge.checkpoint()
