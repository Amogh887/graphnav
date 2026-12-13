import statistics
from pathlib import Path

from eval.regression.refs import run_worker

REPEATS = 3
N_QUERIES = 20
PERF_SET = "django"
WORKER_TIMEOUT = 1800


def largest_tree(cases, trees, set_name=PERF_SET):
    best = None
    for case in cases:
        if case["set"] != set_name or case["id"] not in trees:
            continue
        size = (Path(trees[case["id"]]) / "graphify-out" / "graph.json").stat().st_size
        if best is None or size > best[0]:
            best = (size, case["id"])
    return best[1] if best else None


def perf_queries(cases, questions, set_name=PERF_SET, n=N_QUERIES):
    ids = sorted(c["id"] for c in cases if c["set"] == set_name and c["id"] in questions)
    return [questions[i] for i in ids[:n]]


def median_summary(samples):
    keys = ("load_secs", "build_secs", "query_secs", "peak_rss_mb")
    return {k: statistics.median(s[k] for s in samples) for k in keys} | {"repeats": len(samples)}


def run_perf(sides, tree, queries, repeats=REPEATS, log=print):
    samples = {name: [] for name in sides}
    for rep in range(repeats):
        for name, ref in sides.items():
            res = run_worker(ref, {"mode": "perf", "tree": str(tree), "queries": queries}, WORKER_TIMEOUT)
            samples[name].append(res)
            log(f"[perf] {name} rep {rep + 1}: build {res['build_secs']:.2f}s query {res['query_secs']:.2f}s "
                f"rss {res['peak_rss_mb']:.0f}MB")
    return {name: {"median": median_summary(s), "samples": s} for name, s in samples.items()}
