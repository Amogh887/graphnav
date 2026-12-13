from __future__ import annotations

import math
import os
import sys
import time as real_time
import types
from unittest.mock import MagicMock

import pytest

from graphnav import multirepo
from graphnav.config import MonoConfig
from graphnav.graph_query import GraphIndex, TokenCounts, _read_body_identifiers, _tokenize
from graphnav.multirepo import (
    AUTO_REBUILD_COOLDOWN,
    _has_source_files,
    maybe_auto_rebuild,
    run_map,
)
from tests.conftest import write_graph

PID_NAME = ".graphnav-rebuild.pid"
DEAD_PID = "999999999"


class TestHasSourceFilesDepth:
    def test_depth_six_only_source_is_detected_by_default(self, tmp_path):
        deep = tmp_path / "a" / "b" / "c" / "d" / "e" / "f"
        deep.mkdir(parents=True)
        (deep / "main.py").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path)) is True

    def test_explicit_max_depth_is_still_respected(self, tmp_path):
        deep = tmp_path / "a" / "b" / "c" / "d" / "e" / "f"
        deep.mkdir(parents=True)
        (deep / "main.py").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path), max_depth=4) is False
        assert _has_source_files(str(tmp_path), max_depth=6) is True

    def test_explicit_max_depth_zero_only_checks_top_level(self, tmp_path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "main.py").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path), max_depth=0) is False
        (tmp_path / "top.py").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path), max_depth=0) is True

    def test_skip_dirs_still_skipped_when_deep(self, tmp_path):
        deep = tmp_path / "a" / "b" / "node_modules" / "pkg"
        deep.mkdir(parents=True)
        (deep / "index.js").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path)) is False

    def test_hidden_dirs_still_skipped(self, tmp_path):
        hidden = tmp_path / "a" / ".hidden" / "b"
        hidden.mkdir(parents=True)
        (hidden / "main.py").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path)) is False

    def test_custom_skip_dirs_still_skipped(self, tmp_path):
        d = tmp_path / "a" / "vendored" / "b" / "c" / "d" / "e"
        d.mkdir(parents=True)
        (d / "main.py").write_text("x = 1\n")
        assert _has_source_files(str(tmp_path), skip_dirs=frozenset({"vendored"})) is False
        assert _has_source_files(str(tmp_path), skip_dirs=frozenset()) is True

    def test_no_source_anywhere_returns_false(self, tmp_path):
        (tmp_path / "a" / "b").mkdir(parents=True)
        (tmp_path / "a" / "b" / "notes.txt").write_text("hi")
        assert _has_source_files(str(tmp_path)) is False

    def test_map_dry_run_succeeds_on_depth_six_only_repo(self, tmp_path, monkeypatch, capsys):
        deep = tmp_path / "a" / "b" / "c" / "d" / "e" / "f"
        deep.mkdir(parents=True)
        (deep / "main.py").write_text("x = 1\n")
        monkeypatch.setattr("graphnav.multirepo.find_graphify", lambda: "/graphify")
        rc = run_map(str(tmp_path), MonoConfig(), dry_run=True)
        captured = capsys.readouterr()
        assert rc == 0
        assert "[dry-run]" in captured.out
        assert "No source code found" not in captured.err

    def test_cli_map_dry_run_succeeds_on_depth_six_only_repo(self, tmp_path, monkeypatch, capsys):
        deep = tmp_path / "a" / "b" / "c" / "d" / "e" / "f"
        deep.mkdir(parents=True)
        (deep / "main.py").write_text("x = 1\n")
        monkeypatch.setattr(sys, "argv", ["codex-graph", "map", "--root", str(tmp_path), "--dry-run"])
        monkeypatch.setattr("graphnav.multirepo.find_graphify", lambda: "/graphify")
        from graphnav.cli import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert "[dry-run]" in capsys.readouterr().out


def _reference_docs(nodes, repo_root=None):
    weights = {"rationale": 3, "document": 2, "concept": 2, "code": 1}
    docs = {}
    for n in nodes:
        sf = n.get("source_file", "")
        if not sf:
            continue
        label = n.get("norm_label") or n.get("label") or ""
        docs.setdefault(sf, []).extend(_tokenize(label) * weights.get(n.get("file_type", "code"), 1))
    for sf in list(docs):
        stem = os.path.splitext(sf)[0]
        docs[sf].extend(_tokenize(os.path.basename(stem)) * 6)
        docs[sf].extend(_tokenize(os.path.dirname(stem)) * 2)
    if repo_root is not None:
        for sf in list(docs):
            docs[sf].extend(_read_body_identifiers(repo_root, sf))
    return docs


