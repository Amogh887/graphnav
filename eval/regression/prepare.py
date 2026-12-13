import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.regression.refs import RefError, git

DEFAULT_CACHE = Path(os.environ.get("GRAPHNAV_REGRESS_CACHE", "~/.cache/graphnav-regress")).expanduser()
BUILD_JOBS = 2
BUILD_TIMEOUT = 3600
GRAPH_REL = Path("graphify-out") / "graph.json"


def find_graphify():
    beside = Path(sys.executable).parent / ("graphify.exe" if os.name == "nt" else "graphify")
    if beside.is_file() and os.access(beside, os.X_OK):
        return str(beside)
    found = shutil.which("graphify")
    if not found:
        raise RuntimeError("graphify not found beside the interpreter or on PATH")
    return found


def graphify_version(graphify):
    try:
        proc = subprocess.run([graphify, "--version"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (proc.stdout or proc.stderr).strip()
    return text.split()[-1] if text else None


def has_commit(repo, sha):
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=str(repo),
                          capture_output=True).returncode == 0


def ensure_repo(set_name, url, shas, cache_dir, source_repos=None):
    dest = Path(cache_dir) / "repos" / set_name
    if not (dest / "HEAD").exists() and not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        source = Path(source_repos) / set_name if source_repos else None
        if source is not None and (source / ".git").exists():
            git("clone", "--quiet", "--shared", "--no-checkout", str(source), str(dest), cwd=dest.parent)
            git("remote", "set-url", "origin", url, cwd=dest)
            git("config", "remote.origin.promisor", "true", cwd=dest)
            git("config", "remote.origin.partialclonefilter", "blob:none", cwd=dest)
        else:
            git("clone", "--quiet", "--filter=blob:none", "--no-checkout", url, str(dest), cwd=dest.parent,
                timeout=3600)
    missing = [s for s in shas if not has_commit(dest, s)]
    for sha in missing:
        git("fetch", "--quiet", "--filter=blob:none", "origin", sha, cwd=dest, timeout=3600)
    return dest


def tree_head(path):
    try:
        return git("rev-parse", "HEAD", cwd=path, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return ""


def write_stamp(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def link_reused(case, tree, stamp, reuse_dir, gversion):
    src = Path(reuse_dir).expanduser().resolve() / case["id"]
    if not (src / GRAPH_REL).is_file():
        return False
    if tree_head(src) != case["sha"]:
        print(f"[prepare] {case['id']}: reuse tree HEAD differs from manifest sha; rebuilding", file=sys.stderr)
        return False
    if tree.is_symlink() or tree.exists():
        return False
    tree.symlink_to(src, target_is_directory=True)
    write_stamp(stamp, {"id": case["id"], "sha": case["sha"], "source": "reused", "reused_from": str(src),
                        "graphify_at_link": gversion, "linked_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    return True


def build_tree(case, tree, stamp, repo, graphify, gversion):
    if tree.is_symlink():
        tree.unlink()
    if not tree.exists():
        git("worktree", "prune", cwd=repo, check=False)
        git("worktree", "add", "--detach", "--quiet", "--force", str(tree), case["sha"], cwd=repo, timeout=3600)
    log = tree.parent / f"{case['id']}.build.log"
    start = time.monotonic()
    with open(log, "wb") as out:
        try:
            proc = subprocess.run([graphify, "update", str(tree), "--force"], cwd=str(tree), stdout=out,
                                  stderr=subprocess.STDOUT, timeout=BUILD_TIMEOUT)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc = None
    secs = round(time.monotonic() - start, 1)
    ok = rc == 0 and (tree / GRAPH_REL).is_file()
    if ok:
        write_stamp(stamp, {"id": case["id"], "sha": case["sha"], "source": "built", "graphify": gversion,
                            "build_secs": secs, "built_at": time.strftime("%Y-%m-%dT%H:%M:%S")})
    return {"id": case["id"], "ok": ok, "rc": rc, "secs": secs, "log": str(log)}


def tree_ready(case, tree, stamp):
    if not (tree / GRAPH_REL).is_file() or not stamp.is_file():
        return False
    try:
        data = json.loads(stamp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return data.get("sha") == case["sha"]


def prepare(cases, cache_dir, reuse_dir=None, source_repos=None, jobs=BUILD_JOBS, log=print):
    cache_dir = Path(cache_dir)
    trees_dir = cache_dir / "trees"
    trees_dir.mkdir(parents=True, exist_ok=True)
    graphify = find_graphify()
    gversion = graphify_version(graphify)
    ready, to_build, reused = {}, [], 0
    for case in cases:
        tree = trees_dir / case["id"]
        stamp = trees_dir / f"{case['id']}.stamp.json"
        if tree_ready(case, tree, stamp):
            ready[case["id"]] = tree
        elif reuse_dir and link_reused(case, tree, stamp, reuse_dir, gversion):
            ready[case["id"]] = tree
            reused += 1
        else:
            to_build.append(case)
    failures = []
    if to_build:
        by_set = {}
        for case in to_build:
            by_set.setdefault(case["set"], []).append(case)
        repos = {}
        for set_name, group in by_set.items():
            try:
                repos[set_name] = ensure_repo(set_name, group[0]["repo_url"], sorted({c["sha"] for c in group}),
                                              cache_dir, source_repos)
            except (RefError, subprocess.TimeoutExpired) as exc:
                failures.extend({"id": c["id"], "ok": False, "error": str(exc)} for c in group)
        buildable = [c for c in to_build if c["set"] in repos]
        log(f"[prepare] building {len(buildable)} graph(s) with graphify {gversion}, {jobs} at a time")

        def job(case):
            tree = trees_dir / case["id"]
            try:
                return build_tree(case, tree, trees_dir / f"{case['id']}.stamp.json", repos[case["set"]],
                                  graphify, gversion)
            except (RefError, OSError, subprocess.TimeoutExpired) as exc:
                return {"id": case["id"], "ok": False, "error": str(exc)}

        with ThreadPoolExecutor(max(1, min(jobs, BUILD_JOBS))) as pool:
            for res in pool.map(job, buildable):
                log(f"[prepare] {res['id']}: {'ok' if res['ok'] else 'FAILED'} {res.get('secs', '')}")
                if res["ok"]:
                    ready[res["id"]] = trees_dir / res["id"]
                else:
                    failures.append(res)
    log(f"[prepare] {len(ready)}/{len(cases)} trees ready ({reused} newly linked, {len(failures)} failed)")
    return {"trees": ready, "failures": failures, "graphify": gversion}


def main(argv=None):
    from eval.regression.manifest import load_manifest, select_cases
    p = argparse.ArgumentParser(description="Build or link the regression case trees")
    p.add_argument("--cache", default=str(DEFAULT_CACHE))
    p.add_argument("--reuse-trees", default=None, metavar="DIR")
    p.add_argument("--source-repos", default=None, metavar="DIR")
    p.add_argument("--sets", default=None)
    args = p.parse_args(argv)
    sets = [s.strip() for s in args.sets.split(",") if s.strip()] if args.sets else None
    result = prepare(select_cases(load_manifest(), sets), Path(args.cache).expanduser(), args.reuse_trees,
                     args.source_repos)
    sys.exit(1 if result["failures"] else 0)


if __name__ == "__main__":
    main()
