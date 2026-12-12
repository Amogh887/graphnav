import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

from eval.regression.prepare import ensure_repo
from eval.regression.refs import git, ref_env

try:
    import psutil
except ImportError:
    psutil = None

CLI_URL = "https://github.com/cli/cli.git"
CLI_SHA = "402901daf95f1035868ff9b3ca73ed4e5a9c9e5c"
SCENARIOS = ("add_func_shallow", "add_func_deep", "new_file", "rename_file", "delete_func", "rebuild_window")
CAP_SECS = 120.0
POLL_INTERVAL = 5.0
STABILITY_WINDOW = 15.0
WINDOW_MIN_SECS = 60.0
WINDOW_INTERVAL = 0.5
COOLDOWN_WAIT = 61.0
MTIME_SETTLE_SECS = 2.0
QUIESCE_LIMIT = 900.0
PROBE_TIMEOUT = 120
INIT_TIMEOUT = 1800
OUTPUT_CAP = 500
NEW_FILE_IMPORT = "github.com/cli/cli/v2/internal/ghrepo"
NEW_FILE_CALL = 'ghrepo.New("octo", "repo")'
PROBE_TOKENS = {"find", "search", "neighbors"}
WATCH_TOKENS = {"watch"}
FIND_LINE = re.compile(r"^(.+?) — (.+?):(L?\d+(?:-L?\d+)?)?\s*$")


def truncate(text):
    return text if len(text) <= OUTPUT_CAP else text[:OUTPUT_CAP] + "...[truncated]"


def run_cmd(cmd, cwd, env, timeout=PROBE_TIMEOUT):
    start = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, timeout=timeout)
        return {"rc": proc.returncode, "stdout": proc.stdout.decode("utf-8", "replace"),
                "stderr": proc.stderr.decode("utf-8", "replace"), "secs": round(time.monotonic() - start, 3)}
    except subprocess.TimeoutExpired as exc:
        err = exc.stderr.decode("utf-8", "replace") if exc.stderr else ""
        return {"rc": None, "stdout": "", "stderr": f"TIMEOUT after {timeout}s\n{err}",
                "secs": round(time.monotonic() - start, 3)}


def dir_depth(path):
    return path.count("/")


def eligible(path):
    parts = path.split("/")
    return (path.endswith(".go") and not path.endswith("_test.go")
            and not any(x.startswith(".") or x in ("vendor", "testdata") for x in parts)
            and "mock" not in parts[-1].lower())


def select_targets(files, blobs):
    files = sorted(files)
    tokens, defs = Counter(), Counter()
    for content in blobs.values():
        tokens.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", content))
        defs.update(re.findall(r"^func (?:\([^)]*\) )?([A-Za-z_][A-Za-z0-9_]*)\(", content, flags=re.M))
    usable = [p for p in files if eligible(p)]
    shallow = next(p for p in usable if dir_depth(p) == 2)
    deep = next(p for p in usable if dir_depth(p) >= 5)
    new_dir = next(os.path.dirname(p) for p in usable if dir_depth(p) == 3 and "/ghrepo" not in p
                   and "package main" not in blobs.get(p, ""))
    candidates = []
    for p in usable:
        if not 2 <= dir_depth(p) <= 4 or p in (shallow, deep):
            continue
        for name in re.findall(r"^func ([A-Za-z_][A-Za-z0-9_]*)\(", blobs.get(p, ""), flags=re.M):
            if len(name) >= 14 and defs[name] == 1:
                candidates.append((tokens[name], p, name))
    candidates.sort()
    _, delete_file, delete_name = candidates[0]
    _, rename_file, rename_name = next(c for c in candidates if c[1] != delete_file)
    package = re.search(r"^package (\w+)", blobs[next(p for p in usable if os.path.dirname(p) == new_dir)],
                        flags=re.M).group(1)
    return {
        "add_func_shallow": {"file": shallow},
        "add_func_deep": {"file": deep, "dir_depth": dir_depth(deep)},
        "new_file": {"dir": new_dir, "package": package},
        "rename_file": {"file": rename_file, "function": rename_name},
        "delete_func": {"file": delete_file, "function": delete_name},
        "rebuild_window": {"file": shallow},
    }