def _reference_scores(docs, query, k1, b):
    n_docs = len(docs)
    avgdl = sum(len(d) for d in docs.values()) / max(n_docs, 1)
    df = {}
    for d in docs.values():
        for t in set(d):
            df[t] = df.get(t, 0) + 1
    scores = {}
    for sf, d in docs.items():
        score = 0.0
        for t in _tokenize(query):
            if not df.get(t):
                continue
            idf = math.log((n_docs - df[t] + 0.5) / (df[t] + 0.5) + 1)
            tf = d.count(t)
            score += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * len(d) / avgdl))
        scores[sf] = score
    return scores


def _node(i, label, sf, file_type="code"):
    return {"id": f"n{i}", "label": label, "source_file": sf, "file_type": file_type, "community": i % 2}


SYNTHETIC_NODES = [
    _node(0, "parse config", "src/config.py"),
    _node(1, "parse config", "src/settings.py"),
    _node(2, "load config", "src/loader.py"),
    _node(3, "render page", "web/render.py"),
    _node(4, "render page", "web/view.py"),
    _node(5, "config design rationale", "docs/design.md", "rationale"),
    _node(6, "config guide", "docs/guide.md", "document"),
    _node(7, "config concept", "docs/concept.md", "concept"),
    _node(8, "unrelated thing", "misc/other.py"),
    _node(9, "parse config extra", "src/config.py"),
]

QUERIES = ["parse config", "render page", "config", "load", "nonexistent", "parse render config design"]


def _make_index(nodes, repo_root=None, index_bodies=True):
    return GraphIndex("", [], graph={"nodes": nodes, "links": []}, repo_root=repo_root, index_bodies=index_bodies)


class TestBm25Equivalence:
    @pytest.mark.parametrize("query", QUERIES)
    @pytest.mark.parametrize("k1,b", [(1.5, 0.75), (1.2, 0.5), (2.0, 0.0), (0.9, 1.0)])
    def test_scores_match_reference_without_bodies(self, query, k1, b):
        idx = _make_index(SYNTHETIC_NODES)
        ref = _reference_scores(_reference_docs(SYNTHETIC_NODES), query, k1, b)
        qtoks = _tokenize(query)
        for sf, expected in ref.items():
            assert idx._bm25(qtoks, sf, k1, b) == pytest.approx(expected, rel=1e-12, abs=1e-12)

    @pytest.mark.parametrize("query", ["parse config", "helper widget", "render", "gadget"])
    def test_scores_match_reference_with_bodies(self, tmp_path, query):
        for sf, body in {
            "src/config.py": "def helper_widget():\n    gadget = 1\n",
            "src/settings.py": "def other():\n    gadget = helper_widget\n",
            "src/loader.py": "x = 1\n",
            "web/render.py": "render render render helper\n",
            "web/view.py": "",
        }.items():
            path = tmp_path / sf
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        nodes = [n for n in SYNTHETIC_NODES if n["source_file"].endswith(".py")]
        idx = _make_index(nodes, repo_root=str(tmp_path))
        ref = _reference_scores(_reference_docs(nodes, str(tmp_path)), query, 1.5, 0.75)
        for sf, expected in ref.items():
            assert idx._bm25(_tokenize(query), sf, 1.5, 0.75) == pytest.approx(expected, rel=1e-12, abs=1e-12)

    @pytest.mark.parametrize("query", QUERIES)
    def test_rank_order_matches_reference_including_ties(self, query):
        idx = _make_index(SYNTHETIC_NODES)
        ref = _reference_scores(_reference_docs(SYNTHETIC_NODES), query, 1.5, 0.75)
        expected = [sf for sf, sc in sorted(ref.items(), key=lambda x: -x[1]) if sc > 0]
        ranked = idx.rank(query, top_k=50, community_boost_weight=0.0, bm25_k1=1.5, bm25_b=0.75,
                          keep_ratio=0.0, edge_boost_weight=0.0)
        assert [r.source_file for r in ranked] == expected

    def test_tied_files_keep_insertion_order(self):
        nodes = [_node(0, "alpha beta", "x/one.py"), _node(1, "alpha beta", "y/one.py"),
                 _node(2, "alpha beta", "z/one.py")]
        ranked = _make_index(nodes).rank("alpha beta", top_k=10, community_boost_weight=0.0,
                                         bm25_k1=1.5, bm25_b=0.75, keep_ratio=0.0, edge_boost_weight=0.0)
        assert [r.source_file for r in ranked] == ["x/one.py", "y/one.py", "z/one.py"]

    def test_repeated_queries_are_stable_with_idf_cache(self):
        idx = _make_index(SYNTHETIC_NODES)
        qtoks = _tokenize("parse config")
        first = [idx._bm25(qtoks, sf, 1.5, 0.75) for sf in idx.file_tokens]
        second = [idx._bm25(qtoks, sf, 1.5, 0.75) for sf in idx.file_tokens]
        assert first == second

    def test_bm25_unknown_file_scores_zero(self):
        idx = _make_index(SYNTHETIC_NODES)
        assert idx._bm25(_tokenize("config"), "missing/file.py", 1.5, 0.75) == 0.0

    def test_unknown_file_lookup_does_not_add_file(self):
        idx = _make_index(SYNTHETIC_NODES)
        before = set(idx.file_tokens)
        idx._bm25(_tokenize("config"), "missing/file.py", 1.5, 0.75)
        assert set(idx.file_tokens) == before

    def test_doc_lengths_match_reference_token_totals(self):
        idx = _make_index(SYNTHETIC_NODES)
        docs = _reference_docs(SYNTHETIC_NODES)
        assert {sf: len(d) for sf, d in docs.items()} == idx._doc_len

    def test_empty_graph_ranks_nothing(self):
        idx = _make_index([])
        assert idx.rank("anything", top_k=5, community_boost_weight=0.0, bm25_k1=1.5, bm25_b=0.75) == []


