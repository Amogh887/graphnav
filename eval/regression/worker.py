import importlib.util
import json
import os
import resource
import sys
import time
from pathlib import Path


def load_metrics():
    path = Path(__file__).resolve().parent / "metrics.py"
    spec = importlib.util.spec_from_file_location("_regress_metrics", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


metrics = load_metrics()
FULL_TOP_K = 20


def import_ref(ref_dir):
    import graphnav
    from graphnav import graph_query
    from graphnav.config import GraphConfig, QueryConfig
    loaded = Path(graphnav.__file__).resolve()
    if Path(ref_dir).resolve() not in loaded.parents:
        raise SystemExit(f"graphnav imported from {loaded}, expected under {ref_dir}")
    return graph_query, QueryConfig(), GraphConfig()


def present(cfg, mapping):
    return {key: getattr(cfg, attr) for key, attr in mapping.items() if hasattr(cfg, attr)}


def build_index(gq, cfg, gcfg, graph_path, graph, tree):
    wanted = {"relation_weights": cfg.edge_relation_weights, "graph": graph, "repo_root": str(tree)}
    wanted.update(present(cfg, {"index_bodies": "index_file_bodies"}))
    kwargs = metrics.accepted_kwargs(gq.GraphIndex, wanted)
    return gq.GraphIndex(str(graph_path), list(gcfg.skip_patterns), **kwargs), sorted(kwargs)


def query_kwargs(gq, cfg, arm):
    wanted = {"community_boost_weight": cfg.community_boost_weight, "bm25_k1": cfg.bm25_k1,
              "bm25_b": cfg.bm25_b, "edge_boost_weight": cfg.edge_boost_weight, "recency": None,
              "recency_boost_weight": cfg.recency_boost_weight}
    wanted.update(present(cfg, {"clean_query": "clean_query", "demote_docs": "demote_docs"}))
    if arm == "full":
        wanted["keep_ratio"] = 0.0
    return metrics.accepted_kwargs(gq.query_files, wanted)


def arm_top_k(cfg, arm):
    return cfg.top_k if arm == "served" else FULL_TOP_K


def run_retrieval(job):
    gq, cfg, gcfg = import_ref(job["ref_dir"])
    arms = {arm: (arm_top_k(cfg, arm), query_kwargs(gq, cfg, arm)) for arm in ("served", "full")}
    index_keys = None
    with open(job["out"], "w", encoding="utf-8") as out:
        for case in job["cases"]:
            tree = Path(case["tree"]).resolve()
            row = {"id": case["id"], "set": case["set"]}
            try:
                graph_path = tree / "graphify-out" / "graph.json"
                with open(graph_path, encoding="utf-8") as f:
                    graph = json.load(f)
                start = time.perf_counter()
                index, index_keys = build_index(gq, cfg, gcfg, graph_path, graph, tree)
                row["index_secs"] = round(time.perf_counter() - start, 3)
                del graph
                for arm, (top_k, kwargs) in arms.items():
                    files = [r.source_file for r in gq.query_files(case["question"], index, top_k, **kwargs)]
                    row[arm] = metrics.coverage_at(files, case["gold"])
                    row[f"{arm}_files"] = files[:FULL_TOP_K]
            except Exception as exc:
                zero = {str(k): 0.0 for k in metrics.KS}
                row.update(served=zero, full=zero, error=f"{type(exc).__name__}: {exc}"[:500])
            out.write(json.dumps(row) + "\n")
            out.flush()
    return {"served_top_k": cfg.top_k, "full_top_k": FULL_TOP_K, "index_kwargs": index_keys,
            "query_kwargs": {arm: sorted(kw) for arm, (_, kw) in arms.items()},
            "query_config": {k: v for k, v in vars(cfg).items() if not isinstance(v, dict)}}


def peak_rss_mb():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024


def run_perf(job):
    gq, cfg, gcfg = import_ref(job["ref_dir"])
    tree = Path(job["tree"]).resolve()
    graph_path = tree / "graphify-out" / "graph.json"
    start = time.perf_counter()
    with open(graph_path, encoding="utf-8") as f:
        graph = json.load(f)
    load_secs = time.perf_counter() - start
    start = time.perf_counter()
    index, _ = build_index(gq, cfg, gcfg, graph_path, graph, tree)
    build_secs = time.perf_counter() - start
    kwargs = query_kwargs(gq, cfg, "served")
    start = time.perf_counter()
    for q in job["queries"]:
        gq.query_files(q, index, cfg.top_k, **kwargs)
    query_secs = time.perf_counter() - start
    return {"load_secs": round(load_secs, 4), "build_secs": round(build_secs, 4),
            "query_secs": round(query_secs, 4), "n_queries": len(job["queries"]),
            "peak_rss_mb": round(peak_rss_mb(), 1), "pid": os.getpid()}


def main():
    job = json.load(sys.stdin)
    result = run_retrieval(job) if job["mode"] == "retrieval" else run_perf(job)
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    main()
