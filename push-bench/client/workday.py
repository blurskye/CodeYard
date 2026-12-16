"""Exercise a maintainer and a reader on private projects in disposable forges."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.cookiejar import CookieJar
from pathlib import Path
from threading import Barrier
from time import monotonic_ns
from urllib.parse import urljoin
import os
import re
import urllib.request

import bench
from pages import fresh_tab, interaction

SOURCE = "92999a42db1c5f43f330e4f2bca4026b5b81576f"
BRANCH = "refs/heads/main"
START = 105


def git(path, *args, stdin=None):
    env = dict(bench.GIT_ENV, GIT_AUTHOR_DATE="2025-02-03T10:00:00Z",
               GIT_COMMITTER_DATE="2025-02-03T10:00:00Z")
    code, text = bench.command(["git", "-C", path, *args], input=stdin, env=env,
                               combine_stderr=False, timeout=90)
    bench.require(bench.classify(code, text), args[0])
    return text.strip()


def import_project(path):
    # Copy trees only, never check out, build or execute anything from upstream.
    # Keep Git's real content, with local history rather than a shallow push.
    origin = Path(os.environ["RUNNER_TEMP"]) / "project.git"
    git(path, "init", "--bare", "-q", "-b", "main")
    git(path, "fetch", "-q", "--no-tags", "--update-shallow", "--depth=1", origin, SOURCE)
    assert git(path, "rev-parse", "FETCH_HEAD") == SOURCE
    for name in ["builtin", "Documentation/RelNotes"]:
        git(path, "read-tree", "-i", "--prefix=" + name + "/", SOURCE + ":" + name)
    for name in ["COPYING", "README.md"]:
        oid = git(path, "rev-parse", SOURCE + ":" + name)
        git(path, "update-index", "--add", "--cacheinfo", f"100644,{oid},{name}")
    tree = git(path, "write-tree")
    assert git(path, "rev-parse", tree + ":builtin") == "9916bd3ceab1f6e8ee6f244b63c777133375fbac"
    assert git(path, "rev-parse", tree + ":Documentation/RelNotes") == "e8b523a34e3909825058ff3dd488a11e2c4b4356"
    seed = git(path, "commit-tree", tree, "-m", "Import command sources and release notes")
    assert re.fullmatch("[0-9a-f]{40}", seed)
    git(path, "update-ref", BRANCH, seed)
    return seed, tree


def revision(path, number):
    blob = git(path, "hash-object", "-w", "--stdin",
               stdin=f"Review the migration guide, revision {number}.\n".encode())
    git(path, "update-index", "--add", "--cacheinfo", f"100644,{blob},migration.md")
    commit = git(path, "commit-tree", git(path, "write-tree"), "-p", BRANCH,
                 "-m", f"Clarify migration step {number}")
    git(path, "update-ref", BRANCH, commit)
    return commit


def create_projects(f, upstream):
    lead, maintainer, reader = f.accounts
    org = "migration-team"
    if upstream:
        lead.rest(f.base, "POST", "/orgs", {"username": org}, (201,))
    else:
        cookies = CookieJar()
        for cookie in lead.cookies:
            cookies.set_cookie(cookie)
        opener = bench.local_opener(urllib.request.HTTPCookieProcessor(cookies))
        route = "/settings/organizations"
        bench.form(opener, f.base, route, route,
                   dict(action="create", slug=org, display_name=org), 303)
    repos = [org + "/commands", maintainer.name + "/maintenance"]
    for owner, endpoint, repo in [(lead, f"/orgs/{org}/repos", repos[0]),
                                  (maintainer, "/user/repos", repos[1])]:
        _, created = owner.rest(f.base, "POST", endpoint,
                                {"name": repo.split("/")[1], "private": True}, (201,))
        assert created["private"] and created["full_name"] == repo
    grant = f"/repos/{repos[1]}/collaborators/{reader.name}"
    code, invitation = maintainer.rest(f.base, "PUT", grant, {"permission": "pull"}, (201, 204))
    if code == 201:
        reader.rest(f.base, "PATCH", f"/user/repository_invitations/{invitation['id']}",
                    expected=(204,))
    _, view = reader.rest(f.base, "GET", "/repos/" + repos[1])
    assert view["permissions"]["pull"] and not view["permissions"]["push"]
    return repos, grant


def issue(f, repo, author, reader, number, profile=None, prefix=""):
    title = f"Check migration step {number} in {repo.split('/')[1]}"
    body = (f"Revision note {number} for the command migration.\n\n"
            "- [x] Read release notes\n- [ ] Test the change\n\n"
            "```text\n- [ ] example, not a task\n```\n\n"
            + "Confirm that older clients can read the new layout.\n" * [0, 6, 53, 190][number % 4]).rstrip()
    path = f"/repos/{repo}/issues"
    if profile:
        profile.start(prefix + "create")
    start = monotonic_ns()
    _, saved = author.rest(f.base, "POST", path, {"title": title, "body": body}, (201,))
    written = monotonic_ns()
    if profile:
        profile.end()
        profile.start(prefix + "read")
    read_start = monotonic_ns() if profile else written
    assert saved["number"] == number and saved["title"] == title
    _, seen = reader.rest(f.base, "GET", f"{path}/{number}")
    assert seen["id"] == saved["id"] and seen["title"] == title and seen["body"] == body
    assert seen["user"]["login"] == author.name
    read = monotonic_ns() - read_start
    if profile:
        profile.end()
    return title, written-start, read


def observe(page, home, number, title, upstream, mode):
    start = monotonic_ns()
    result = interaction(page, home, home + "/issues", title, mode, upstream, number)
    if result["path"] == "hidden-menu":
        assert upstream and mode == "nojs"
        # A direct visit checks content, but is never counted as a successful click.
        reply = page.goto(home + "/issues", wait_until="load")
        assert reply.status == 200 and reply.url == home + "/issues"
    target = home + "/issues/" + str(number)
    link = page.get_by_role("link", name=title, exact=True).first
    assert urljoin(page.url, link.get_attribute("href")) == target
    detail = monotonic_ns()
    with page.expect_response(lambda r: r.url == target and
                              (r.request.is_navigation_request() or
                               r.request.headers.get("x-codeyard-navigation") == "navigate")) as pending:
        link.click()
    assert pending.value.status == 200
    # Authors may have an earlier, hidden copy in the edit form. Require
    # the entire opening paragraph of the rendered description on both sites.
    marker = f"Revision note {number} for the command migration."
    paragraph = page.locator("p:visible").filter(has_text=re.compile(r"^\s*" + re.escape(marker) + r"\s*$"))
    paragraph.wait_for(state="visible")
    assert page.url == target
    visible = monotonic_ns()
    assert paragraph.inner_text().strip() == marker
    # Record what the old first-match locator selected outside the timed interval.
    matches = page.get_by_text(marker, exact=False)
    result["matches"] = matches.count()
    result["first_match_visible"] = matches.first.is_visible()
    result["first_match_editor"] = matches.first.evaluate("e => e.closest('textarea,details:not([open])') !== null")
    result["detail_ns"] = visible-detail
    if result["path"] != "hidden-menu":
        result["task_ns"] = visible-start
    return result


def measure(browser, pages, f, io, run, forge, pid):
    states = [page.context.storage_state() for page in pages]
    for page in pages:
        page.context.close()
    results = forge.data["workday"] = dict(source=SOURCE, updates=[], operations=[], tasks=[])
    forge.stage("organization-and-reader")
    repos, grant = create_projects(f, forge.upstream)
    io.expected_repos += len(repos)
    attempts = {}
    clients = []
    anchors = []
    histories = [[], []]
    titles = []
    readers = [f.accounts[0], f.accounts[2]]
    for index, repo in enumerate(repos):
        author = f.accounts[index]
        path = f.work / f"project-{index}"
        path.mkdir()
        forge.stage("import-" + str(index))
        seed, tree = import_project(path)
        assert results.setdefault("tree", tree) == tree
        anchors.append(seed)
        remote, env = f.remote(repo, "http"), f.env(author, "http")
        clients.append((path, remote, BRANCH, env))
        for n in range(1, 13):
            commit = revision(path, n)
            histories[index].append((commit, True, 0))
            git(path, "update-ref", f"refs/heads/maintenance-{n}", commit)
        bench.require(bench.git("-C", path, "push", "-q", remote, "--all", env=env, timeout=150),
                      "publish initial branches")
        forge.stage("releases-" + str(index))
        for n in range(1, 10):
            draft = n == 9
            tag = f"v1.{n}.0"
            _, release = author.rest(f.base, "POST", f"/repos/{repo}/releases",
                                     dict(tag_name=tag, name=tag, target_commitish="main",
                                          body="Release notes for the migration.", draft=draft), (201,))
            assert release["tag_name"] == tag and release["draft"] is draft
        _, releases = readers[index].rest(f.base, "GET", f"/repos/{repo}/releases")
        assert len(releases) == (9 if index == 0 else 8)
        assert sum(r["draft"] for r in releases) == (1 if index == 0 else 0)
        results.setdefault("release_counts", []).append(len(releases))
        forge.stage("backlog-" + str(index))
        for n in range(1, START+1):
            title, write, read = issue(f, repo, author, readers[index], n)
            attempts[title] = True
            results["operations"].append([index, n, write, read])
        titles.append(title)
        forge.checkpoint()
    results["before"] = forge.settle(io, run)
    results["initial"] = [forge.verify(client, anchors[i], histories[i], f.work)
                          for i, client in enumerate(clients)]
    forge.checkpoint()
    roles = [("organization", 0, 0), ("maintainer", 1, 1), ("reader", 1, 2)]
    if os.environ["DB_ORDER"] == "reverse":
        roles.reverse()

    def visit(page, role, repo, mode, phase, number):
        task = dict(role=role, phase=phase, mode=mode, issue=number)
        results["tasks"].append(task)
        task["start"] = monotonic_ns()
        task.update(observe(page, f.base + "/" + repos[repo], number, titles[repo],
                            forge.upstream, mode))
        task["end"] = monotonic_ns()
        forge.checkpoint()

    forge.stage("first-visits")
    for role, index, account in roles:
        for mode in ["early", "nojs"]:
            with fresh_tab(browser, states[account], mode != "nojs", forge.observe_unavailable) as page:
                visit(page, role, index, mode, "first", START)

    def publish(index, commit, barrier):
        path, remote, ref, env = clients[index]
        if barrier is not None:
            barrier.wait(timeout=20)
        start = monotonic_ns()
        bench.require(bench.git("-C", path, "push", "-q", remote, f"{commit}:{ref}",
                                env=env, timeout=90), "maintainer push")
        return commit, start, monotonic_ns()

    # One browser session per role. Check fresh content after each pair of updates.
    with ExitStack() as stack, ThreadPoolExecutor(max_workers=2) as pool:
        tabs = {role: stack.enter_context(fresh_tab(browser, states[account], True,
                                                    forge.observe_unavailable))
                for role, _, account in roles}
        for phase in ["repeat", "edit", "readback"]:
            forge.stage(phase)
            for turn in range(4):
                if phase == "edit":
                    commits = [revision(client[0], 13+turn) for client in clients]
                    barrier = Barrier(3)
                    pushes = [pool.submit(publish, i, commit, barrier) for i, commit in enumerate(commits)]
                    barrier.wait(timeout=20)
                    role, index, _ = roles[turn % len(roles)]
                    visit(tabs[role], role, index, "settled", "during-push", START+turn)
                    for i, future in enumerate(pushes):
                        commit, start, end = future.result(timeout=100)
                        histories[i].append((commit, True, end-start))
                        results["updates"].append([i, turn, commit, start, end])
                    for i, repo in enumerate(repos):
                        number = START+turn+1
                        titles[i], write, read = issue(f, repo, f.accounts[i], readers[i], number)
                        attempts[titles[i]] = True
                        results["operations"].append([i, number, write, read])
                number = START + {"repeat": 0, "edit": turn+1, "readback": 4}[phase]
                for role, index, _ in roles:
                    visit(tabs[role], role, index, "settled", phase, number)
        forge.stage("revoke")
        f.accounts[1].rest(f.base, "DELETE", grant, expected=(204,))
        reader = tabs["reader"]
        forbidden = []
        for suffix in ["", "/issues", f"/issues/{START+4}"]:
            address = f.base + "/" + repos[1] + suffix
            response = reader.goto(address, wait_until="load")
            assert response.url == address and response.status in (403, 404)
            assert titles[1] not in reader.locator("body").inner_text()
            raw = response.body()
            assert len(raw) <= 4*1024*1024 and titles[1].encode() not in raw
            forbidden.append(response.status)
        status, refusal = f.accounts[2].rest(
            f.base, "GET", f"/repos/{repos[1]}/issues/{START+4}", expected=(403, 404))
        assert titles[1] not in str(refusal)
        forbidden.append(status)
        results["revoked"] = forbidden
    forge.stage("verify-history")
    start = monotonic_ns()
    results["after"] = forge.settle(io, run)
    results["drain_ns"] = monotonic_ns()-start
    results["ledger"] = forge.ledger(io, f.work, attempts)
    assert results["ledger"] == {"ack:once": 218}
    results["final"] = [forge.verify(client, anchors[i], histories[i], f.work)
                        for i, client in enumerate(clients)]
    assert len(results["operations"]) == 218 and len(results["tasks"]) == 46
    assert not forge.data["browser_503"] and not forge.data["document_failures"]

    # Keep the interactive bursts intact. Observe one writer at a time only
    # after verifying both histories, the issue ledger and the revoked reader.
    forge.stage("writer-diagnostics")
    profile = forge.Profile(pid, io)
    writers = results["writers"] = dict(receipts=[], drains=[])

    def drain():
        start = monotonic_ns()
        result = forge.settle(io, run)
        writers["drains"].append([monotonic_ns() - start, result])

    # Each of the four body sizes has each owner first exactly once.
    order = (0, 1, 1, 0, 1, 0, 0, 1)
    if os.environ["DB_ORDER"] == "reverse":
        order = reversed(order)
    for turn, first in enumerate(order):
        for i in (first, 1 - first):
            owner = f.accounts[i]
            prefix = f"{turn}/{'personal' if i else 'organization'}/"
            commit = revision(clients[i][0], 17 + turn)
            profile.start(prefix + "push")
            _, start, end = publish(i, commit, None)
            profile.end()
            histories[i].append((commit, True, end-start))
            drain()

            number = START + 5 + turn
            title, write, read = issue(f, repos[i], owner, owner, number, profile, prefix)
            attempts[title] = True
            writers["receipts"].append([turn, i, commit, end-start, number, write, read])
            drain()
            forge.checkpoint()

    writers["ledger"] = forge.ledger(io, f.work, attempts)
    assert writers["ledger"] == {"ack:once": 234}
    writers["tips"] = [forge.verify(client, anchors[i], histories[i], f.work)
                       for i, client in enumerate(clients)]
    assert len(writers["receipts"]) == 16 and len(forge.data["profiles"]) == 48
    assert not forge.data["browser_503"] and not forge.data["document_failures"]