def read_go_tree(wt):
    files = [p for p in git("ls-files", "--", "*.go", cwd=wt).splitlines() if p]
    blobs = {}
    for p in files:
        try:
            blobs[p] = (Path(wt) / p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
    return files, blobs


def append_func(wt, rel, name):
    with open(os.path.join(wt, rel), "a", encoding="utf-8") as f:
        f.write(f"\nfunc {name}() {{}}\n")


def delete_func(wt, rel, name):
    path = os.path.join(wt, rel)
    with open(path, encoding="utf-8") as f:
        lines = f.read().split("\n")
    start = next(i for i, l in enumerate(lines) if re.match(rf"^func {re.escape(name)}\(", l))
    end = next(i for i in range(start, len(lines)) if lines[i] == "}")
    while start > 0 and lines[start - 1].startswith("//"):
        start -= 1
    del lines[start:end + 1]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return {"deleted_lines": end + 1 - start}


def apply_edit(scenario, wt, targets, nonce):
    t = targets[scenario]
    info = {"scenario": scenario}
    if scenario in ("add_func_shallow", "add_func_deep", "rebuild_window"):
        label = {"add_func_shallow": "Shallow", "add_func_deep": "Deep", "rebuild_window": "Window"}[scenario]
        name = f"GnRegressProbe{label}{nonce}"
        append_func(wt, t["file"], name)
        info.update(file=t["file"])
        return {"name": name, "present": True, "path": t["file"]}, info
    if scenario == "new_file":
        name = f"GnRegressProbeNew{nonce}"
        rel = f"{t['dir']}/gn_regress_probe_{nonce.lower()}.go"
        body = (f"package {t['package']}\n\nimport \"{NEW_FILE_IMPORT}\"\n\n"
                f"func {name}() {{\n\t_ = {NEW_FILE_CALL}\n}}\n")
        with open(os.path.join(wt, rel), "w", encoding="utf-8") as f:
            f.write(body)
        info.update(file=rel)
        return {"name": name, "present": True, "path": rel}, info
    if scenario == "rename_file":
        old = t["file"]
        stem = os.path.splitext(os.path.basename(old))[0]
        new = f"{os.path.dirname(old)}/{stem}_gnreg{nonce.lower()}.go"
        os.rename(os.path.join(wt, old), os.path.join(wt, new))
        info.update(old=old, new=new)
        return {"name": t["function"], "present": True, "path": new}, info
    if scenario == "delete_func":
        info.update(file=t["file"], **delete_func(wt, t["file"], t["function"]))
        return {"name": t["function"], "present": False, "path": None}, info
    raise ValueError(scenario)


def classify_gn_error(res):
    err = res["stderr"]
    if res["rc"] is None:
        return "timeout"
    if "no knowledge graph" in err:
        return "graph_missing"
    if "could not read" in err:
        return "graph_unreadable"
    return "other"


def parse_find(stdout, name):
    paths = []
    for line in stdout.splitlines():
        m = FIND_LINE.match(line.strip())
        if m and re.sub(r"\(\)$", "", m.group(1).strip()) == name:
            paths.append(m.group(2))
    return paths


def is_fresh(probe, expect):
    if probe["error"]:
        return False
    if not expect["present"]:
        return not probe["found"]
    if not probe["found"]:
        return False
    if expect.get("path"):
        return any(p == expect["path"] or p.endswith("/" + expect["path"]) for p in probe["paths"])
    return True


def gn_probe(wt, name, env):
    res = run_cmd([sys.executable, "-m", "graphnav.cli", "find", name, "--root", str(wt)], wt, env)
    out = {"rc": res["rc"], "probe_secs": res["secs"], "stale_notice": "stale" in res["stderr"].lower()}
    if res["rc"] != 0:
        out.update(error={"kind": classify_gn_error(res), "stderr": truncate(res["stderr"])}, found=False, paths=[])
        return out
    paths = parse_find(res["stdout"], name)
    out.update(error=None, found=bool(paths), paths=paths)
    return out


def tree_procs(wt, include_watchers=True):
    if psutil is None:
        return []
    me = os.getpid()
    wt = str(wt)
    found = []
    for p in psutil.process_iter():
        if p.pid == me:
            continue
        try:
            cmd = p.cmdline()
            try:
                cwd = p.cwd()
            except Exception:
                cwd = ""
        except Exception:
            continue
        if not (any(wt in a for a in cmd) or cwd == wt or cwd.startswith(wt + "/")):
            continue
        argset = {os.path.basename(a) for a in cmd}
        if argset & PROBE_TOKENS or any("resource_tracker" in a for a in cmd):
            continue
        if not include_watchers and argset & WATCH_TOKENS:
            continue
        found.append((p.pid, " ".join(cmd)[:200]))
    return found


def rebuild_pid_state(wt):
    pid_path = os.path.join(wt, "graphify-out", ".graphnav-rebuild.pid")
    try:
        st = os.stat(pid_path)
        with open(pid_path) as f:
            pid = int(f.read().strip() or 0)
    except (OSError, ValueError):
        return None
    alive = False
    if pid > 0:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            alive = False
    return {"pid": pid, "alive": alive, "age": time.time() - st.st_mtime}


def quiesce(wt):
    start = time.monotonic()
    reasons = set()
    while True:
        busy = []
        state = rebuild_pid_state(wt)
        if state and (state["alive"] or state["age"] < COOLDOWN_WAIT):
            busy.append("rebuild_pid_or_cooldown")
        if tree_procs(wt, include_watchers=False):
            busy.append("indexer_process")
        if not busy:
            break
        reasons.update(busy)
        if time.monotonic() - start > QUIESCE_LIMIT:
            reasons.add(f"gave_up_after_{QUIESCE_LIMIT:.0f}s")
            break
        time.sleep(1.0)
    return {"waited_secs": round(time.monotonic() - start, 1), "reasons": sorted(reasons)}


def summarise(probes, first_fresh_at, cap):
    return {
        "first_probe_fresh": probes[0]["fresh"],
        "time_to_fresh": first_fresh_at,
        "cap_secs": cap,
        "n_probes": len(probes),
        "n_errors": sum(1 for p in probes if p["error"]),
        "error_kinds": dict(Counter(p["error"]["kind"] for p in probes if p["error"])),
        "stale_notice_first_probe": probes[0]["stale_notice"],
        "stale_notice_any": any(p["stale_notice"] for p in probes),
        "regressed_after_fresh": first_fresh_at is not None and any(
            not p["fresh"] for p in probes if p["elapsed"] > first_fresh_at),
        "probes": [{k: v for k, v in p.items() if k != "paths"} for p in probes[:60]],
    }


def poll(wt, expect, env, cap=CAP_SECS, interval=POLL_INTERVAL, min_secs=0.0, stability=STABILITY_WINDOW):
    probes = []
    t0 = time.monotonic()
    first_fresh_at = None
    k = 0
    while True:
        elapsed = time.monotonic() - t0
        p = gn_probe(wt, expect["name"], env)
        p["elapsed"] = round(elapsed, 2)
        p["fresh"] = is_fresh(p, expect)
        probes.append(p)
        if p["fresh"] and first_fresh_at is None:
            first_fresh_at = p["elapsed"]
        now = time.monotonic() - t0
        if first_fresh_at is not None and now >= min_secs and now - first_fresh_at >= stability:
            break
        if now >= cap:
            break
        k += 1
        delay = t0 + k * interval - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    return summarise(probes, first_fresh_at, cap)


def watch_graph_file(wt, stop_event, out):
    path = os.path.join(wt, "graphify-out", "graph.json")
    t0 = time.monotonic()
    missing_since = None
    while not stop_event.is_set():
        now = time.monotonic() - t0
        if os.path.exists(path):
            if missing_since is not None:
                out.append([round(missing_since, 2), round(now, 2)])
                missing_since = None
        elif missing_since is None:
            missing_since = now
        stop_event.wait(0.05)
    if missing_since is not None:
        out.append([round(missing_since, 2), None])


def rebuild_window(wt, expect, env):
    missing = []
    stop_event = threading.Event()
    th = threading.Thread(target=watch_graph_file, args=(wt, stop_event, missing), daemon=True)
    th.start()
    try:
        res = poll(wt, expect, env, cap=CAP_SECS, interval=WINDOW_INTERVAL, min_secs=WINDOW_MIN_SECS,
                   stability=0.0)
    finally:
        stop_event.set()
        th.join(timeout=2)
    res["graph_json_missing_intervals"] = missing
    return res


def fresh_worktree(repo, dest):
    if dest.exists():
        git("worktree", "remove", "--force", str(dest), cwd=repo, check=False)
        if dest.exists():
            shutil.rmtree(dest)
    git("worktree", "prune", cwd=repo, check=False)
    dest.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--detach", "--quiet", str(dest), CLI_SHA, cwd=repo, timeout=1800)


def run_freshness(ref, side, cache_dir, source_repos=None, scenarios=SCENARIOS, log=print):
    cache_dir = Path(cache_dir)
    repo = ensure_repo("cli", CLI_URL, [CLI_SHA], cache_dir, source_repos)
    wt = cache_dir / "fresh" / side
    fresh_worktree(repo, wt)
    config = cache_dir / "fresh" / "graphnav-config.toml"
    config.write_text("[mono]\nauto_rebuild = true\n", encoding="utf-8")
    env = ref_env(ref, {"GRAPHNAV_CONFIG": str(config), "DO_NOT_TRACK": "1"})
    env.pop("GRAPHNAV_NO_AUTO_REBUILD", None)
    files, blobs = read_go_tree(wt)
    targets = select_targets(files, blobs)
    nonce = f"R{int(time.time()) % 1000000:06d}"
    rec = {"side": side, "ref": ref.name, "sha": ref.sha, "worktree": str(wt), "repo_sha": CLI_SHA,
           "targets": targets, "nonce": nonce, "expected_scenarios": list(scenarios), "scenarios": {},
           "psutil": psutil is not None}
    init = run_cmd([sys.executable, "-m", "graphnav.cli", "map", "--root", str(wt)], wt, env, INIT_TIMEOUT)
    rec["init"] = {"rc": init["rc"], "secs": init["secs"], "stderr_tail": init["stderr"][-1500:]}
    if init["rc"] != 0 or not (wt / "graphify-out" / "graph.json").is_file():
        rec["fatal"] = f"graphnav map failed (rc={init['rc']})"
        return rec
    log(f"[freshness:{side}] initial map {init['secs']:.1f}s")
    settle = (wt / "graphify-out" / "graph.json").stat().st_mtime + MTIME_SETTLE_SECS - time.time()
    if settle > 0:
        time.sleep(settle)
    for scenario in scenarios:
        entry = {"pre_wait": quiesce(wt)}
        expect, entry["edit"] = apply_edit(scenario, wt, targets, nonce)
        entry["expect"] = expect
        if scenario == "rebuild_window":
            entry.update(rebuild_window(wt, expect, env))
        else:
            entry.update(poll(wt, expect, env))
        rec["scenarios"][scenario] = entry
        log(f"[freshness:{side}] {scenario}: ttf={entry['time_to_fresh']} errors={entry['error_kinds']} "
            f"stale_notice={entry['stale_notice_first_probe']}")
    rec["post_wait"] = quiesce(wt)
    return rec
