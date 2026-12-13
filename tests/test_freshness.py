from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import types
from unittest.mock import MagicMock, patch

import pytest

from graphnav import doctor, multirepo
from graphnav.config import MonoConfig
from graphnav.multirepo import (
    REBUILD_PENDING_NAME,
    ServiceInfo,
    graph_is_stale,
    maybe_auto_rebuild,
    run_extract,
    run_watch,
    write_graph_meta,
)
from tests.conftest import make_mock_proc, write_graph

DEEP_DIRS = ("a", "b", "c", "d", "e", "f")
HAS_GIT = shutil.which("git") is not None


def _git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@example.com", "-c", "user.name=t",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


def _populate(root):
    deep = root.joinpath(*DEEP_DIRS)
    deep.mkdir(parents=True)
    (deep / "deep.py").write_text("def deep():\n    return 1\n")
    (root / "app.py").write_text("def main():\n    return 2\n")
    (root / "util.py").write_text("def helper():\n    return 3\n")


def _build_graph(root):
    write_graph(root / "graphify-out" / "graph.json", [], [])
    write_graph_meta(str(root))


@pytest.fixture
def git_repo(tmp_path):
    if not HAS_GIT:
        pytest.skip("git not installed")
    _populate(tmp_path)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "init")
    _build_graph(tmp_path)
    return tmp_path


@pytest.fixture
def plain_repo(tmp_path):
    _populate(tmp_path)
    _build_graph(tmp_path)
    return tmp_path


class TestRunExtractKeepsGraph:
    def _svc(self, tmp_path):
        graph_path = tmp_path / "graphify-out" / "graph.json"
        graph_path.parent.mkdir(parents=True)
        graph_path.write_text('{"nodes": [1, 2, 3]}')
        return ServiceInfo("svc", str(tmp_path), str(graph_path)), graph_path

    @pytest.mark.parametrize("version", [None, (0, 8, 34), (0, 9, 129)])
    def test_graph_never_removed_and_force_passed(self, tmp_path, monkeypatch, version):
        svc, graph_path = self._svc(tmp_path)
        monkeypatch.setattr(multirepo, "_graphify_version", lambda path, env: version)
        seen = {}

        def fake_popen(cmd, **kwargs):
            seen["exists_at_spawn"] = graph_path.exists()
            seen["cmd"] = cmd
            return make_mock_proc(0)

        with patch("graphnav.multirepo.subprocess.Popen", side_effect=fake_popen):
            assert run_extract(svc, "/graphify", "claude", env={}) == 0
        assert seen["exists_at_spawn"] is True
        assert graph_path.exists()
        assert seen["cmd"][:3] == ["/graphify", "update", str(tmp_path)]
        assert "--force" in seen["cmd"]

    def test_old_graphify_falls_back_to_fresh_build(self, tmp_path, monkeypatch, capsys):
        svc, graph_path = self._svc(tmp_path)
        monkeypatch.setattr(multirepo, "_graphify_version", lambda path, env: (0, 8, 31))
        with patch("graphnav.multirepo.subprocess.Popen", return_value=make_mock_proc(0)) as popen:
            run_extract(svc, "/graphify", "claude", env={})
        assert not graph_path.exists()
        assert "--force" in popen.call_args[0][0]
        assert "graphifyy>=0.8.34" in capsys.readouterr().err

    def test_version_parsing(self, monkeypatch):
        monkeypatch.setattr(
            multirepo.subprocess, "run",
            lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout="graphify 0.9.129\n", stderr=""),
        )
        assert multirepo._graphify_version("/graphify", {}) == (0, 9, 129)

    def test_version_unknown_on_error(self, monkeypatch):
        def boom(*a, **k):
            raise FileNotFoundError("nope")

        monkeypatch.setattr(multirepo.subprocess, "run", boom)
        assert multirepo._graphify_version("/graphify", {}) is None


def _bundled_graphify():
    path = os.path.join(os.path.dirname(sys.executable), "graphify")
    if not (os.path.isfile(path) and os.access(path, os.X_OK)):
        return None
    version = multirepo._graphify_version(path, dict(os.environ))
    if version is None or version < multirepo.GRAPHIFY_FORCE_REFRESH_MIN:
        return None
    return path


