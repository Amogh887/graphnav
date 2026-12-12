from __future__ import annotations

import os
from pathlib import Path

import pytest

from graphnav.config import QueryConfig, load_config, load_config_report
from graphnav.graph_cache import clear_memo, load_bundle
from graphnav.graph_query import (
    GraphIndex,
    RankedFile,
    _is_rankable,
    clean_query,
    demote_docs,
    query_files,
)
from tests.conftest import write_graph


def _node(nid, label, source_file, community=0, file_type="code"):
    return {
        "id": nid, "label": label, "source_file": source_file,
        "file_type": file_type, "community": community,
    }


def _index(tmp_path, nodes, links=None, **kwargs):
    graph_path = tmp_path / "graph.json"
    write_graph(graph_path, nodes=nodes, links=links or [])
    return GraphIndex(str(graph_path), [], **kwargs)


def _rank(idx, prompt, top_k=10, keep_ratio=0.0, **kwargs):
    return idx.rank(prompt, top_k, 0.0, 1.5, 0.75, keep_ratio=keep_ratio, **kwargs)


class TestMigrationRule:
    def test_framework_migrations_package_is_rankable(self):
        assert _is_rankable("django/db/migrations/executor.py")
        assert _is_rankable("django/db/migrations/__init__.py")
        assert _is_rankable("django/db/migrations/operations/models.py")

    def test_numbered_app_migration_is_excluded(self):
        assert not _is_rankable("app/migrations/0001_initial.py")
        assert not _is_rankable("app/Migrations/0042_add_field.py")

    def test_non_numbered_file_in_migrations_dir_is_rankable(self):
        assert _is_rankable("app/migrations/helpers.py")

    def test_numbered_non_python_is_not_excluded_by_rule(self):
        assert _is_rankable("db/migrations/0001_init.sql")

    def test_index_excludes_numbered_migration_but_keeps_executor(self, tmp_path):
        idx = _index(tmp_path, [
            _node("a", "executor", "django/db/migrations/executor.py"),
            _node("b", "executor", "app/migrations/0001_initial.py"),
        ])
        assert "django/db/migrations/executor.py" in idx.file_tokens
        assert "app/migrations/0001_initial.py" not in idx.file_tokens


class TestManifests:
    @pytest.mark.parametrize("name", [
        "go.mod", "go.sum", "package.json", "pyproject.toml", "setup.py",
        "setup.cfg", "Cargo.toml", "pom.xml",
    ])
    def test_manifest_is_rankable(self, name):
        assert _is_rankable(name)
        assert _is_rankable(f"services/api/{name}")

    def test_other_json_and_toml_still_not_rankable(self):
        assert not _is_rankable("tsconfig.json")
        assert not _is_rankable("config.toml")
        assert not _is_rankable("data/package.json.bak")

    def test_manifest_is_indexed(self, tmp_path):
        idx = _index(tmp_path, [_node("m", "go.mod", "go.mod", file_type="document")])
        assert "go.mod" in idx.file_tokens


