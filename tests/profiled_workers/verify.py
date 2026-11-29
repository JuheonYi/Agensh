"""Compare counters from recording.sqlite (including actual metric clocks) to the independent workload oracle."""

import json
import sqlite3
import sys
import urllib.request
import os
import subprocess
from pathlib import Path
from llm_evidence import compare_calls

t = Path(sys.argv[1]).resolve()
r = t / "data"
w = t
binary = Path(sys.argv[2]).resolve()
names = {}
expected = {}
own = {}
gaps = {}
unavailable = None
for name in "AB":
    text = (w / (name + ".log")).read_text()
    assert (
        "final HOME/workspace archive complete" in text
        and "FINISH " + name + " 0" in text
    ), text[-900:]
    line = next(l for l in text.splitlines() if l.startswith("TURNS "))
    n, sid, a, b = json.loads(line[6:])
    names[sid] = n
    gaps[n] = (a, b)
    expected[n] = [
        json.loads(l.split(" ", 3)[3]) for l in text.splitlines() if l.startswith("IO ")
    ]
    own[n] = {(i["pid"], f"{i['ns']}:{i['ticks']}") for i in expected[n]}
    assert len(expected[n]) == (1 if n == "A" else 2)
    if n == "A":
        unavailable = tuple(
            map(
                float,
                next(
                    l for l in text.splitlines() if l.startswith("UNAVAILABLE_WINDOW")
                ).split()[1:],
            )
        )