class TestForceRefreshIntegration:
    def test_deletion_refreshes_without_removing_graph(self, tmp_path):
        graphify = _bundled_graphify()
        if graphify is None:
            pytest.skip("no graphify >= 0.8.34 next to the interpreter")
        (tmp_path / "pyproject.toml").write_text('[project]\nname="x"\nversion="0"\n')
        (tmp_path / "m.py").write_text(
            "def a():\n    return 1\ndef b():\n    return a()\ndef c():\n    return b()\n"
        )
        graph_path = tmp_path / "graphify-out" / "graph.json"
        svc = ServiceInfo("x", str(tmp_path), str(graph_path))
        assert run_extract(svc, graphify, "claude", env={}) == 0
        before = {n.get("label") for n in json.loads(graph_path.read_text())["nodes"]}
        assert "c()" in before

        (tmp_path / "m.py").write_text("def a():\n    return 1\n")
        real_remove = os.remove
        removed = []

        def tracking_remove(path, *a, **k):
            removed.append(str(path))
            return real_remove(path, *a, **k)

        with patch("graphnav.multirepo.os.remove", side_effect=tracking_remove):
            assert run_extract(svc, graphify, "claude", env={}) == 0
        assert str(graph_path) not in removed
        after = {n.get("label") for n in json.loads(graph_path.read_text())["nodes"]}
        assert "c()" not in after
        assert "b()" not in after
        assert "a()" in after

    def test_graph_json_present_and_parseable_throughout_real_rebuild(self, tmp_path):
        import threading

        graphify = _bundled_graphify()
        if graphify is None:
            pytest.skip("no graphify >= 0.8.34 next to the interpreter")
        (tmp_path / "pyproject.toml").write_text('[project]\nname="x"\nversion="0"\n')
        for i in range(30):
            (tmp_path / f"mod{i}.py").write_text(
                "".join(f"def fn_{i}_{j}():\n    return {j}\n" for j in range(20))
            )
        graph_path = tmp_path / "graphify-out" / "graph.json"
        svc = ServiceInfo("x", str(tmp_path), str(graph_path))
        assert run_extract(svc, graphify, "claude", env={}) == 0

        (tmp_path / "mod0.py").write_text("def only_one():\n    return 1\n")
        stop = threading.Event()
        samples = {"total": 0, "missing": 0, "unparseable": 0}

        def poll():
            while not stop.is_set():
                samples["total"] += 1
                try:
                    with open(graph_path, encoding="utf-8") as f:
                        json.load(f)
                except FileNotFoundError:
                    samples["missing"] += 1
                except ValueError:
                    samples["unparseable"] += 1
                time.sleep(0.001)

        thread = threading.Thread(target=poll)
        thread.start()
        try:
            assert run_extract(svc, graphify, "claude", env={}) == 0
        finally:
            stop.set()
            thread.join()
        assert samples["total"] > 5
        assert samples["missing"] == 0
        labels = {n.get("label") for n in json.loads(graph_path.read_text())["nodes"]}
        assert "only_one()" in labels
        assert "fn_0_3()" not in labels



