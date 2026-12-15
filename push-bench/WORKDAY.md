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
