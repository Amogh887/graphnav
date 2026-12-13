import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.regression import freshness, perf, report, rules
from eval.regression.contextbench import load_questions, resolve_parquet, sha256_of
from eval.regression.manifest import ManifestError, load_manifest, select_cases
from eval.regression.prepare import DEFAULT_CACHE, find_graphify, graphify_version, prepare
from eval.regression.refs import WorkerError, candidate, finish_worker, latest_version_tag, materialise, start_worker

CHECKS = ("retrieval", "freshness", "perf")
RESULTS_DIR = Path(__file__).resolve().parent / "results"
WORKERS_PER_REF = 2
RETRIEVAL_TIMEOUT = 4 * 3600


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def parse_list(text, allowed=None, what="value"):
    items = [s.strip() for s in text.split(",") if s.strip()]
    if not items:
        raise argparse.ArgumentTypeError(f"empty {what} list")
    if allowed is not None:
        bad = [s for s in items if s not in allowed]
        if bad:
            raise argparse.ArgumentTypeError(f"unknown {what}: {', '.join(bad)} (choose from {', '.join(allowed)})")
    return items


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Compare a baseline git ref of GraphNav against the working tree")
    p.add_argument("--baseline", default=None, help="git ref (default: latest v* tag)")
    p.add_argument("--perf-baseline", default=None, help="git ref for the perf check (default: --baseline)")
    p.add_argument("--only", type=lambda s: parse_list(s, CHECKS, "check"), default=list(CHECKS))
    p.add_argument("--sets", type=lambda s: parse_list(s, None, "set"), default=None)
    p.add_argument("--cache", default=str(DEFAULT_CACHE))
    p.add_argument("--reuse-trees", default=None, metavar="DIR")
    p.add_argument("--source-repos", default=None, metavar="DIR",
                   help="directory of existing clones named by set (django, cli, ...) to clone --shared from")
    p.add_argument("--contextbench", default=None, metavar="PATH")
    p.add_argument("--results", default=str(RESULTS_DIR), metavar="DIR")
    return p.parse_args(argv)


def shard(cases, n):
    return [cases[i::n] for i in range(n)]


def run_retrieval(sides, jobs_cases, out_dir):
    procs = []
    for side, ref in sides.items():
        for i, part in enumerate(shard(jobs_cases, WORKERS_PER_REF)):
            if not part:
                continue
            out = out_dir / f".retrieval_{side}_{i}.jsonl"
            proc, job = start_worker(ref, {"mode": "retrieval", "cases": part, "out": str(out)})
            procs.append((side, out, proc, job))
    log(f"[retrieval] {len(procs)} worker processes running")
    meta, rows, failures = {}, {side: [] for side in sides}, []
    for side, out, proc, job in procs:
        try:
            meta[side] = finish_worker(proc, job, RETRIEVAL_TIMEOUT)
        except WorkerError as exc:
            failures.append(f"{side}: {exc}")
        if out.exists():
            rows[side].extend(json.loads(l) for l in out.read_text(encoding="utf-8").splitlines() if l.strip())
            out.unlink()
    if failures:
        raise WorkerError("; ".join(failures))
    for side, side_rows in rows.items():
        side_rows.sort(key=lambda r: r["id"])
        (out_dir / f"retrieval_{side}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in side_rows),
                                                         encoding="utf-8")
    return rows, meta


def info_rows(cases, rows):
    present = {c["set"] for c in cases}
    groups = [(name, members) for name, members in report.INFO_GROUPS if all(m in present for m in members)]
    groups.append(("all", tuple(sorted(present))))
    out = []
    for name, members in groups:
        ids = [c["id"] for c in cases if c["set"] in members]
        for arm in rules.ARMS:
            out.append((name, arm, rules.aggregate(rows["baseline"], rows["candidate"], ids, arm)))
    return out


def keep_awake():
    caffeinate = shutil.which("caffeinate") if sys.platform == "darwin" else None
    if caffeinate:
        subprocess.Popen([caffeinate, "-i", "-w", str(os.getpid())], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)