class TestGitStaleness:
    def test_fresh_after_build(self, git_repo):
        assert graph_is_stale(str(git_repo)) is False

    def test_meta_records_git_fingerprint(self, git_repo):
        meta = json.loads((git_repo / "graphify-out" / ".graphnav-meta.json").read_text())
        assert meta["tree_fingerprint"].startswith("git:")
        assert meta["git_sha"]
        assert meta["built_at"]

    def test_edit_at_depth_six_is_stale(self, git_repo):
        deep = git_repo.joinpath(*DEEP_DIRS, "deep.py")
        deep.write_text("def deep():\n    return 100\n")
        assert graph_is_stale(str(git_repo)) is True

    def test_rename_preserving_mtime_is_stale(self, git_repo):
        src = git_repo / "util.py"
        old = time.time() - 10_000
        os.utime(src, (old, old))
        _git(git_repo, "add", "-A")
        _git(git_repo, "commit", "-qm", "age")
        _build_graph(git_repo)
        assert graph_is_stale(str(git_repo)) is False
        os.rename(src, git_repo / "helpers.py")
        assert os.stat(git_repo / "helpers.py").st_mtime == pytest.approx(old, abs=1)
        assert graph_is_stale(str(git_repo)) is True

    def test_deleted_file_is_stale(self, git_repo):
        os.remove(git_repo / "util.py")
        assert graph_is_stale(str(git_repo)) is True

    def test_new_untracked_file_is_stale(self, git_repo):
        (git_repo / "brand_new.py").write_text("def fresh():\n    pass\n")
        assert graph_is_stale(str(git_repo)) is True

    def test_staged_edit_is_stale(self, git_repo):
        (git_repo / "app.py").write_text("def main():\n    return 999\n")
        _git(git_repo, "add", "app.py")
        assert graph_is_stale(str(git_repo)) is True

    def test_new_commit_with_clean_tree_is_stale(self, git_repo):
        (git_repo / "app.py").write_text("def main():\n    return 5\n")
        _git(git_repo, "commit", "-qam", "change")
        assert graph_is_stale(str(git_repo)) is True

    def test_non_source_and_skipped_dirs_ignored(self, git_repo):
        (git_repo / "README.md").write_text("docs\n")
        (git_repo / "node_modules").mkdir()
        (git_repo / "node_modules" / "lib.js").write_text("x = 1\n")
        (git_repo / "graphify-out" / "extra.py").write_text("x = 1\n")
        assert graph_is_stale(str(git_repo)) is False

    def test_edit_after_rebuild_meta_then_fresh(self, git_repo):
        (git_repo / "app.py").write_text("def main():\n    return 7\n")
        assert graph_is_stale(str(git_repo)) is True
        _build_graph(git_repo)
        assert graph_is_stale(str(git_repo)) is False

    def test_subdirectory_root(self, git_repo):
        sub = git_repo / "a"
        _build_graph(sub)
        assert graph_is_stale(str(sub)) is False
        (git_repo / "app.py").write_text("def main():\n    return 8\n")
        assert graph_is_stale(str(sub)) is False
        sub.joinpath(*DEEP_DIRS[1:], "deep.py").write_text("def deep():\n    return 9\n")
        assert graph_is_stale(str(sub)) is True

    def test_git_failure_with_graph_is_not_stale(self, git_repo, monkeypatch):
        (git_repo / "brand_new.py").write_text("x = 1\n")

        def timeout(*a, **k):
            raise subprocess.TimeoutExpired(a[0] if a else "git", 5)

        monkeypatch.setattr(multirepo.subprocess, "run", timeout)
        assert graph_is_stale(str(git_repo)) is False

    def test_git_failure_without_graph_is_stale(self, git_repo, monkeypatch):
        os.remove(git_repo / "graphify-out" / "graph.json")

        def timeout(*a, **k):
            raise subprocess.TimeoutExpired("git", 5)

        monkeypatch.setattr(multirepo.subprocess, "run", timeout)
        assert graph_is_stale(str(git_repo)) is True

    def test_single_git_subprocess_per_check(self, git_repo, monkeypatch):
        real_run = subprocess.run
        calls = []

        def counting(*a, **k):
            calls.append(a[0])
            return real_run(*a, **k)

        monkeypatch.setattr(multirepo.subprocess, "run", counting)
        graph_is_stale(str(git_repo))
        assert len(calls) == 1


class TestNonGitStaleness:
    def test_fresh_after_build(self, plain_repo):
        assert graph_is_stale(str(plain_repo)) is False
        meta = json.loads((plain_repo / "graphify-out" / ".graphnav-meta.json").read_text())
        assert meta["tree_fingerprint"].startswith("fs:")

    def test_edit_at_depth_six_is_stale(self, plain_repo):
        plain_repo.joinpath(*DEEP_DIRS, "deep.py").write_text("def deep():\n    return 12345\n")
        assert graph_is_stale(str(plain_repo)) is True

    def test_rename_preserving_mtime_is_stale(self, plain_repo):
        os.rename(plain_repo / "util.py", plain_repo / "helpers.py")
        assert graph_is_stale(str(plain_repo)) is True

    def test_deleted_file_is_stale(self, plain_repo):
        os.remove(plain_repo / "util.py")
        assert graph_is_stale(str(plain_repo)) is True

    def test_skipped_dirs_ignored(self, plain_repo):
        (plain_repo / "node_modules").mkdir()
        (plain_repo / "node_modules" / "lib.js").write_text("x = 1\n")
        (plain_repo / ".hidden").mkdir()
        (plain_repo / ".hidden" / "h.py").write_text("x = 1\n")
        assert graph_is_stale(str(plain_repo)) is False

    def test_no_fingerprint_falls_back_to_uncapped_mtime(self, tmp_path):
        _populate(tmp_path)
        write_graph(tmp_path / "graphify-out" / "graph.json", [], [])
        graph = tmp_path / "graphify-out" / "graph.json"
        old = time.time() - 1000
        for path in (tmp_path / "app.py", tmp_path / "util.py", tmp_path.joinpath(*DEEP_DIRS, "deep.py")):
            os.utime(path, (old, old))
        assert graph_is_stale(str(tmp_path)) is False
        os.utime(graph, (old - 100, old - 100))
        os.utime(tmp_path / "app.py", (old - 200, old - 200))
        os.utime(tmp_path / "util.py", (old - 200, old - 200))
        assert graph_is_stale(str(tmp_path)) is True


