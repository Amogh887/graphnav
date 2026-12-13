import hashlib
import os
import shutil
import ssl
import subprocess
import urllib.request
from pathlib import Path

HF_DATASET = "Contextbench/ContextBench"
HF_REVISION = "c2855792b006af41c67202d33883fb9d46362853"
HF_FILE = "data/contextbench_verified.parquet"
DOWNLOAD_URL = f"https://huggingface.co/datasets/{HF_DATASET}/resolve/{HF_REVISION}/{HF_FILE}"
PARQUET_SHA256 = "e9dcfd504cbfb849ac815a79040c793d0d92f94eecc9b5a4ee3e1445a2f8a791"
CACHE_NAME = "contextbench_verified.parquet"
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024


class ContextBenchError(RuntimeError):
    pass


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ssl_context():
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def fetch_urllib(tmp):
    with urllib.request.urlopen(DOWNLOAD_URL, timeout=120, context=ssl_context()) as resp, open(tmp, "wb") as out:
        total = 0
        for chunk in iter(lambda: resp.read(1 << 20), b""):
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise ContextBenchError("download exceeded size limit")
            out.write(chunk)


def fetch_curl(tmp):
    curl = shutil.which("curl")
    if not curl:
        raise ContextBenchError("curl not available")
    proc = subprocess.run([curl, "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "600",
                           "--max-filesize", str(MAX_DOWNLOAD_BYTES), "-o", str(tmp), DOWNLOAD_URL],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise ContextBenchError(f"curl exited {proc.returncode}: {proc.stderr.strip()[-300:]}")


def download(dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    errors = []
    for fetch in (fetch_urllib, fetch_curl):
        try:
            fetch(tmp)
            break
        except (OSError, ContextBenchError) as exc:
            tmp.unlink(missing_ok=True)
            errors.append(f"{fetch.__name__}: {exc}")
    else:
        raise ContextBenchError(
            f"could not download ContextBench from {DOWNLOAD_URL} ({'; '.join(errors)}); pass --contextbench PATH")
    actual = sha256_of(tmp)
    if actual != PARQUET_SHA256:
        tmp.unlink(missing_ok=True)
        raise ContextBenchError(f"downloaded parquet sha256 {actual} != pinned {PARQUET_SHA256}")
    os.replace(tmp, dest)
    return dest


def resolve_parquet(cache_dir, explicit=None, allow_download=True):
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise ContextBenchError(f"--contextbench file not found: {path}")
        return path
    cached = Path(cache_dir) / "contextbench" / CACHE_NAME
    if cached.is_file():
        return cached
    if not allow_download:
        raise ContextBenchError("ContextBench parquet not cached; pass --contextbench PATH")
    return download(cached)


def read_rows(path, columns, ids=None):
    try:
        import pyarrow.parquet as pq
        rows = pq.read_table(str(path), columns=list(columns)).to_pylist()
    except ImportError:
        import pandas as pd
        rows = pd.read_parquet(str(path), columns=list(columns)).to_dict("records")
    if ids is None:
        return rows
    wanted = set(ids)
    return [r for r in rows if r["instance_id"] in wanted]


def load_questions(path, manifest_cases):
    by_id = {c["id"]: c for c in manifest_cases}
    rows = read_rows(path, ("instance_id", "base_commit", "problem_statement"), by_id)
    questions = {}
    mismatched = []
    for r in rows:
        case = by_id[r["instance_id"]]
        if r["base_commit"] != case["sha"]:
            mismatched.append(r["instance_id"])
            continue
        text = r["problem_statement"]
        if isinstance(text, str) and text.strip():
            questions[r["instance_id"]] = text
    if mismatched:
        raise ContextBenchError(f"base_commit differs from manifest for: {', '.join(sorted(mismatched))}")
    missing = sorted(set(by_id) - set(questions))
    if missing:
        raise ContextBenchError(f"no question text in ContextBench for: {', '.join(missing)}")
    return questions
