import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
_SAFE_LABEL = re.compile(r"[^A-Za-z0-9._-]+")


class RefError(RuntimeError):
    pass


@dataclass
class Ref:
    name: str
    sha: str
    path: Path
    label: str
    is_worktree: bool


def git(*args, cwd=REPO_ROOT, check=True, timeout=600):
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise RefError(f"git {' '.join(args)} failed in {cwd}: {proc.stderr.strip()}")
    return proc.stdout.strip()


def safe_label(text):
    return _SAFE_LABEL.sub("_", text).strip("_") or "ref"


def latest_version_tag(repo=REPO_ROOT):
    tags = git("tag", "--list", "v*", "--sort=-v:refname", cwd=repo).splitlines()
    if not tags:
        raise RefError("no v* tags found; pass --baseline REF")
    return tags[0]


def resolve_sha(ref, repo=REPO_ROOT):
    if ref.startswith("-"):
        raise RefError(f"invalid ref {ref!r}")
    return git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", cwd=repo)


def materialise(ref, cache_dir, repo=REPO_ROOT):
    try:
        sha = resolve_sha(ref, repo)
    except RefError as exc:
        raise RefError(f"unknown git ref {ref!r}") from exc
    if not sha:
        raise RefError(f"unknown git ref {ref!r}")
    dest = Path(cache_dir) / "refs" / sha
    if dest.is_dir() and (dest / "graphnav" / "__init__.py").is_file():
        head = git("rev-parse", "HEAD", cwd=dest, check=False)
        if head == sha:
            return Ref(ref, sha, dest, safe_label(ref), False)
    if dest.exists():
        git("worktree", "remove", "--force", str(dest), cwd=repo, check=False)
        if dest.exists():
            shutil.rmtree(dest)
    git("worktree", "prune", cwd=repo, check=False)
    dest.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--detach", "--quiet", str(dest), sha, cwd=repo)
    return Ref(ref, sha, dest, safe_label(ref), False)


def candidate(repo=REPO_ROOT):
    sha = git("rev-parse", "HEAD", cwd=repo)
    dirty = bool(git("status", "--porcelain", "--untracked-files=no", "--", "graphnav", cwd=repo))
    label = f"wt-{sha[:7]}{'-dirty' if dirty else ''}"
    return Ref("working tree", sha, Path(repo), label, True)


def ref_env(ref, extra=None):
    env = dict(os.environ)
    for key in ("PYTHONHOME", "PYTHONSTARTUP", "PYTHONSAFEPATH", "VIRTUAL_ENV"):
        env.pop(key, None)
    env["PYTHONPATH"] = str(ref.path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
    if extra:
        env.update(extra)
    return env


WORKER = Path(__file__).resolve().parent / "worker.py"


class WorkerError(RuntimeError):
    pass


def start_worker(ref, job):
    proc = subprocess.Popen([sys.executable, "-P", str(WORKER)], cwd=str(ref.path), env=ref_env(ref),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return proc, dict(job, ref_dir=str(ref.path))


def finish_worker(proc, job, timeout):
    try:
        out, err = proc.communicate(json.dumps(job), timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise WorkerError(f"worker timed out after {timeout}s")
    if proc.returncode != 0:
        raise WorkerError(f"worker exited {proc.returncode}: {err.strip()[-2000:]}")
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        raise WorkerError(f"worker output unparseable: {out[-500:]!r}") from exc


def run_worker(ref, job, timeout):
    proc, job = start_worker(ref, job)
    return finish_worker(proc, job, timeout)