class TestFileTokensCompatibility:
    def test_file_tokens_values_are_token_counts(self):
        idx = _make_index(SYNTHETIC_NODES)
        assert all(isinstance(v, TokenCounts) for v in idx.file_tokens.values())

    def test_membership_works(self):
        idx = _make_index(SYNTHETIC_NODES)
        assert "config" in idx.file_tokens["src/config.py"]
        assert "zzzz" not in idx.file_tokens["src/config.py"]

    def test_count_returns_weighted_occurrences(self):
        nodes = [_node(0, "tok", "a.py"), _node(1, "tok", "a.py", "rationale")]
        idx = _make_index(nodes)
        assert idx.file_tokens["a.py"].count("tok") == 4

    def test_count_of_absent_token_is_zero_and_does_not_insert(self):
        idx = _make_index(SYNTHETIC_NODES)
        counts = idx.file_tokens["src/config.py"]
        assert counts.count("absent") == 0
        assert "absent" not in counts

    def test_count_matches_list_semantics_for_base_name_weight(self):
        idx = _make_index([_node(0, "other", "pkg/widget.py")])
        assert idx.file_tokens["pkg/widget.py"].count("widget") == 6
        assert idx.file_tokens["pkg/widget.py"].count("pkg") == 2

    def test_body_tokens_counted_once_per_occurrence(self, tmp_path):
        (tmp_path / "a.py").write_text("zebra zebra zebra\n")
        idx = _make_index([_node(0, "label", "a.py")], repo_root=str(tmp_path))
        assert idx.file_tokens["a.py"].count("zebra") == 3


def _stale_repo(tmp_path):
    (tmp_path / "app.py").write_text("def main():\n    pass\n")
    write_graph(tmp_path / "graphify-out" / "graph.json", [], [])
    old = real_time.time() - 100
    os.utime(tmp_path / "graphify-out" / "graph.json", (old, old))
    return tmp_path


@pytest.fixture
def allow_auto(monkeypatch):
    monkeypatch.delenv("GRAPHNAV_NO_AUTO_REBUILD", raising=False)


@pytest.fixture
def fake_popen(monkeypatch):
    proc = MagicMock()
    proc.pid = 4242424
    popen = MagicMock(return_value=proc)
    monkeypatch.setattr(multirepo.subprocess, "Popen", popen)
    monkeypatch.setattr(multirepo, "_git_sha", lambda root: None)
    monkeypatch.setattr("graphnav.graph_cache._git_recency", lambda root: {})
    return popen


