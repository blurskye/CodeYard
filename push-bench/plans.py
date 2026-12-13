"""Summarize private auto_explain text in the disposable fixture. Never export SQL or plan text."""
import json
import re
import sys
from pathlib import Path

COST = re.compile(r"\(cost=(\d+\.\d+)\.\.(\d+\.\d+) rows=(\d+) width=\d+\)")
RELATIONS = (
    "actions_github_tokens", "ci_runs", "ci_jobs", "org_saml_grants", "org_saml_policies",
    "personal_access_tokens", "ssh_keys", "deploy_keys", "oauth_app_tokens",
    "github_app_tokens", "fine_grained_tokens", "repo_access", "repositories",
    "org_memberships", "users", "sessions", "teams", "team_members",
)


def shape(plan):
    nodes = []
    counts = {}
    for line in plan.splitlines():
        match = COST.search(line)
        if not match:
            continue
        relation = next((key for key in RELATIONS if " on " + key + " " in line), "other")
        skipped = "(never executed)" in line
        cost = float(match[2])
        depth = len(line) - len(line.lstrip())
        nodes.append([depth, cost, relation, skipped, int(match[3])])
        group = counts.setdefault(relation, [0, 0, 0.0])
        group[0] += 1
        group[1] += int(skipped)
        group[2] = max(group[2], cost)
    assert nodes and len(nodes) <= 50000
    # Identify the tables under the costliest branches, without returning identifiers.
    branches = []
    for i, (depth, cost, _, skipped, rows) in sorted(enumerate(nodes), key=lambda x: -x[1][1])[:12]:
        tables = {}
        for j in range(i, len(nodes)):
            child, _, table, _, _ = nodes[j]
            if i != j and child <= depth:
                break
            tables[table] = tables.get(table, 0) + 1
        branches.append([depth, cost, skipped, rows, tables])
    jit = re.search(r"Functions: (\d+)", plan)
    return dict(total_cost=nodes[0][1], count=len(nodes), skipped=sum(n[3] for n in nodes),
                functions=int(jit[1]) if jit else 0, relations=counts, costly=branches,
                parameters=bool(re.search(r"\$\d+\b", plan)))


def extract(path):
    assert path.is_file() and not path.is_symlink() and 0 < path.stat().st_size < (1 << 30)
    groups = []
    current = None
    with path.open("rb") as source:
        for _ in range(100000):
            data = source.readline(32 << 20)
            if not data:
                break
            assert data.endswith(b"\n")
            message = json.loads(data).get("message", "")
            if "plan:\nQuery Text: " not in message:
                continue
            sql = message.split("plan:\nQuery Text: ", 1)[1].lstrip()
            if sql.startswith("SELECT public.pg_stat_statements_reset("):
                assert current is None
                current = dict(publication=[], grant=[])
                groups.append(current)
                continue
            if sql.startswith("WITH s AS MATERIALIZED") and "public.pg_stat_statements" in sql:
                current = None
                if len(groups) == 2:
                    break
                continue
            if current is None or "k.public_key as key, k.key_type, k.fingerprint" not in sql.lower():
                continue
            pos = COST.search(sql).start()
            text = sql[:pos].lower()
            kind = "publication" if "git_push_repo_authority" in text else "grant"
            assert kind == "publication" or "left join personal_access_tokens" in text
            assert len(current[kind]) < 100
            current[kind].append(shape(sql[sql.rfind("\n", 0, pos)+1:]))
        else:
            raise ValueError("log limit")
    assert len(groups) == 2 and current is None
    return groups


if __name__ == "__main__":
    try:
        groups = extract(Path(sys.argv[1]))
        rows = json.loads(Path(sys.argv[2]).read_bytes())["rows"]
        assert len(rows) == 2
        with Path(sys.argv[3]).open("x") as out:
            json.dump(groups, out)
        for group, row in zip(groups, rows, strict=True):
            for name, family in (("publication", "guarded_publication"), ("grant", "direct_git_grant")):
                actual = group[name]
                reported = [q for q in row["plans"][2] if q[0] == family]
                print(row["transport"], name, len(actual), "plans; costs",
                      sorted(set(q["total_cost"] for q in actual)))
                assert actual and len(actual) == sum(q[2] for q in reported)
                assert sum(p["functions"] for p in actual) == sum(q[6] for q in reported)
    except Exception as exc:
        trace = exc.__traceback__
        while trace.tb_next:
            trace = trace.tb_next
        print("Plan check failed at line", trace.tb_lineno)
        sys.exit(1)
