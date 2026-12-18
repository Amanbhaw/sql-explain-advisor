"""
sql-explain-advisor — parse PostgreSQL EXPLAIN (ANALYZE) output and suggest fixes.
Detects Seq Scans with low selectivity (missing indexes, incl. qualified and functional
columns), stale statistics (planner estimate vs actual rows wildly off -> run ANALYZE),
nested-loop amplification, disk sorts, hash-join disk spill, and SELECT * bloat. Accepts
both the default TEXT format and EXPLAIN (ANALYZE, FORMAT JSON). Pure Python, zero deps.
"""
import re, json as _json


def _json_to_text(explain: str) -> str:
    """If `explain` is EXPLAIN (FORMAT JSON) output, flatten its plan tree into the
    text form the parser understands. Non-JSON input is returned unchanged, so plain
    text EXPLAIN keeps working exactly as before."""
    if not explain:
        return ""
    s = explain.strip()
    if not (s.startswith("[") or s.startswith("{")):
        return explain
    try:
        data = _json.loads(s)
    except (ValueError, _json.JSONDecodeError):
        return explain
    root = data[0] if isinstance(data, list) and data else data
    if not isinstance(root, dict) or "Plan" not in root:
        return explain
    out = []
    def walk(node):
        nt = node.get("Node Type", "")
        rows = node.get("Actual Rows", 0)
        est = node.get("Plan Rows", rows)
        loops = node.get("Actual Loops", 1)
        label = f"{nt} on {node['Relation Name']}" if nt == "Seq Scan" and "Relation Name" in node else nt
        out.append(f"{label}  (cost=0.00..0.00 rows={est} width=0) (actual time=0.00..0.00 rows={rows} loops={loops})")
        if "Filter" in node:
            out.append(f"  Filter: ({node['Filter']}")
        if "Rows Removed by Filter" in node:
            out.append(f"  Rows Removed by Filter: {node['Rows Removed by Filter']}")
        if str(node.get("Sort Method", "")).startswith("external"):
            out.append("  Sort Method: external merge")
        if node.get("Hash Batches", 1) and node.get("Hash Batches", 1) > 1:
            out.append(f"  Hash Batches: {node['Hash Batches']}")
        h, rd = node.get("Shared Hit Blocks"), node.get("Shared Read Blocks")
        if h is not None or rd is not None:
            out.append(f"  Buffers: shared hit={h or 0} read={rd or 0}")
        for child in node.get("Plans", []):
            walk(child)
    walk(root["Plan"])
    if "Execution Time" in root:
        out.append(f"Execution Time: {root['Execution Time']}")
    return "\n".join(out)