class TestCooldownSpawn:
    def test_dead_pid_in_cooldown_spawns_with_delay_and_root_last(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        (root / "graphify-out" / PID_NAME).write_text(DEAD_PID)
        assert maybe_auto_rebuild(str(root)) is True
        argv = fake_popen.call_args[0][0]
        assert argv[argv.index("map") + 1] == "--auto"
        assert "--delay" in argv
        assert argv[-2:] == ["--root", str(root)]

    def test_delay_value_reflects_remaining_cooldown(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        pid_file = root / "graphify-out" / PID_NAME
        pid_file.write_text(DEAD_PID)
        age = real_time.time() - 45
        os.utime(pid_file, (age, age))
        maybe_auto_rebuild(str(root))
        argv = fake_popen.call_args[0][0]
        delay = float(argv[argv.index("--delay") + 1])
        assert 10.0 <= delay <= 15.5

    def test_delay_never_exceeds_cooldown_for_future_mtime(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        pid_file = root / "graphify-out" / PID_NAME
        pid_file.write_text(DEAD_PID)
        future = real_time.time() + 1000
        os.utime(pid_file, (future, future))
        maybe_auto_rebuild(str(root))
        argv = fake_popen.call_args[0][0]
        assert float(argv[argv.index("--delay") + 1]) <= AUTO_REBUILD_COOLDOWN

    def test_new_pid_written_after_delayed_spawn(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        pid_file = root / "graphify-out" / PID_NAME
        pid_file.write_text(DEAD_PID)
        maybe_auto_rebuild(str(root))
        assert pid_file.read_text().strip() == "4242424"

    def test_pending_cleared_after_delayed_spawn(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        (root / "graphify-out" / PID_NAME).write_text(DEAD_PID)
        (root / "graphify-out" / multirepo.REBUILD_PENDING_NAME).write_text("x")
        maybe_auto_rebuild(str(root))
        assert not (root / "graphify-out" / multirepo.REBUILD_PENDING_NAME).exists()

    def test_live_pid_unchanged_marks_pending_without_spawn(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        (root / "graphify-out" / PID_NAME).write_text(str(os.getpid()))
        assert maybe_auto_rebuild(str(root)) is False
        fake_popen.assert_not_called()
        assert (root / "graphify-out" / multirepo.REBUILD_PENDING_NAME).exists()

    def test_no_pid_file_spawns_without_delay(self, tmp_path, allow_auto, fake_popen):
        root = _stale_repo(tmp_path)
        assert maybe_auto_rebuild(str(root)) is True
        assert "--delay" not in fake_popen.call_args[0][0]

    def test_env_opt_out_unchanged(self, tmp_path, monkeypatch, fake_popen):
        monkeypatch.setenv("GRAPHNAV_NO_AUTO_REBUILD", "1")
        root = _stale_repo(tmp_path)
        assert maybe_auto_rebuild(str(root)) is False
        fake_popen.assert_not_called()

    def test_rebuild_blocked_live_pid_returns_running(self, tmp_path):
        pid_file = tmp_path / PID_NAME
        pid_file.write_text(str(os.getpid()))
        assert multirepo._rebuild_blocked(str(pid_file)) == (True, 0.0)

    def test_rebuild_blocked_missing_file_returns_not_running_no_cooldown(self, tmp_path):
        assert multirepo._rebuild_blocked(str(tmp_path / PID_NAME)) == (False, 0.0)

    def test_rebuild_blocked_dead_pid_old_file_has_no_cooldown(self, tmp_path):
        pid_file = tmp_path / PID_NAME
        pid_file.write_text(DEAD_PID)
        old = real_time.time() - 500
        os.utime(pid_file, (old, old))
        assert multirepo._rebuild_blocked(str(pid_file)) == (False, 0.0)

    def test_rebuild_blocked_garbage_pid_file_is_not_blocked(self, tmp_path):
        pid_file = tmp_path / PID_NAME
        pid_file.write_text("not-a-pid")
        assert multirepo._rebuild_blocked(str(pid_file)) == (False, 0.0)


class _SleepRecorder:
    def __init__(self):
        self.calls = []

    def sleep(self, seconds):
        self.calls.append(seconds)

    def __getattr__(self, name):
        return getattr(real_time, name)


@pytest.fixture
def sleeper(monkeypatch):
    rec = _SleepRecorder()
    monkeypatch.setattr(multirepo, "time", rec)
    return rec


@pytest.fixture
def rebuild_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(multirepo, "_run_map_once", lambda *a, **k: calls.append(a) or 0)
    return calls


class TestRunMapDelay:
    def test_delay_is_slept_then_rebuilds_when_still_stale(self, tmp_path, sleeper, rebuild_calls, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: True)
        assert run_map(str(tmp_path), MonoConfig(), auto=True, delay=12.5) == 0
        assert sleeper.calls == [12.5]
        assert len(rebuild_calls) == 1

    def test_no_rebuild_when_fresh_after_delay(self, tmp_path, sleeper, rebuild_calls, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: False)
        assert run_map(str(tmp_path), MonoConfig(), auto=True, delay=5) == 0
        assert sleeper.calls == [5]
        assert rebuild_calls == []

    def test_pending_cleared_when_exiting_fresh(self, tmp_path, sleeper, rebuild_calls, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: False)
        pending = tmp_path / "graphify-out" / multirepo.REBUILD_PENDING_NAME
        pending.parent.mkdir()
        pending.write_text("x")
        run_map(str(tmp_path), MonoConfig(), auto=True, delay=5)
        assert not pending.exists()

    def test_delay_above_cap_is_clamped(self, tmp_path, sleeper, rebuild_calls, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: True)
        run_map(str(tmp_path), MonoConfig(), delay=10_000)
        assert sleeper.calls == [60.0]

    def test_negative_delay_does_not_sleep(self, tmp_path, sleeper, rebuild_calls):
        run_map(str(tmp_path), MonoConfig(), delay=-30)
        assert sleeper.calls == []
        assert len(rebuild_calls) == 1

    def test_zero_delay_does_not_sleep_or_check_staleness(self, tmp_path, sleeper, rebuild_calls, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: pytest.fail("staleness checked"))
        run_map(str(tmp_path), MonoConfig(), delay=0)
        assert sleeper.calls == []
        assert len(rebuild_calls) == 1

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_delay_is_treated_as_zero(self, tmp_path, sleeper, rebuild_calls, bad):
        assert run_map(str(tmp_path), MonoConfig(), delay=bad) == 0
        assert sleeper.calls == []
        assert len(rebuild_calls) == 1

    def test_dry_run_never_sleeps(self, tmp_path, sleeper, rebuild_calls):
        run_map(str(tmp_path), MonoConfig(), dry_run=True, delay=30)
        assert sleeper.calls == []
        assert len(rebuild_calls) == 1

    def test_rebuild_failure_propagates_after_delay(self, tmp_path, sleeper, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: True)
        monkeypatch.setattr(multirepo, "_run_map_once", lambda *a, **k: 1)
        assert run_map(str(tmp_path), MonoConfig(), auto=True, delay=3) == 1

    def test_pending_after_delayed_rebuild_triggers_follow_up_when_stale(self, tmp_path, sleeper, rebuild_calls, monkeypatch):
        monkeypatch.setattr(multirepo, "graph_is_stale", lambda root: True)
        pending = tmp_path / "graphify-out" / multirepo.REBUILD_PENDING_NAME
        pending.parent.mkdir()
        pending.write_text("x")
        run_map(str(tmp_path), MonoConfig(), auto=True, delay=3)
        assert len(rebuild_calls) == 2


class TestCliDelayFlag:
    def test_delay_hidden_from_map_help(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["codex-graph", "map", "--help"])
        from graphnav.cli import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        out = capsys.readouterr().out
        assert "--delay" not in out
        assert "--dry-run" in out

    def test_delay_flag_is_forwarded_to_run_map(self, tmp_path, monkeypatch):
        seen = {}
        monkeypatch.setattr(multirepo, "run_map", lambda *a, **k: seen.update(k) or 0)
        monkeypatch.setattr(sys, "argv", ["codex-graph", "map", "--root", str(tmp_path), "--auto", "--delay", "7.5"])
        from graphnav.cli import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0
        assert seen["delay"] == 7.5
        assert seen["auto"] is True

    def test_delay_defaults_to_zero(self, tmp_path, monkeypatch):
        seen = {}
        monkeypatch.setattr(multirepo, "run_map", lambda *a, **k: seen.update(k) or 0)
        monkeypatch.setattr(sys, "argv", ["codex-graph", "map", "--root", str(tmp_path)])
        from graphnav.cli import main
        with pytest.raises(SystemExit):
            main()
        assert seen["delay"] == 0.0

    def test_delay_not_accepted_by_watch(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["codex-graph", "watch", "--root", str(tmp_path), "--delay", "1"])
        from graphnav.cli import main
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code != 0
