# Private project workflow check

This is a separate test of the unmodified servers in the signed-in page
comparison. It uses [Git v2.47.1](https://github.com/git/git/tree/92999a42db1c5f43f330e4f2bca4026b5b81576f)
command sources, release notes, README and license as data, with synthetic
history. It does not model all of Git's history or user traffic.

The primary measurement is elapsed time from opening a private repository
through seeing the current issue description after two real clicks in Chrome.
It includes initial load, waiting for usable controls, navigation, visibility
and driver overhead. Record early first use separately from scripted readiness
and repeated use. No-script controls stay separate: a hidden menu blocks the
task even when a direct URL still works. Never assign it a time.

* Keep the same nine background projects on both forges. Add an organization
  project and a personal project with read-only collaboration. Use separate
  non-admin identities, 13 branches, eight published releases and one draft
  per project, and more than one page of issues with varied Markdown.
* Check fresh visits, repeats, four bursts of two independent pushes alongside
  browsing, new issue creation and readback, then subsequent visits. Measure
  actual client overlap. This is bursty interactive work, not a sustained
  throughput or saturation test. Include failures, post-write visibility,
  queue drain, exact persisted issue titles, fetched histories and revoked
  reader checks. Run SQLite and PostgreSQL in both server orders.
* Report each role and phase separately. Tail estimates from small samples
  are descriptive. Never pool orders to hide a reversal. A failed operation,
  stale page, leaked draft, lost write, or incomplete drain disqualifies a
  speed comparison. Keep the failure evidence.
* Freeze this task before evaluating changes. Require repeatable improvement
  on affected tasks and check costs, tails and unaffected paths. Treat a
  change that only wins on the smaller diagnostic as unproven. Exercise SSO,
  placement changes and sustained load separately; these projects use local
  sessions on one host. This workload cannot qualify a release.

## Step diagnostics

After the normal readback and before revoking the reader, repeat the settled
two-click task six times per role. Follow each with a REST read as that same
viewer. Bracket home, list, detail and API separately. Verify the same title,
description, identity and destination. Keep both orders and engines. Use
only the original binaries, browser assets, settings and database policies.

These extra passes are **diagnostics only**. Observing the server, resetting
PostgreSQL counters and reading the results between clicks perturbs timing.
Intervals include background work, subrequests and driver overhead. Browser
timings are Chrome request start to response headers and end; unavailable
fields remain missing. Process CPU is estimated from procfs ticks. Counters
cover all top-level SQL for the disposable database; planning and execution
are sums, not a critical path. Report the busiest statement families by ID
and fixed markers. No query text, parameters or private content is exported.
Use the [uninterrupted control](https://github.com/blurskye/CodeYard/actions/runs/49610751716)
for the end-to-end comparison and drain check.

## PostgreSQL connection lifetimes

Repeat the step diagnostic on PostgreSQL in both orders. Keep the two original
servers, fixtures, pool settings, browser scripts and requests. Use the existing
monitor statements to record a client census before and after each interval,
including the gaps between clicks. Count connections by PID and backend start
time. Also retain database-wide session starts and abnormal exits and full
counts for selected statement families, even outside the top 48. The observer
connects to a different database. No SQL, credential, client address, username
or application payload is included in the census.

Test the fixed-session explanation: if the personal repository page uses one
retained statement per connection and switches to generic plans after five
custom calls, how much of the observed planning could cold sessions explain?
Compare consecutive snapshots, losses per event and timing between contractions.
Keep the direct lookup and transaction deadline setter as controls. Statistics
can lag and sessions may come and go between samples. This cannot distinguish
reaping from other causes of disconnection or prove an individual statement
was evicted. These instrumented intervals do not grade end-to-end speed.