def analyze(sql: str, explain: str):
    explain = _json_to_text(explain)
    findings = []
    nested = "Nested Loop" in explain
    disk_sort = "external merge" in explain
    exec_m = re.search(r"Execution Time:\s*([\d.]+)", explain)
    exec_ms = float(exec_m.group(1)) if exec_m else None
    hit = sum(int(x) for x in re.findall(r"shared hit=(\d+)", explain))
    read = sum(int(x) for x in re.findall(r"\bread=(\d+)", explain))

    # per Seq Scan node
    lines = explain.split("\n")
    cur = None
    nodes = []
    for ln in lines:
        m = re.search(r"Seq Scan on ([\w.]+)", ln)
        if m:
            tbl = m.group(1)
            cur = {"table": tbl, "idxtbl": tbl.split(".")[-1], "col": "id", "expr": "id",
                   "rows": 0, "est": 0, "removed": 0, "loops": 1}
            a = re.search(r"actual time=[\d.]+\.\.[\d.]+ rows=(\d+) loops=(\d+)", ln)
            if a: cur["rows"], cur["loops"] = int(a.group(1)), int(a.group(2))
            e = re.search(r"cost=[\d.]+\.\.[\d.]+ rows=(\d+)", ln)   # planner's estimated rows
            if e: cur["est"] = int(e.group(1))
            nodes.append(cur)
        elif cur is not None:
            f = re.search(r"Filter: \(+(.+)", ln)
            if f:
                expr = f.group(1).strip()
                fn = re.match(r"([A-Za-z_]\w*)\s*\(\s*([\w.]+)", expr)  # func(col ...) -> functional index
                eqcols, seen = [], set()
                for c in re.findall(r"([A-Za-z_][\w.]*)\s*=", expr):   # equality columns (LHS of '=')
                    col = c.split(".")[-1]                              # strip table/schema qualifier
                    if col not in seen: seen.add(col); eqcols.append(col)
                has_or = re.search(r"\bOR\b", expr, re.I)
                if fn:
                    col = fn.group(2).split(".")[-1]
                    cur["col"], cur["expr"] = col, f"{fn.group(1)}({col})"
                elif len(eqcols) > 1 and not has_or:
                    # composite index for AND-ed equalities (classic multi-tenant: tenant_id + filter col)
                    cur["col"], cur["expr"] = "_".join(eqcols), ", ".join(eqcols)
                elif eqcols:
                    cur["col"] = cur["expr"] = eqcols[0]
                else:
                    tok = re.match(r"([\w.]+)", expr)                  # range/LIKE/etc: single column
                    if tok:
                        col = tok.group(1).split(".")[-1]
                        cur["col"], cur["expr"] = col, col
            r = re.search(r"Rows Removed by Filter:\s*(\d+)", ln)
            if r: cur["removed"] = int(r.group(1))

    for n in nodes:
        scanned = (n["rows"] + n["removed"]) * n["loops"]
        returned = n["rows"] * n["loops"]
        sel = returned / scanned if scanned else 1.0
        if sel < 0.15 and scanned >= 1000:
            findings.append({
                "type": "missing_index", "table": n["table"], "column": n["col"], "columns": n["expr"],
                "scanned": scanned, "returned": returned, "selectivity": round(sel*100, 4),
                "fix": f"CREATE INDEX CONCURRENTLY idx_{n['idxtbl']}_{n['col']} ON {n['table']} ({n['expr']});"
            })
        # stale statistics: planner's row estimate wildly off from actual -> bad plan choices
        act = returned
        est = n["est"] * n["loops"]
        if act >= 100:
            ratio = max(act, est) / max(1, min(act, est))
            if ratio >= 10:
                findings.append({
                    "type": "stale_stats", "table": n["table"],
                    "estimated": n["est"], "actual": n["rows"], "ratio": round(ratio, 1),
                    "advice": f"Planner estimate ({n['est']}) is {ratio:.0f}x off from actual ({n['rows']}) "
                              f"on {n['table']}; run ANALYZE {n['table']}; (stale stats cause bad plans)."
                })
    if nested and len(nodes) > 1:
        findings.append({"type": "nested_loop", "advice": "Index the inner join/filter key to remove O(N*M) amplification."})
    if disk_sort:
        findings.append({"type": "disk_sort", "advice": "Add an ORDER BY index or raise work_mem to avoid disk spill."})
    hb = re.search(r"Hash Batches:\s*(\d+)", explain)
    if hb and int(hb.group(1)) > 1:
        findings.append({"type": "hash_spill", "advice": "Hash join spilled to disk (multiple batches); raise work_mem to keep it in memory."})
    if re.search(r"select \*", sql, re.I):
        findings.append({"type": "select_star", "advice": "Replace SELECT * with explicit columns to cut heap + network I/O."})
    return {"execution_ms": exec_ms, "buffers_hit": hit, "buffers_read": read, "findings": findings}

def report(sql, explain):
    r = analyze(sql, explain)
    print(f"Execution: {r['execution_ms']} ms | buffers hit={r['buffers_hit']} read={r['buffers_read']}")
    for i, f in enumerate(r["findings"], 1):
        if f["type"] == "missing_index":
            print(f"[{i}] MISSING INDEX on {f['table']} ({f['columns']}) "
                  f"(scanned {f['scanned']}->{f['returned']}, sel {f['selectivity']}%)\n    {f['fix']}")
        else:
            print(f"[{i}] {f['type'].upper()}: {f['advice']}")
    if not r["findings"]:
        print("No issues found.")
    return r


def _cli(argv=None):
    """CLI: `sql-explain-advisor plan.txt` or pipe EXPLAIN output via stdin.
    psql -c "EXPLAIN (ANALYZE) SELECT ..." | sql-explain-advisor --sql "SELECT ..." """
    import argparse, sys
    p = argparse.ArgumentParser(
        prog="sql-explain-advisor",
        description="Analyze PostgreSQL EXPLAIN (ANALYZE) output and suggest indexes + query fixes.")
    p.add_argument("file", nargs="?", help="file with EXPLAIN output; omit to read stdin (pipe-friendly)")
    p.add_argument("--sql", default="", help="the SQL query text (enables the SELECT * check)")
    p.add_argument("--json", action="store_true", help="print findings as JSON instead of a report")
    a = p.parse_args(argv)
    try:
        explain = open(a.file, encoding="utf-8").read() if a.file else sys.stdin.read()
    except OSError as e:
        p.error(str(e))
    if not explain.strip():
        p.error("no EXPLAIN input (give a file path or pipe EXPLAIN output via stdin)")
    if a.json:
        print(_json.dumps(analyze(a.sql, explain), indent=2))
    else:
        report(a.sql, explain)