assert own["A"].isdisjoint(own["B"])
summary = {}
ids = {}
for f in r.glob("recordings/*/*/recording.sqlite"):
    db = sqlite3.connect(f.as_uri() + "?mode=ro", uri=True)
    assert db.execute("pragma quick_check").fetchone() == ("ok",)
    ds = sqlite3.connect((f.parent / "analysis.sqlite").as_uri() + "?mode=ro", uri=True)
    assert ds.execute("pragma quick_check").fetchone() == ("ok",)
    ds.close()
    sess = json.loads(db.execute("select data from session").fetchone()[0])
    n = names[sess["native_id"]]
    ids[n] = sess["id"]
    assert json.loads((f.parent / "display-name.json").read_text())["display_name"] == n
    segs = [
        json.loads(row[0])
        for row in db.execute("select data from segments order by key")
    ]
    log = (w / (n + ".log")).read_text().splitlines()
    runtime = json.loads(next(line[8:] for line in log if line.startswith("RUNTIME ")))
    llm = compare_calls(runtime["usage"], db.execute("""SELECT json_extract(e.envelope,'$.llm.request_id'),
                                      json_extract(e.envelope,'$.llm.server_ms')
                                   FROM llm_calls c JOIN event_records e
                                   ON c.segment=e.segment AND c.end_event=e.id
                                   WHERE json_extract(e.envelope,'$.llm.request_id') IS NOT NULL"""))
    receipt = json.loads(next(line[7:] for line in log if line.startswith("SEALED ")))
    assert receipt["status"] == "complete"
    assert {(ref["provider"],ref["session"],ref["segment"]) for ref in receipt["recordings"]} == {
        ("copilot-cli",sess["id"],s["id"]) for s in segs}
    for ref in receipt["recordings"]:
        cov = json.loads(subprocess.check_output([binary, "_verify-worker-segment",r,
                                                  ref["provider"],ref["session"],ref["segment"]]))
        if n=="A":
            assert not cov["complete"]
            for kind in ("disk","network"):
                assert any(a < unavailable[1] and b > unavailable[0]
                           for a,b in cov["metrics"][kind]["gaps"]),cov
        else:
            # Startup/exit boundaries can be partial. A measured CPU/RSS and
            # I/O stream in the unaffected worker must remain distinguishable.
            assert all(m["valid_frames"] > 0 for m in cov["metrics"].values())
    assert len(segs) == (1 if n == "A" else 2) and all(
        m["ended"] > m["started"] for m in segs
    )
    roots = [m["runtime"] for m in segs]
    rows = []
    idle = missing = 0
    for ts, dim, met, data in db.execute(
        "select s.time,d.body,m.body,s.data from sample_records s join dictionaries d on d.id=s.dimensions join dictionaries m on m.id=s.metrics"
    ):
        dim = json.loads(dim)
        ident = dim.get("identity", {})
        b = json.loads(data)
        v = dict(zip(json.loads(met), b.get("values", [])))
        k = ident.get("pid"), ident.get("start")
        assert k not in own["B" if n == "A" else "A"]
        rows.append((ts, k, v, b.get("metric_times", {}), dim))
        if ident in roots and "ram_rss_bytes" in v:
            if gaps[n][0] + 0.2 < ts < gaps[n][1] - 0.2:
                idle += 1
            if (
                n == "A"
                and unavailable[0] + 1 < ts < unavailable[1]
                and "disk_write_bytes" not in v
                and "network_sent_bytes" not in v
            ):
                missing += 1
    assert idle > 0 and (n != "A" or missing > 0), (n, idle, missing)
    checks = []
    for witness in expected[n]:
        key = witness["pid"], f"{witness['ns']}:{witness['ticks']}"
        rr = [(t, v, clock) for t, k, v, clock, _ in rows if k == key]
        assert rr, (n, key)
        for i, op in enumerate(witness["ops"]):
            until = (
                witness["ops"][i + 1]["start"] - 0.25
                if i + 1 < len(witness["ops"])
                else op["end"] + 4
            )
            measure = {}
            for metric in (
                "disk_write_bytes",
                "network_sent_bytes",
                "network_received_bytes",
                "network_local_sent_bytes",
            ):
                # Use each cumulative counter's actual observation clock, not the frame's advertised start.
                obs = sorted(
                    (clock.get(metric, ts), v[metric])
                    for ts, v, clock in rr
                    if metric in v
                )
                pre = [x for tm, x in obs if tm < op["start"]]
                post = [x for tm, x in obs if op["end"] + 0.25 < tm < until]
                assert pre and post, (n, key, metric, op, obs)
                measure[metric] = post[-1] - pre[-1]
            assert (
                measure["disk_write_bytes"] == op["disk"]
                and measure["network_sent_bytes"]
                == measure["network_local_sent_bytes"]
                == measure["network_received_bytes"]
                == op["received"]
            ), (n, op, measure)
            checks.append(
                {
                    "phase": i,
                    "operation": op["op"],
                    "payload": op["bytes"],
                    "disk": measure["disk_write_bytes"],
                    "tx_local": measure["network_sent_bytes"],
                    "rx": measure["network_received_bytes"],
                }
            )
    summary[n] = {
        "cli_version": runtime["version"],
        **llm,
        "segments": len(segs),
        "idle_samples": idle,
        "unavailable_without_observer": missing,
        "counter_checks": checks,
    }
    db.close()
assert len(ids) == 2
p = subprocess.Popen(
    [binary, "web-ui", "--data-root", r],
    stdout=subprocess.PIPE,
    text=True,
    env=dict(
        os.environ, AGENT_PROFILER_TEST_ROOT=str(w / "empty"), AGENT_PROFILER_PORT="0"
    ),
)
try:
    url = p.stdout.readline().strip().split()[-1]
    items = json.load(urllib.request.urlopen(url + "/api/sessions", timeout=6))
    assert {x["id"] for x in items["items"]} == set(ids.values()) and items[
        "total"
    ] == 2
finally:
    p.terminate()
    p.wait(timeout=10)
res = {
    "complete": all(worker["llm_status"] == "PASS" for worker in summary.values()),
    "build": subprocess.check_output([binary, "build-id"], text=True).strip(),
    "store": str(r),
    "workers": summary,
    "web_ui_sessions": 2,
    "integrity": "raw and analysis quick_check OK",
    "engine": "actual Copilot ACP, local mock inference; no external model or grading",
    "unrelated_worker_counts": False,
}
print(json.dumps(res, indent=2))
(t / "verification.json").write_text(json.dumps(res, indent=2) + "\n")
if not res["complete"]:
    raise SystemExit("per-call LLM evidence incomplete or mismatched; see verification.json")
