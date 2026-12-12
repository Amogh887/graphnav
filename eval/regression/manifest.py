import argparse
import json
import re
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.regression.metrics import norm

MANIFEST_PATH = Path(__file__).resolve().parent / "manifest.json"
SETS = ("django", "cli", "sympy", "svelte", "mui")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_ID = re.compile(r"^[A-Za-z0-9_.-]+$")
_URL = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(\.git)?$")
_SET_NAME = re.compile(r"^[a-z0-9_-]+$")


class ManifestError(ValueError):
    pass


def safe_relpath(path):
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        return False
    return ".." not in path.split("/")


def validate_manifest(data):
    errors = []
    if not isinstance(data, dict):
        return ["manifest must be a JSON object"]
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        return ["manifest.cases must be a non-empty list"]
    seen = set()
    repo_by_set = {}
    for n, case in enumerate(cases):
        where = f"cases[{n}]"
        if not isinstance(case, dict):
            errors.append(f"{where}: not an object")
            continue
        cid = case.get("id")
        if not isinstance(cid, str) or not _ID.match(cid):
            errors.append(f"{where}: bad id {cid!r}")
        elif cid in seen:
            errors.append(f"{where}: duplicate id {cid}")
        else:
            seen.add(cid)
            where = cid
        set_name = case.get("set")
        if not isinstance(set_name, str) or not _SET_NAME.match(set_name):
            errors.append(f"{where}: bad set {set_name!r}")
        url = case.get("repo_url")
        if not isinstance(url, str) or not _URL.match(url):
            errors.append(f"{where}: bad repo_url {url!r}")
        elif isinstance(set_name, str):
            if repo_by_set.setdefault(set_name, url) != url:
                errors.append(f"{where}: set {set_name} mixes repo URLs")
        sha = case.get("sha")
        if not isinstance(sha, str) or not _SHA.match(sha):
            errors.append(f"{where}: bad sha {sha!r}")
        gold = case.get("gold_files")
        if not isinstance(gold, list) or not gold:
            errors.append(f"{where}: gold_files must be a non-empty list")
        else:
            bad = [g for g in gold if not safe_relpath(g)]
            if bad:
                errors.append(f"{where}: unsafe gold paths {bad[:3]}")
            if len(set(gold)) != len(gold):
                errors.append(f"{where}: duplicate gold paths")
        extra = set(case) - {"id", "set", "repo_url", "sha", "gold_files"}
        if extra:
            errors.append(f"{where}: unexpected keys {sorted(extra)}")
    return errors


def load_manifest(path=MANIFEST_PATH):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc}") from exc
    errors = validate_manifest(data)
    if errors:
        raise ManifestError("invalid manifest:\n  " + "\n  ".join(errors[:20]))
    return data


def select_cases(manifest, sets=None):
    cases = manifest["cases"]
    if not sets:
        return list(cases)
    known = {c["set"] for c in cases}
    unknown = [s for s in sets if s not in known]
    if unknown:
        raise ManifestError(f"unknown set(s): {', '.join(unknown)} (known: {', '.join(sorted(known))})")
    return [c for c in cases if c["set"] in sets]


def parse_instance_lines(text):
    out = []
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 3:
            raise ManifestError(f"expected '<id> <set> <sha>', got {line!r}")
        out.append(tuple(parts))
    return out


def gold_files_from_context(raw):
    spans = json.loads(raw) if isinstance(raw, str) else raw
    return sorted({norm(s["file"]) for s in spans})


def build_manifest(instance_lines, parquet_rows, parquet_sha256):
    by_id = {r["instance_id"]: r for r in parquet_rows}
    cases = []
    for iid, set_name, sha in instance_lines:
        row = by_id.get(iid)
        if row is None:
            raise ManifestError(f"{iid} not in ContextBench parquet")
        if row["base_commit"] != sha:
            raise ManifestError(f"{iid}: instance list sha {sha} != ContextBench {row['base_commit']}")
        cases.append({"id": iid, "set": set_name, "repo_url": row["repo_url"], "sha": sha,
                      "gold_files": gold_files_from_context(row["gold_context"])})
    cases.sort(key=lambda c: (SETS.index(c["set"]) if c["set"] in SETS else len(SETS), c["set"], c["id"]))
    from eval.regression.contextbench import HF_DATASET, HF_FILE, HF_REVISION
    data = {"version": 1,
            "source": {"dataset": HF_DATASET, "file": HF_FILE, "revision": HF_REVISION,
                       "parquet_sha256": parquet_sha256},
            "cases": cases}
    errors = validate_manifest(data)
    if errors:
        raise ManifestError("generated manifest invalid:\n  " + "\n  ".join(errors[:20]))
    return data


def main(argv=None):
    from eval.regression.contextbench import read_rows, sha256_of
    p = argparse.ArgumentParser(description="Generate manifest.json from instance lists and the ContextBench parquet")
    p.add_argument("--contextbench", required=True, metavar="PATH")
    p.add_argument("--out", default=str(MANIFEST_PATH))
    p.add_argument("instance_lists", nargs="+", metavar="FILE")
    args = p.parse_args(argv)
    lines = []
    for f in args.instance_lists:
        lines.extend(parse_instance_lines(Path(f).read_text(encoding="utf-8")))
    ids = [l[0] for l in lines]
    if len(set(ids)) != len(ids):
        raise ManifestError("duplicate instance ids across lists")
    rows = read_rows(args.contextbench, ("instance_id", "repo_url", "base_commit", "gold_context"), ids)
    data = build_manifest(lines, rows, sha256_of(args.contextbench))
    Path(args.out).write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {len(data['cases'])} cases to {args.out}")


if __name__ == "__main__":
    main()