@pytest.fixture
def allow_auto(monkeypatch):
    monkeypatch.delenv("GRAPHNAV_NO_AUTO_REBUILD", raising=False)


@pytest.fixture
def fake_popen(monkeypatch):
    proc = MagicMock()
    proc.pid = 99999999
    popen = MagicMock(return_value=proc)
    monkeypatch.setattr(multirepo.subprocess, "Popen", popen)
    return popen


class TestRebuildPending:
    def _stale_repo(self, tmp_path):
        (tmp_path / "app.py").write_text("def main():\n    pass\n")
        write_graph(tmp_path / "graphify-out" / "graph.json", [], [])
        graph = tmp_path / "graphify-out" / "graph.json"
        os.utime(graph, (time.time() - 100, time.time() - 100))
        return tmp_path

    def test_cooldown_spawns_delayed_rebuild_and_clears_pending(self, tmp_path, allow_auto, fake_popen):
        root = self._stale_repo(tmp_path)
        (root / "graphify-out" / REBUILD_PENDING_NAME).write_text("x")
        (root / "graphify-out" / ".graphnav-rebuild.pid").write_text("999999999")
        assert maybe_auto_rebuild(str(root)) is True
        fake_popen.assert_called_once()
        assert "--delay" in fake_popen.call_args[0][0]
        assert not (root / "graphify-out" / REBUILD_PENDING_NAME).exists()

    def test_pending_written_while_rebuild_running(self, tmp_path, allow_auto, fake_popen):
        root = self._stale_repo(tmp_path)
        (root / "graphify-out" / ".graphnav-rebuild.pid").write_text(str(os.getpid()))
        assert maybe_auto_rebuild(str(root)) is False
        assert (root / "graphify-out" / REBUILD_PENDING_NAME).exists()

    def test_no_pending_when_fresh(self, tmp_path, allow_auto, fake_popen):
        root = self._stale_repo(tmp_path)
        graph = root / "graphify-out" / "graph.json"
        os.utime(graph, None)
        os.utime(root / "app.py", (time.time() - 500, time.time() - 500))
        (root / "graphify-out" / ".graphnav-rebuild.pid").write_text("999999999")
        assert maybe_auto_rebuild(str(root)) is False
        assert not (root / "graphify-out" / REBUILD_PENDING_NAME).exists()

    def test_spawn_uses_auto_flag_and_clears_pending(self, tmp_path, allow_auto, fake_popen):
        root = self._stale_repo(tmp_path)
        (root / "graphify-out" / REBUILD_PENDING_NAME).write_text("x")
        assert maybe_auto_rebuild(str(root)) is True
        argv = fake_popen.call_args[0][0]
        assert argv[-2:] == ["--root", str(root)]
        assert "--auto" in argv
        assert not (root / "graphify-out" / REBUILD_PENDING_NAME).exists()


