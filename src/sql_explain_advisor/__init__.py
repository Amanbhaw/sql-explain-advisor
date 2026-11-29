"""
sql-explain-advisor — parse PostgreSQL EXPLAIN (ANALYZE) output and suggest fixes.
Detects Seq Scans with low selectivity (missing indexes), nested-loop amplification,
disk sorts, and SELECT * bloat. Pure Python, zero dependencies.
"""
import re

def analyze(sql: str, explain: str):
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
        m = re.search(r"Seq Scan on (\w+)", ln)
        if m:
            cur = {"table": m.group(1), "col": "id", "rows": 0, "removed": 0, "loops": 1}
            a = re.search(r"actual time=[\d.]+\.\.[\d.]+ rows=(\d+) loops=(\d+)", ln)
            if a: cur["rows"], cur["loops"] = int(a.group(1)), int(a.group(2))
            nodes.append(cur)
        elif cur is not None:
            f = re.search(r"Filter: \(+([\w.]+)", ln)
            if f: cur["col"] = f.group(1)
            r = re.search(r"Rows Removed by Filter:\s*(\d+)", ln)
            if r: cur["removed"] = int(r.group(1))

    for n in nodes:
        scanned = (n["rows"] + n["removed"]) * n["loops"]
        returned = n["rows"] * n["loops"]
        sel = returned / scanned if scanned else 1.0
        if sel < 0.15 and scanned >= 1000:
            findings.append({
                "type": "missing_index", "table": n["table"], "column": n["col"],
                "scanned": scanned, "returned": returned, "selectivity": round(sel*100, 4),
                "fix": f"CREATE INDEX CONCURRENTLY idx_{n['table']}_{n['col']} ON {n['table']} ({n['col']});"
            })
    if nested and len(nodes) > 1:
        findings.append({"type": "nested_loop", "advice": "Index the inner join/filter key to remove O(N*M) amplification."})
    if disk_sort:
        findings.append({"type": "disk_sort", "advice": "Add an ORDER BY index or raise work_mem to avoid disk spill."})
    if re.search(r"select \*", sql, re.I):
        findings.append({"type": "select_star", "advice": "Replace SELECT * with explicit columns to cut heap + network I/O."})
    return {"execution_ms": exec_ms, "buffers_hit": hit, "buffers_read": read, "findings": findings}

def report(sql, explain):
    r = analyze(sql, explain)
    print(f"Execution: {r['execution_ms']} ms | buffers hit={r['buffers_hit']} read={r['buffers_read']}")
    for i, f in enumerate(r["findings"], 1):
        if f["type"] == "missing_index":
            print(f"[{i}] MISSING INDEX on {f['table']}.{f['column']} "
                  f"(scanned {f['scanned']}->{f['returned']}, sel {f['selectivity']}%)\n    {f['fix']}")
        else:
            print(f"[{i}] {f['type'].upper()}: {f['advice']}")
    return r
