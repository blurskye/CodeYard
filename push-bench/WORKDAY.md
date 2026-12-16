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

## One writer at a time

After all the checks above, measure the same two private projects separately.
The [paired pushes](https://github.com/blurskye/CodeYard/blob/2ad153c8a4abf4d20e5ab9afad864d74c3bb1be3/push-bench/WRITES.md)
finished later for Codeyard's organization writer in every burst. Does that
difference persist without another client writing or browsing? How much
planning and execution does PostgreSQL record during each operation?

* Eight turns, the same new Git commit per project each turn. Push over
  HTTP, drain, create an issue, read it as the author, then drain again.
  Reverse the first project for each issue body size in the second half.
  Mirror the order between runs. Verify full issue bodies, authors, the
  234-entry ledger, both fetched histories, connectivity and final tips.
* Record Git and REST client durations within separate observer brackets.
  Preserve both orders and both databases. Compare within job and turn.
  Report each project and operation, including tails and failures. Treat
  the first turn separately; these projects and servers are already warm.
* PostgreSQL 19: reset and read top-level counters for the disposable
  application database from a different database. Record totals, the top
  48 families by combined planning and execution, and backend censuses.
  Export fixed tags and counts only. The same timings on SQLite have
  process observations but no statement counters.
* A bracket includes background work and the observer perturbs cadence.
  Planning and execution are sums, not portions of a single request clock.
  The owner accounts and projects differ. The extra operations use the
  owners after collaborator removal. Keep them separate from the ordinary
  private-project workflow and from sustained throughput measurements.