class TestAutoMapCatchUp:
    def _setup(self, tmp_path, monkeypatch, stale):
        (tmp_path / "graphify-out").mkdir()
        calls = []
        monkeypatch.setattr(multirepo, "_run_map_once", lambda *a, **k: calls.append(a) or 0)
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: stale)
        return calls

    def test_pending_and_stale_triggers_one_extra(self, tmp_path, monkeypatch):
        calls = self._setup(tmp_path, monkeypatch, stale=True)
        (tmp_path / "graphify-out" / REBUILD_PENDING_NAME).write_text("x")
        assert multirepo.run_map(str(tmp_path), MonoConfig(), auto=True) == 0
        assert len(calls) == 2
        assert not (tmp_path / "graphify-out" / REBUILD_PENDING_NAME).exists()

    def test_pending_but_fresh_no_extra(self, tmp_path, monkeypatch):
        calls = self._setup(tmp_path, monkeypatch, stale=False)
        (tmp_path / "graphify-out" / REBUILD_PENDING_NAME).write_text("x")
        multirepo.run_map(str(tmp_path), MonoConfig(), auto=True)
        assert len(calls) == 1
        assert not (tmp_path / "graphify-out" / REBUILD_PENDING_NAME).exists()

    def test_no_pending_no_extra(self, tmp_path, monkeypatch):
        calls = self._setup(tmp_path, monkeypatch, stale=True)
        multirepo.run_map(str(tmp_path), MonoConfig(), auto=True)
        assert len(calls) == 1

    def test_not_auto_ignores_pending(self, tmp_path, monkeypatch):
        calls = self._setup(tmp_path, monkeypatch, stale=True)
        (tmp_path / "graphify-out" / REBUILD_PENDING_NAME).write_text("x")
        multirepo.run_map(str(tmp_path), MonoConfig())
        assert len(calls) == 1
        assert (tmp_path / "graphify-out" / REBUILD_PENDING_NAME).exists()

    def test_at_most_one_extra_even_if_pending_reappears(self, tmp_path, monkeypatch):
        (tmp_path / "graphify-out").mkdir()
        pending = tmp_path / "graphify-out" / REBUILD_PENDING_NAME
        pending.write_text("x")
        calls = []

        def once(*a, **k):
            calls.append(a)
            pending.write_text("again")
            return 0

        monkeypatch.setattr(multirepo, "_run_map_once", once)
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: True)
        multirepo.run_map(str(tmp_path), MonoConfig(), auto=True)
        assert len(calls) == 2

    def test_cli_hidden_auto_flag_reaches_run_map(self, tmp_path, monkeypatch):
        seen = {}

        def fake_run_map(**kwargs):
            seen.update(kwargs)
            return 0

        monkeypatch.setattr(multirepo, "run_map", fake_run_map)
        monkeypatch.setattr(sys, "argv", ["graphnav", "map", "--auto", "--root", str(tmp_path)])
        from graphnav.cli import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert seen["auto"] is True


class TestMapWritesBuildTimeFingerprint:
    def test_fingerprint_taken_before_build(self, tmp_path, monkeypatch):
        (tmp_path / "app.py").write_text("def main():\n    pass\n")
        monkeypatch.setattr("graphnav.multirepo.find_graphify", lambda: "/graphify")

        def fake_build(root, graphify_path, backend, timeout=1200, env=None, semantic=False):
            write_graph(tmp_path / "graphify-out" / "graph.json", [], [])
            (tmp_path / "edited_during_build.py").write_text("x = 1\n")
            return 0

        monkeypatch.setattr(multirepo, "build_overarching_graph", fake_build)
        assert multirepo.run_map(str(tmp_path), MonoConfig()) == 0
        assert graph_is_stale(str(tmp_path)) is True


GRAPHIFY_WATCHDOG_FAIL = (
    "#!/bin/sh\n"
    "echo 'some progress line' >&2\n"
    "echo 'error: watchdog not installed. Run: pip install watchdog' >&2\n"
    "exit 1\n"
)


GRAPHIFY_GENERIC_FAIL = "#!/bin/sh\necho 'error: boom' >&2\nexit 3\n"


def _watch_setup(tmp_path, monkeypatch, script_body, tick, max_ticks=400):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "app.py").write_text("def main():\n    pass\n")
    write_graph(root / "graphify-out" / "graph.json", [], [])
    script = tmp_path / "graphify"
    script.write_text(script_body)
    script.chmod(0o755)
    monkeypatch.setattr("graphnav.multirepo.find_graphify", lambda: str(script))
    monkeypatch.setattr(multirepo, "_refresh", lambda *a, **k: {})
    real_sleep = time.sleep
    clock = [1000.0]
    ticks = [0]

    def fake_sleep(_):
        ticks[0] += 1
        if ticks[0] > max_ticks:
            raise KeyboardInterrupt
        clock[0] += tick
        real_sleep(0.02)

    fake_time = types.SimpleNamespace(
        monotonic=lambda: clock[0],
        sleep=fake_sleep,
        strftime=time.strftime,
        time=time.time,
    )
    monkeypatch.setattr(multirepo, "time", fake_time)
    return root, ticks


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX shell script as fake graphify")
class TestWatchFastFail:
    def test_gives_up_with_watchdog_hint(self, tmp_path, monkeypatch, capsys):
        root, ticks = _watch_setup(tmp_path, monkeypatch, GRAPHIFY_WATCHDOG_FAIL, tick=0.25, max_ticks=800)
        assert run_watch(str(root), MonoConfig(watch_poll_interval=0.001)) == 1
        err = capsys.readouterr().err
        assert "graphify watch exited (exit 1): error: watchdog not installed" in err
        assert err.count("restarting in") >= multirepo.WATCH_FAST_EXIT_LIMIT - 1
        assert "giving up" in err
        assert "pip install 'graphifyy[watch]'" in err
        assert ticks[0] < 800

    def test_generic_failure_points_to_direct_run(self, tmp_path, monkeypatch, capsys):
        root, _ = _watch_setup(tmp_path, monkeypatch, GRAPHIFY_GENERIC_FAIL, tick=0.25, max_ticks=800)
        assert run_watch(str(root), MonoConfig(watch_poll_interval=0.001)) == 1
        err = capsys.readouterr().err
        assert "error: boom" in err
        assert "graphifyy[watch]" not in err
        assert f"graphify watch {root}" in err

    def test_slow_exits_keep_restarting(self, tmp_path, monkeypatch, capsys):
        root, ticks = _watch_setup(tmp_path, monkeypatch, GRAPHIFY_GENERIC_FAIL, tick=30.0, max_ticks=60)
        assert run_watch(str(root), MonoConfig(watch_poll_interval=0.001)) == 0
        err = capsys.readouterr().err
        assert "giving up" not in err
        assert err.count("restarting in") > multirepo.WATCH_FAST_EXIT_LIMIT