class TestBodyIndexing:
    TOKEN = "zephyrquartzmarker"

    def _repo(self, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        (root / "alpha.py").write_text(f"def f():\n    return {self.TOKEN}()\n")
        (root / "beta.py").write_text("def g():\n    return 1\n")
        nodes = [_node("a", "alpha", "alpha.py"), _node("b", "beta", "beta.py")]
        write_graph(root / "graph.json", nodes=nodes)
        return root, str(root / "graph.json")

    def test_file_findable_by_body_only_identifier(self, tmp_path):
        root, gp = self._repo(tmp_path)
        idx = GraphIndex(gp, [], repo_root=str(root), index_bodies=True)
        ranked = _rank(idx, self.TOKEN)
        assert [r.source_file for r in ranked] == ["alpha.py"]

    def test_not_findable_without_repo_root(self, tmp_path):
        root, gp = self._repo(tmp_path)
        idx = GraphIndex(gp, [])
        assert _rank(idx, self.TOKEN) == []

    def test_index_bodies_false_disables_body_tokens(self, tmp_path):
        root, gp = self._repo(tmp_path)
        idx = GraphIndex(gp, [], repo_root=str(root), index_bodies=False)
        assert _rank(idx, self.TOKEN) == []
        assert self.TOKEN not in idx._df

    def test_missing_file_is_tolerated(self, tmp_path):
        root, gp = self._repo(tmp_path)
        (root / "alpha.py").unlink()
        idx = GraphIndex(gp, [], repo_root=str(root))
        assert "alpha.py" in idx.file_tokens

    def test_only_first_40000_bytes_are_read(self, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        late = "latetokenxyzzy"
        (root / "big.py").write_text("x = 1\n" * 8000 + f"{late} = 2\n")
        assert os.path.getsize(root / "big.py") > 40000
        write_graph(root / "graph.json", nodes=[_node("a", "big", "big.py")])
        idx = GraphIndex(str(root / "graph.json"), [], repo_root=str(root))
        assert late not in idx._df

    def test_binary_garbage_does_not_crash(self, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        (root / "bin.py").write_bytes(b"\xff\xfe\x00\x01validident\xff")
        write_graph(root / "graph.json", nodes=[_node("a", "bin", "bin.py")])
        idx = GraphIndex(str(root / "graph.json"), [], repo_root=str(root))
        assert "validident" in idx._df

    def test_directory_source_file_is_not_read(self, tmp_path):
        root = tmp_path / "repo"
        (root / "pkg.py").mkdir(parents=True)
        write_graph(root / "graph.json", nodes=[_node("a", "pkg", "pkg.py")])
        GraphIndex(str(root / "graph.json"), [], repo_root=str(root))


class TestBodyPathContainment:
    TOKEN = "outsidesecretmarker"

    def _setup(self, tmp_path):
        root = tmp_path / "repo"
        root.mkdir()
        outside = tmp_path / "outside.py"
        outside.write_text(f"{self.TOKEN} = 1\n")
        return root, outside

    def _build(self, root, nodes):
        write_graph(root / "graph.json", nodes=nodes)
        return GraphIndex(str(root / "graph.json"), [], repo_root=str(root), index_bodies=True)

    def test_parent_relative_path_never_read(self, tmp_path):
        root, _ = self._setup(tmp_path)
        idx = self._build(root, [_node("a", "thing", "../outside.py")])
        assert self.TOKEN not in idx._df
        assert _rank(idx, self.TOKEN) == []

    def test_absolute_path_outside_root_never_read(self, tmp_path):
        root, outside = self._setup(tmp_path)
        idx = self._build(root, [_node("a", "thing", str(outside))])
        assert self.TOKEN not in idx._df

    def test_symlink_pointing_outside_never_read(self, tmp_path):
        root, outside = self._setup(tmp_path)
        (root / "link.py").symlink_to(outside)
        idx = self._build(root, [_node("a", "thing", "link.py")])
        assert self.TOKEN not in idx._df

    def test_symlinked_directory_pointing_outside_never_read(self, tmp_path):
        root, outside = self._setup(tmp_path)
        (root / "linkdir").symlink_to(tmp_path, target_is_directory=True)
        idx = self._build(root, [_node("a", "thing", "linkdir/outside.py")])
        assert self.TOKEN not in idx._df

    def test_symlink_inside_root_is_read(self, tmp_path):
        root, _ = self._setup(tmp_path)
        (root / "real.py").write_text("insidesymmarker = 1\n")
        (root / "alias.py").symlink_to(root / "real.py")
        idx = self._build(root, [_node("a", "thing", "alias.py")])
        assert "insidesymmarker" in idx._df


class TestCleanQuery:
    def test_strips_html_comments(self):
        out = clean_query("fix parser <!-- please describe\nyour change --> crash")
        assert "describe" not in out
        assert "fix parser" in out and "crash" in out

    def test_strips_urls(self):
        out = clean_query("see https://example.com/a/b?x=1 for parser bug")
        assert "example" not in out
        assert "parser bug" in out

    def test_strips_long_code_fence(self):
        fence = "```\n" + "traceback_line_noise\n" * 60 + "```"
        out = clean_query(f"crash in loader\n{fence}\nthanks")
        assert "traceback_line_noise" not in out
        assert "crash in loader" in out

    def test_keeps_short_code_fence(self):
        out = clean_query("bug\n```\nvalue = compute_total()\n```\n")
        assert "compute_total" in out

    def test_strips_checklist_and_template_lines(self):
        prompt = (
            "Loader drops records\n"
            "- [ ] I have read the contributing guide\n"
            "- [x] tests added\n"
            "### Steps to reproduce\n"
            "Thanks so much for your PR\n"
            "### Environment\n"
        )
        out = clean_query(prompt)
        assert "Loader drops records" in out
        for dropped in ("contributing", "tests added", "Steps to reproduce", "Thanks so much", "Environment"):
            assert dropped not in out

    @pytest.mark.parametrize("line", [
        "Thanks so much for your pull request",
        "thanks so much for your pull request!",
        "  THANKS SO MUCH FOR YOUR PULL REQUEST to the project",
        "Thanks so much for your PR",
    ])
    def test_strips_thanks_for_pull_request_line(self, line):
        out = clean_query(f"Loader drops records\n{line}\nparser crashes")
        assert "Loader drops records" in out
        assert "parser crashes" in out
        assert "thanks" not in out.lower()

    def test_thanks_line_not_at_line_start_is_kept(self):
        out = clean_query("note: thanks so much for your pull request")
        assert "thanks so much" in out

    def test_keeps_real_content(self):
        text = "Serializer fails when nested field is None in ReportBuilder"
        assert clean_query(text).strip() == text

    def test_idempotent_on_plain_text(self):
        text = "plain query about tokenizer"
        assert clean_query(clean_query(text)) == clean_query(text)

    def test_rank_applies_clean_query_only_when_enabled(self, tmp_path):
        idx = _index(tmp_path, [
            _node("a", "pipeline", "pipeline.py"),
            _node("b", "noisemarker", "noise.py"),
        ])
        prompt = "pipeline <!-- noisemarker -->"
        plain = _rank(idx, prompt)
        cleaned = _rank(idx, prompt, clean_query=True)
        assert {r.source_file for r in plain} == {"pipeline.py", "noise.py"}
        assert [r.source_file for r in cleaned] == ["pipeline.py"]

    def test_all_noise_prompt_returns_empty(self, tmp_path):
        idx = _index(tmp_path, [_node("a", "pipeline", "pipeline.py")])
        assert _rank(idx, "<!-- pipeline -->", clean_query=True) == []


class TestDemoteDocs:
    def test_code_outranks_equal_doc(self, tmp_path):
        idx = _index(tmp_path, [
            _node("d", "widget", "docs/widget.md", file_type="code"),
            _node("c", "widget", "src/widget.py"),
        ])
        base = _rank(idx, "widget")
        assert base[0].score == pytest.approx(base[1].score)
        demoted = _rank(idx, "widget", demote_docs=True)
        assert demoted[0].source_file == "src/widget.py"
        assert demoted[1].source_file == "docs/widget.md"
        assert demoted[1].score == pytest.approx(demoted[0].score * 0.5)

    def test_helper_orders_and_scales(self):
        ranked = [RankedFile("a.md", 10.0), RankedFile("b.py", 6.0), RankedFile("c.txt", 4.0)]
        out = demote_docs(ranked)
        assert [r.source_file for r in out] == ["b.py", "a.md", "c.txt"]
        assert out[1].score == 5.0

    def test_manifests_treated_as_code(self):
        out = demote_docs([RankedFile("README.md", 10.0), RankedFile("go.mod", 8.0)])
        assert out[0].source_file == "go.mod"
        assert out[0].score == 8.0

    def test_keep_ratio_applied_after_demotion(self, tmp_path):
        nodes = [
            _node("d", "widget widget widget", "docs/widget.md"),
            _node("c", "widget", "src/widget.py"),
        ]
        idx = _index(tmp_path, nodes)
        scores = {r.source_file: r.score for r in _rank(idx, "widget")}
        assert scores["docs/widget.md"] > scores["src/widget.py"]
        ratio = (scores["src/widget.py"] / scores["docs/widget.md"] + 1.0) / 2
        before = _rank(idx, "widget", keep_ratio=ratio)
        assert [r.source_file for r in before] == ["docs/widget.md"]
        after = _rank(idx, "widget", keep_ratio=0.9, demote_docs=True)
        assert after[0].source_file == "src/widget.py"
        assert all(r.score >= after[0].score * 0.9 for r in after)
        none_kept = _rank(idx, "widget", keep_ratio=0.99, demote_docs=True)
        assert all(r.score >= none_kept[0].score * 0.99 for r in none_kept)

    def test_top_k_applied_after_demotion(self, tmp_path):
        nodes = [_node(f"d{i}", "widget widget widget", f"docs/w{i}.md") for i in range(3)]
        nodes += [_node("c1", "widget", "src/a.py"), _node("c2", "widget", "src/b.py")]
        idx = _index(tmp_path, nodes)
        top2 = _rank(idx, "widget", top_k=2, demote_docs=True)
        assert len(top2) == 2
        assert all(r.source_file.startswith("src/") for r in top2)

    def test_pool_wider_than_top_k(self, tmp_path):
        nodes = [_node(f"d{i}", "widget widget widget", f"docs/w{i}.md") for i in range(40)]
        nodes.append(_node("c", "widget", "src/code.py"))
        idx = _index(tmp_path, nodes)
        plain = _rank(idx, "widget", top_k=1)
        demoted = _rank(idx, "widget", top_k=1, demote_docs=True)
        assert plain[0].source_file.startswith("docs/")
        assert demoted[0].source_file == "src/code.py"

    def test_disabled_by_default(self, tmp_path):
        idx = _index(tmp_path, [
            _node("d", "widget widget widget", "docs/widget.md"),
            _node("c", "widget", "src/widget.py"),
        ])
        assert _rank(idx, "widget") == _rank(idx, "widget", demote_docs=False)


class TestQueryFilesPassThrough:
    def test_flags_reach_rank(self):
        class Spy:
            def rank(self, *args, **kwargs):
                self.args, self.kwargs = args, kwargs
                return []

        spy = Spy()
        query_files("prompt", spy, 7, clean_query=True, demote_docs=True)
        assert spy.kwargs["clean_query"] is True
        assert spy.kwargs["demote_docs"] is True

    def test_flags_default_false(self):
        class Spy:
            def rank(self, *args, **kwargs):
                self.kwargs = kwargs
                return []

        spy = Spy()
        query_files("prompt", spy, 7)
        assert spy.kwargs["clean_query"] is False
        assert spy.kwargs["demote_docs"] is False

    def test_end_to_end_demote(self, tmp_path):
        idx = _index(tmp_path, [
            _node("d", "widget", "docs/widget.md"),
            _node("c", "widget", "src/widget.py"),
        ])
        ranked = query_files("widget", idx, 5, keep_ratio=0.0, demote_docs=True)
        assert ranked[0].source_file == "src/widget.py"


class TestQueryConfigFlags:
    def test_defaults(self):
        q = QueryConfig()
        assert q.index_file_bodies is True
        assert q.clean_query is True
        assert q.demote_docs is True
        assert q.top_k == 10
        assert q.recency_boost_weight == 0.0

    def test_toml_overrides(self, tmp_path):
        f = tmp_path / "config.toml"
        f.write_text(
            "[query]\nindex_file_bodies = false\nclean_query = false\ndemote_docs = false\n"
        )
        cfg = load_config(str(f))
        assert cfg.query.index_file_bodies is False
        assert cfg.query.clean_query is False
        assert cfg.query.demote_docs is False

    @pytest.mark.parametrize("key,default", [
        ("index_file_bodies", True), ("clean_query", True), ("demote_docs", True),
    ])
    def test_wrong_typed_value_falls_back(self, tmp_path, key, default):
        f = tmp_path / "config.toml"
        f.write_text(f'[query]\n{key} = "yes"\n')
        cfg, _, warnings = load_config_report(str(f))
        assert getattr(cfg.query, key) is default
        assert any(key in w for w in warnings)

    def test_integer_is_not_accepted_as_bool(self, tmp_path):
        f = tmp_path / "config.toml"
        f.write_text("[query]\nclean_query = 1\n")
        cfg, _, warnings = load_config_report(str(f))
        assert cfg.query.clean_query is True
        assert warnings

    def test_new_keys_are_known(self, tmp_path):
        f = tmp_path / "config.toml"
        f.write_text("[query]\nindex_file_bodies = true\nclean_query = false\ndemote_docs = false\n")
        _, _, warnings = load_config_report(str(f))
        assert warnings == []

    def test_relation_weight_override_still_works(self, tmp_path):
        f = tmp_path / "config.toml"
        f.write_text("[query.edge_relation_weights]\ncalls = 0.2\n")
        cfg = load_config(str(f))
        assert cfg.query.edge_relation_weights == {"calls": 0.2}


@pytest.fixture
def clean_memo():
    clear_memo()
    yield
    clear_memo()


class TestLoadBundleBodies:
    TOKEN = "bundlebodymarker"

    def _root(self, tmp_path):
        (tmp_path / "alpha.py").write_text(f"{self.TOKEN} = 1\n")
        write_graph(
            tmp_path / "graphify-out" / "graph.json",
            nodes=[_node("a", "alpha", "alpha.py")],
        )
        return str(tmp_path / "graphify-out" / "graph.json")

    def test_bodies_indexed_by_default(self, tmp_path, clean_memo):
        gp = self._root(tmp_path)
        bundle = load_bundle(gp, repo_root=str(tmp_path))
        assert self.TOKEN in bundle.index._df

    def test_rebuilds_when_index_bodies_changes(self, tmp_path, clean_memo):
        gp = self._root(tmp_path)
        on = load_bundle(gp, repo_root=str(tmp_path), index_bodies=True)
        off = load_bundle(gp, repo_root=str(tmp_path), index_bodies=False)
        again = load_bundle(gp, repo_root=str(tmp_path), index_bodies=True)
        assert on is not off
        assert self.TOKEN not in off.index._df
        assert self.TOKEN in again.index._df

    def test_reuses_bundle_when_unchanged(self, tmp_path, clean_memo):
        gp = self._root(tmp_path)
        a = load_bundle(gp, repo_root=str(tmp_path))
        b = load_bundle(gp, repo_root=str(tmp_path))
        assert a is b

    def test_rebuilds_when_repo_root_changes(self, tmp_path, clean_memo):
        gp = self._root(tmp_path)
        other = tmp_path / "other"
        other.mkdir()
        a = load_bundle(gp, repo_root=str(tmp_path))
        b = load_bundle(gp, repo_root=str(other))
        assert a is not b
        assert self.TOKEN in a.index._df
        assert self.TOKEN not in b.index._df

    def test_default_root_is_parent_of_graphify_out(self, tmp_path, clean_memo):
        gp = self._root(tmp_path)
        bundle = load_bundle(gp)
        assert self.TOKEN in bundle.index._df

    def test_relative_and_absolute_root_share_bundle(self, tmp_path, clean_memo, monkeypatch):
        gp = self._root(tmp_path)
        monkeypatch.chdir(tmp_path)
        a = load_bundle(gp, repo_root=".")
        b = load_bundle(gp, repo_root=str(tmp_path))
        assert a is b


class TestContextPackBodies:
    def _root(self, tmp_path):
        (tmp_path / "alpha.py").write_text("def f():\n    return packbodymarker()\n")
        (tmp_path / "beta.py").write_text("def g():\n    return 1\n")
        write_graph(
            tmp_path / "graphify-out" / "graph.json",
            nodes=[_node("a", "alpha", "alpha.py"), _node("b", "beta", "beta.py")],
        )

    def test_inline_pack_finds_body_only_identifier(self, tmp_path, clean_memo):
        from graphnav.multirepo import build_context_pack_inline

        self._root(tmp_path)
        out = build_context_pack_inline(
            str(tmp_path), "packbodymarker", top_files=2, query_cfg=QueryConfig(),
            auto_rebuild=False,
        )
        assert "alpha.py" in out
        assert "beta.py" not in out

    def test_inline_pack_respects_index_file_bodies_off(self, tmp_path, clean_memo):
        from graphnav.multirepo import build_context_pack_inline

        self._root(tmp_path)
        out = build_context_pack_inline(
            str(tmp_path), "packbodymarker", top_files=2,
            query_cfg=QueryConfig(index_file_bodies=False), auto_rebuild=False,
        )
        assert "alpha.py" not in out


def _pack_root(tmp_path):
    nodes = [
        _node("d", "widget", "docs/widget.md"),
        _node("c", "widget", "src/widget.py"),
        _node("g", "gadget", "src/gadget.py", community=7),
    ]
    write_graph(tmp_path / "graphify-out" / "graph.json", nodes=nodes)
    return str(tmp_path)


def _pack_files(pack):
    return [
        line[2:].split(" ")[0] for line in pack.splitlines() if line.startswith("- ") and "/" in line
    ]


class TestDefaultConfigEndToEnd:
    PROMPT = "widget\nThanks so much for your pull request\n- [ ] gadget\n"

    def test_default_pack_cleans_prompt_and_demotes_docs(self, tmp_path, clean_memo):
        from graphnav.multirepo import build_context_pack

        root = _pack_root(tmp_path)
        files = _pack_files(build_context_pack(root, self.PROMPT, query_cfg=QueryConfig()))
        assert "src/gadget.py" not in files
        assert files[:2] == ["src/widget.py", "docs/widget.md"]

    def test_default_pack_without_explicit_config_matches_default(self, tmp_path, clean_memo):
        from graphnav.multirepo import build_context_pack

        root = _pack_root(tmp_path)
        assert _pack_files(build_context_pack(root, self.PROMPT)) == _pack_files(
            build_context_pack(root, self.PROMPT, query_cfg=QueryConfig())
        )

    def test_opting_out_restores_raw_ranking(self, tmp_path, clean_memo):
        from graphnav.multirepo import build_context_pack

        root = _pack_root(tmp_path)
        cfg = QueryConfig(clean_query=False, demote_docs=False)
        files = _pack_files(build_context_pack(root, self.PROMPT, query_cfg=cfg))
        assert "src/gadget.py" in files
        assert files.index("docs/widget.md") < files.index("src/widget.py")

    def test_default_config_flags_reach_query_files(self, tmp_path, monkeypatch, clean_memo):
        import graphnav.graph_query as gq
        from graphnav.multirepo import build_context_pack

        seen = {}
        real = gq.query_files

        def spy(*args, **kwargs):
            seen.update(kwargs)
            return real(*args, **kwargs)

        monkeypatch.setattr(gq, "query_files", spy)
        build_context_pack(_pack_root(tmp_path), "widget", query_cfg=QueryConfig())
        assert seen["clean_query"] is True
        assert seen["demote_docs"] is True

    def test_missing_config_file_yields_cleaning_defaults(self, tmp_path):
        cfg = load_config(str(tmp_path / "absent.toml"))
        assert cfg.query.clean_query is True
        assert cfg.query.demote_docs is True