def main(argv=None):
    args = parse_args(argv)
    keep_awake()
    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    cache = Path(args.cache).expanduser().resolve()
    phase = {}
    t = time.time()
    manifest = load_manifest()
    cases = select_cases(manifest, args.sets)
    base_name = args.baseline or latest_version_tag()
    baseline = materialise(base_name, cache)
    cand = candidate()
    perf_ref = baseline
    if "perf" in args.only and args.perf_baseline and args.perf_baseline != base_name:
        perf_ref = materialise(args.perf_baseline, cache)
    log(f"[run] baseline {baseline.name} {baseline.sha[:7]} at {baseline.path}; candidate {cand.label}")
    needs_trees = list(cases) if "retrieval" in args.only else []
    if "perf" in args.only:
        known = {c["id"] for c in needs_trees}
        needs_trees += [c for c in manifest["cases"] if c["set"] == perf.PERF_SET and c["id"] not in known]
    questions, parquet = {}, None
    if needs_trees:
        parquet = resolve_parquet(cache, args.contextbench)
        questions = load_questions(parquet, needs_trees)
    prep = prepare(needs_trees, cache, args.reuse_trees, args.source_repos, log=log) if needs_trees else \
        {"trees": {}, "failures": [], "graphify": graphify_version(find_graphify())}
    phase["prepare"] = time.time() - t
    trees = prep["trees"]
    out_dir = Path(args.results).expanduser().resolve() / \
        f"{time.strftime('%Y%m%d-%H%M%S')}_{baseline.label}_vs_{cand.label}"
    out_dir.mkdir(parents=True, exist_ok=False)
    meta = {"started": started, "args": vars(args), "cache": str(cache), "graphify": prep["graphify"],
            "baseline": {"name": baseline.name, "sha": baseline.sha, "path": str(baseline.path)},
            "candidate": {"name": cand.name, "sha": cand.sha, "label": cand.label, "path": str(cand.path)},
            "contextbench": {"path": str(parquet), "sha256": sha256_of(parquet)} if parquet else None,
            "tree_failures": [f["id"] for f in prep["failures"]], "phase_secs": phase, "workers": {}}
    checks, sections = {}, {}
    sides = {"baseline": baseline, "candidate": cand}

    if "retrieval" in args.only:
        t = time.time()
        run_cases = [c for c in cases if c["id"] in trees]
        meta["n_cases"] = len(run_cases)
        jobs = [{"id": c["id"], "set": c["set"], "tree": str(trees[c["id"]]), "question": questions[c["id"]],
                 "gold": c["gold_files"]} for c in run_cases]
        rows, meta["workers"] = run_retrieval(sides, jobs, out_dir)
        result = rules.compare_retrieval(rows["baseline"], rows["candidate"])
        meta["baseline_errors"] = sorted(r["id"] for r in rows["baseline"] if r.get("error"))
        reasons = [f"{g['set']}/{g['arm']}" for g in result["groups"] if not g["passed"]]
        if result["candidate_errors"]:
            reasons.append(f"{len(result['candidate_errors'])} candidate error(s)")
        if result["missing"]:
            reasons.append(f"{len(result['missing'])} case(s) missing a result")
        if prep["failures"]:
            reasons.append(f"{len(prep['failures'])} tree(s) could not be prepared")
        checks["retrieval"] = {"passed": result["passed"] and not prep["failures"], "reasons": reasons}
        sections.update(retrieval=result, info_rows=info_rows(run_cases, rows))
        phase["retrieval"] = time.time() - t

    if "perf" in args.only:
        t = time.time()
        case_id = perf.largest_tree(manifest["cases"], trees)
        if case_id is None:
            checks["perf"] = {"passed": False, "reasons": ["no django tree available"]}
        else:
            queries = perf.perf_queries(manifest["cases"], questions)
            res = perf.run_perf({"baseline": perf_ref, "candidate": cand}, trees[case_id], queries, log=log)
            reasons = rules.perf_verdict(res["baseline"]["median"], res["candidate"]["median"])
            checks["perf"] = {"passed": not reasons, "reasons": reasons}
            sections["perf"] = {"case": case_id, "n_queries": len(queries), "repeats": perf.REPEATS,
                                "baseline_ref": f"{perf_ref.name} ({perf_ref.sha[:7]})", "results": res}
            sections["perf_reasons"] = reasons
            (out_dir / "perf.json").write_text(json.dumps(sections["perf"], indent=1), encoding="utf-8")
        phase["perf"] = time.time() - t

    if "freshness" in args.only:
        t = time.time()
        fresh = {}
        for side in ("candidate", "baseline"):
            log(f"[freshness] {side} ({sides[side].name})")
            fresh[side] = freshness.run_freshness(sides[side], side, cache, args.source_repos, log=log)
            (out_dir / f"freshness_{side}.json").write_text(json.dumps(fresh[side], indent=1), encoding="utf-8")
        verdicts = {side: rules.freshness_verdict(rec) for side, rec in fresh.items()}
        checks["freshness"] = {"passed": not verdicts["candidate"], "reasons": verdicts["candidate"]}
        sections.update(fresh=fresh, fresh_verdicts=verdicts)
        phase["freshness"] = time.time() - t

    summary = report.render(meta, checks, retrieval=sections.get("retrieval"), info_rows=sections.get("info_rows", ()),
                            fresh=sections.get("fresh"), fresh_verdicts=sections.get("fresh_verdicts"),
                            perf=sections.get("perf"), perf_reasons=sections.get("perf_reasons"))
    (out_dir / "summary.md").write_text(summary + "\n", encoding="utf-8")
    meta["checks"] = checks
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8")
    print(summary)
    log(f"[run] results in {out_dir}")
    return 0 if all(v["passed"] for v in checks.values()) else 1


def entry():
    try:
        code = main()
    except (ManifestError, RuntimeError) as exc:
        log(f"[run] error: {exc}")
        code = 2
    except KeyboardInterrupt:
        log("[run] interrupted")
        code = 130
    sys.exit(code)


if __name__ == "__main__":
    entry()