class TestDoctorWatchdog:
    def test_missing_watchdog_warns_with_fix(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "watchdog", None)
        result = doctor._check_watchdog()
        assert result.status == "warn"
        assert "pip install 'graphifyy[watch]'" in result.detail

    def test_present_watchdog_ok(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "watchdog", MagicMock())
        result = doctor._check_watchdog()
        assert result.status == "ok"

    def test_run_doctor_lists_watchdog(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setitem(sys.modules, "watchdog", None)
        monkeypatch.setattr(doctor, "find_graphify", lambda: None)
        doctor.run_doctor(str(tmp_path))
        out = capsys.readouterr().out
        assert "[warn] watchdog" in out
        assert "graphifyy[watch]" in out


class TestRebuildNotices:
    def test_cli_find_prints_notice(self, tmp_path, monkeypatch, capsys):
        write_graph(
            tmp_path / "graphify-out" / "graph.json",
            [{"id": "m", "label": "main", "source_file": "app.py",
              "file_type": "code", "source_location": "L1", "community": 0}],
            [],
        )
        monkeypatch.setattr(multirepo, "maybe_auto_rebuild", lambda root, enabled=True: True)
        monkeypatch.setattr(sys, "argv", ["graphnav", "find", "main", "--root", str(tmp_path)])
        from graphnav.cli import main
        with pytest.raises(SystemExit):
            main()
        err = capsys.readouterr().err
        assert err.count("rebuilding in the background") == 1
        assert "results below may be stale" in err

    def test_cli_find_silent_when_fresh(self, tmp_path, monkeypatch, capsys):
        write_graph(tmp_path / "graphify-out" / "graph.json", [], [])
        monkeypatch.setattr(multirepo, "maybe_auto_rebuild", lambda root, enabled=True: False)
        monkeypatch.setattr(sys, "argv", ["graphnav", "find", "main", "--root", str(tmp_path)])
        from graphnav.cli import main
        with pytest.raises(SystemExit):
            main()
        assert "rebuilding in the background" not in capsys.readouterr().err

    @pytest.mark.parametrize("method", ["graph_find", "graph_neighbors", "impact"])
    def test_mcp_tools_prepend_note(self, tmp_path, monkeypatch, method):
        from graphnav import mcp_server

        monkeypatch.setattr(mcp_server, "maybe_auto_rebuild", lambda root, enabled=True: True)
        tools = mcp_server.GraphTools(str(tmp_path))
        text = getattr(tools, method)("main")
        first, _, rest = text.partition("\n")
        assert "rebuilding in the background" in first
        assert rest == mcp_server._NO_GRAPH

    @pytest.mark.parametrize("method", ["graph_find", "graph_neighbors", "impact"])
    def test_mcp_tools_no_note_when_fresh(self, tmp_path, monkeypatch, method):
        from graphnav import mcp_server

        monkeypatch.setattr(mcp_server, "maybe_auto_rebuild", lambda root, enabled=True: False)
        tools = mcp_server.GraphTools(str(tmp_path))
        assert getattr(tools, method)("main") == mcp_server._NO_GRAPH
