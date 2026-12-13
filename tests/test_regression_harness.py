import json
import math
import os
from pathlib import Path

import pytest

from eval.regression import freshness, manifest, metrics, rules


def _row(set_name, cid, served, full=None):
    full = served if full is None else full
    def arm(v):
        return {"5": v, "10": v, "20": v}
    return {"id": cid, "set": set_name, "served": arm(served), "full": arm(full)}


class TestNorm:
    def test_strips_workspace_prefix(self):
        assert metrics.norm("/workspace/repo123/src/a.py") == "src/a.py"

    def test_strips_leading_dot_slash(self):
        assert metrics.norm("./src/a.py") == "src/a.py"

    def test_strips_repeated_dot_slash(self):
        assert metrics.norm("././src/a.py") == "src/a.py"

    def test_backslashes(self):
        assert metrics.norm("src\\pkg\\a.py") == "src/pkg/a.py"

    def test_workspace_then_dot_slash(self):
        assert metrics.norm("/workspace/x/./a.py") == "a.py"

    def test_plain_path_untouched(self):
        assert metrics.norm("a/b.py") == "a/b.py"

    def test_non_string_coerced(self):
        assert metrics.norm(Path("a/b.py")) == "a/b.py"

    def test_inner_dot_slash_kept(self):
        assert metrics.norm("a/./b.py") == "a/./b.py"


class TestCoverage:
    def test_full_and_partial(self):
        assert metrics.coverage(["a", "b"], ["a", "b"]) == 1.0
        assert metrics.coverage(["a"], ["a", "b"]) == 0.5
        assert metrics.coverage([], ["a"]) == 0.0

    def test_empty_gold_raises(self):
        with pytest.raises(ValueError):
            metrics.coverage(["a"], [])

    def test_normalises_both_sides(self):
        assert metrics.coverage(["/workspace/r/a.py"], ["./a.py"]) == 1.0

    def test_duplicates_in_prediction_do_not_inflate(self):
        assert metrics.coverage(["a", "a", "a"], ["a", "b"]) == 0.5

    def test_duplicate_gold_collapse(self):
        assert metrics.coverage(["a"], ["a", "./a"]) == 1.0

    def test_coverage_at_default_ks(self):
        files = [f"f{i}" for i in range(30)]
        gold = ["f0", "f7", "f15", "f25"]
        got = metrics.coverage_at(files, gold)
        assert got == {"5": 0.25, "10": 0.5, "20": 0.75}

    def test_coverage_at_short_prediction(self):
        assert metrics.coverage_at(["a"], ["a"]) == {"5": 1.0, "10": 1.0, "20": 1.0}

    def test_coverage_at_custom_ks_and_generator(self):
        got = metrics.coverage_at((x for x in ["a", "b", "c"]), ["c"], ks=(1, 3))
        assert got == {"1": 0.0, "3": 1.0}

    def test_mean(self):
        assert metrics.mean([1, 2, 3]) == 2
        assert math.isnan(metrics.mean([]))


class TestAcceptedKwargs:
    def test_var_kwargs_passes_everything(self):
        def f(a, **kw):
            pass
        kw = {"a": 1, "zzz": 2}
        assert metrics.accepted_kwargs(f, kw) == kw

    def test_filters_unknown(self):
        def f(a, b=2):
            pass
        assert metrics.accepted_kwargs(f, {"a": 1, "b": 2, "c": 3}) == {"a": 1, "b": 2}

    def test_keyword_only_allowed(self):
        def f(a, *, b=1):
            pass
        assert metrics.accepted_kwargs(f, {"a": 1, "b": 2, "c": 3}) == {"a": 1, "b": 2}

    def test_positional_only_and_var_positional_excluded(self):
        def f(a, /, b, *args):
            pass
        assert metrics.accepted_kwargs(f, {"a": 1, "b": 2, "args": 3}) == {"b": 2}

    def test_old_v203_signature_drops_new_kwargs(self):
        def find_files(graph, query, limit=10):
            pass
        kwargs = {"graph": 1, "query": "q", "limit": 5, "repo_root": "/r", "index_bodies": True,
                  "clean_query": True, "demote_docs": True}
        assert metrics.accepted_kwargs(find_files, kwargs) == {"graph": 1, "query": "q", "limit": 5}

    def test_new_signature_keeps_new_kwargs(self):
        def find_files(graph, query, limit=10, repo_root=None, index_bodies=False, clean_query=False,
                       demote_docs=False):
            pass
        kwargs = {"query": "q", "repo_root": "/r", "index_bodies": True, "clean_query": True,
                  "demote_docs": True, "other": 1}
        assert set(metrics.accepted_kwargs(find_files, kwargs)) == {"query", "repo_root", "index_bodies",
                                                                    "clean_query", "demote_docs"}

    def test_uninspectable_returns_all(self):
        class NoSig:
            def __call__(self, *a):
                pass
            @property
            def __signature__(self):
                raise ValueError("no signature")
        kw = {"a": 1}
        assert metrics.accepted_kwargs(NoSig(), kw) == kw

    def test_returns_copy(self):
        def f(**kw):
            pass
        kw = {"a": 1}
        out = metrics.accepted_kwargs(f, kw)
        out["b"] = 2
        assert "b" not in kw

    def test_empty(self):
        def f(a):
            pass
        assert metrics.accepted_kwargs(f, {}) == {}


class TestBinomial:
    @pytest.mark.parametrize("s,n,expected", [
        (0, 0, 1.0),
        (0, 1, 1.0),
        (0, 5, 2 / 32),
        (5, 5, 2 / 32),
        (1, 5, 12 / 32),
        (2, 4, 1.0),
        (1, 2, 1.0),
        (0, 10, 2 / 1024),
        (3, 10, 2 * 176 / 1024),
        (5, 10, 1.0),
        (0, 6, 2 / 64),
        (1, 6, 14 / 64),
    ])
    def test_known_values(self, s, n, expected):
        assert rules.binom_two_sided_p(s, n) == pytest.approx(expected)

    def test_symmetry(self):
        for n in range(1, 25):
            for s in range(n + 1):
                assert rules.binom_two_sided_p(s, n) == pytest.approx(rules.binom_two_sided_p(n - s, n))

    def test_bounded(self):
        for n in range(0, 30):
            for s in range(n + 1):
                assert 0.0 <= rules.binom_two_sided_p(s, n) <= 1.0

    @pytest.mark.parametrize("s,n", [(-1, 5), (6, 5), (0, -1)])
    def test_invalid(self, s, n):
        with pytest.raises(ValueError):
            rules.binom_two_sided_p(s, n)

    def test_large_n_no_overflow(self):
        p = rules.binom_two_sided_p(400, 1000)
        assert 0.0 < p < 1e-9

    def test_matches_scipy(self):
        stats = pytest.importorskip("scipy.stats")
        for n in (1, 2, 5, 10, 17, 30, 60):
            for s in range(n + 1):
                assert rules.binom_two_sided_p(s, n) == pytest.approx(
                    float(stats.binomtest(s, n, 0.5).pvalue), rel=1e-6, abs=1e-12)

    def test_sign_test_matches_exact(self):
        for w, l in [(0, 0), (3, 1), (10, 2), (1, 9), (7, 7)]:
            assert rules.sign_test_p(w, l) == pytest.approx(rules.binom_two_sided_p(w, w + l), abs=1e-9)

    def test_sign_test_no_scipy_fallback(self, monkeypatch):
        import builtins
        real = builtins.__import__

        def blocked(name, *a, **k):
            if name.startswith("scipy"):
                raise ImportError(name)
            return real(name, *a, **k)
        monkeypatch.setattr(builtins, "__import__", blocked)
        assert rules.sign_test_p(0, 5) == pytest.approx(2 / 32)

    def test_sign_test_no_discordant(self):
        assert rules.sign_test_p(0, 0) == 1.0


class TestWinsLossesTies:
    def test_basic(self):
        assert rules.wins_losses_ties([(0.5, 1.0), (1.0, 0.5), (0.5, 0.5)]) == (1, 1, 1)

    def test_empty(self):
        assert rules.wins_losses_ties([]) == (0, 0, 0)

    def test_float_noise_is_tie(self):
        assert rules.wins_losses_ties([(0.3, 0.1 + 0.2), (0.1 + 0.2, 0.3)]) == (0, 0, 2)

    def test_ties_dropped_from_sign_test(self):
        w, l, t = rules.wins_losses_ties([(0.5, 0.5)] * 50 + [(0.0, 1.0)] * 2)
        assert (w, l, t) == (2, 0, 50)
        assert rules.sign_test_p(w, l) == pytest.approx(0.5)


class TestRetrievalVerdict:
    def test_pass_no_change(self):
        assert rules.retrieval_verdict(0.5, 0.5, 0, 0, 1.0) == []

    def test_drop_over_tolerance_fails(self):
        reasons = rules.retrieval_verdict(0.50, 0.48, 0, 0, 1.0)
        assert len(reasons) == 1 and "dropped" in reasons[0]

    def test_drop_exactly_tolerance_passes(self):
        assert rules.retrieval_verdict(0.51, 0.50, 0, 0, 1.0) == []
        assert rules.retrieval_verdict(1.0, 0.99, 0, 0, 1.0) == []

    def test_drop_just_over_tolerance_fails(self):
        assert rules.retrieval_verdict(0.5, 0.5 - 0.0101, 0, 0, 1.0)

    def test_significant_losses_fail(self):
        reasons = rules.retrieval_verdict(0.5, 0.5, 1, 9, 0.02)
        assert len(reasons) == 1 and "sign test" in reasons[0]

    def test_not_significant_losses_pass(self):
        assert rules.retrieval_verdict(0.5, 0.5, 3, 7, 0.34) == []

    def test_p_exactly_alpha_passes(self):
        assert rules.retrieval_verdict(0.5, 0.5, 1, 9, 0.05) == []

    def test_significant_but_candidate_better_passes(self):
        assert rules.retrieval_verdict(0.4, 0.6, 9, 1, 0.02) == []

    def test_both_reasons(self):
        assert len(rules.retrieval_verdict(0.6, 0.4, 1, 20, 0.001)) == 2


class TestCompareRetrieval:
    def test_identical_passes(self):
        rows = [_row("django", f"d{i}", 0.5) for i in range(5)]
        out = rules.compare_retrieval(rows, rows)
        assert out["passed"] and out["losses"] == [] and out["missing"] == []
        assert {(g["set"], g["arm"]) for g in out["groups"]} == {("django", "served"), ("django", "full")}

    def test_mean_drop_fails(self):
        base = [_row("django", f"d{i}", 1.0) for i in range(4)]
        cand = [_row("django", f"d{i}", 0.5 if i == 0 else 1.0) for i in range(4)]
        out = rules.compare_retrieval(base, cand)
        assert not out["passed"]
        assert len(out["losses"]) == 2
        assert {l["id"] for l in out["losses"]} == {"d0"}

    def test_significant_losses_fail_even_with_small_mean_drop(self):
        base = [_row("cli", f"c{i}", 0.80) for i in range(12)]
        cand = [_row("cli", f"c{i}", 0.795) for i in range(12)]
        out = rules.compare_retrieval(base, cand)
        assert not out["passed"]
        g = out["groups"][0]
        assert g["losses"] == 12 and g["wins"] == 0 and g["p"] < 0.05
        assert any("sign test" in r for r in g["reasons"])

    def test_candidate_better_passes_even_if_significant(self):
        base = [_row("svelte", f"s{i}", 0.2) for i in range(12)]
        cand = [_row("svelte", f"s{i}", 0.9) for i in range(12)]
        out = rules.compare_retrieval(base, cand)
        assert out["passed"]
        assert all(g["wins"] == 12 and g["p"] < 0.05 for g in out["groups"])

    def test_boundary_exact_001_drop_passes(self):
        base = [_row("mui", f"m{i}", 0.51) for i in range(2)]
        cand = [_row("mui", f"m{i}", 0.51) for i in range(2)]
        cand[0] = _row("mui", "m0", 0.50)
        cand[1] = _row("mui", "m1", 0.52)
        out = rules.compare_retrieval(base, cand)
        assert out["passed"]

    def test_empty_sets(self):
        out = rules.compare_retrieval([], [])
        assert out["groups"] == [] and out["passed"] is True

    def test_missing_ids_fail(self):
        base = [_row("django", "a", 0.5), _row("django", "b", 0.5)]
        cand = [_row("django", "a", 0.5)]
        out = rules.compare_retrieval(base, cand)
        assert out["missing"] == ["b"] and not out["passed"]

    def test_extra_candidate_ids_reported_missing(self):
        base = [_row("django", "a", 0.5)]
        cand = [_row("django", "a", 0.5), _row("django", "z", 0.5)]
        out = rules.compare_retrieval(base, cand)
        assert out["missing"] == ["z"] and not out["passed"]

    def test_candidate_error_fails(self):
        base = [_row("django", "a", 0.5)]
        bad = _row("django", "a", 0.5)
        bad["error"] = "boom"
        out = rules.compare_retrieval(base, [bad])
        assert out["candidate_errors"] == ["a"] and not out["passed"]

    def test_groups_per_set_independent(self):
        base = [_row("django", "a", 1.0), _row("cli", "b", 1.0)]
        cand = [_row("django", "a", 1.0), _row("cli", "b", 0.0)]
        out = rules.compare_retrieval(base, cand)
        by_set = {}
        for g in out["groups"]:
            by_set.setdefault(g["set"], []).append(g["passed"])
        assert by_set["django"] == [True, True]
        assert by_set["cli"] == [False, False]
        assert not out["passed"]

    def test_arms_gated_independently(self):
        base = [_row("django", "a", 1.0, 1.0)]
        cand = [_row("django", "a", 1.0, 0.0)]
        out = rules.compare_retrieval(base, cand)
        flags = {g["arm"]: g["passed"] for g in out["groups"]}
        assert flags == {"served": True, "full": False}

    def test_aggregate(self):
        base = [_row("d", "a", 0.2), _row("d", "b", 0.4)]
        cand = [_row("d", "a", 0.6), _row("d", "b", 0.8)]
        agg = rules.aggregate(base, cand, ["a", "b", "missing"], "served")
        assert agg["n"] == 2
        assert agg["base@10"] == pytest.approx(0.3) and agg["cand@10"] == pytest.approx(0.7)


class TestPerfVerdict:
    BASE = {"build_secs": 100.0, "query_secs": 2.0, "peak_rss_mb": 400.0}

    def cand(self, **over):
        return {**self.BASE, **over}

    def test_equal_passes(self):
        assert rules.perf_verdict(self.BASE, self.cand()) == []

    def test_faster_passes(self):
        assert rules.perf_verdict(self.BASE, self.cand(build_secs=10.0, query_secs=0.1, peak_rss_mb=10)) == []

    @pytest.mark.parametrize("key", ["build_secs", "query_secs", "peak_rss_mb"])
    def test_exactly_25_percent_passes(self, key):
        assert rules.perf_verdict(self.BASE, self.cand(**{key: self.BASE[key] * 1.25})) == []

    @pytest.mark.parametrize("key", ["build_secs", "query_secs", "peak_rss_mb"])
    def test_over_25_percent_fails(self, key):
        reasons = rules.perf_verdict(self.BASE, self.cand(**{key: self.BASE[key] * 1.26}))
        assert len(reasons) == 1

    def test_multiple_failures(self):
        reasons = rules.perf_verdict(self.BASE, {"build_secs": 200.0, "query_secs": 20.0, "peak_rss_mb": 4000.0})
        assert len(reasons) == 3

    def test_graph_load_not_gated(self):
        base = {**self.BASE, "graph_load_secs": 1.0}
        cand = {**self.BASE, "graph_load_secs": 100.0}
        assert rules.perf_verdict(base, cand) == []

    def test_missing_metric_flagged(self):
        reasons = rules.perf_verdict(self.BASE, {"build_secs": 100.0, "query_secs": 2.0})
        assert any("peak RSS" in r and "missing" in r for r in reasons)
        assert rules.perf_verdict({}, self.BASE)

    def test_none_metric_flagged(self):
        assert rules.perf_verdict(self.BASE, self.cand(build_secs=None))

    def test_zero_baseline_not_gated(self):
        assert rules.perf_verdict({**self.BASE, "build_secs": 0.0}, self.cand(build_secs=50.0)) == []

    def test_custom_tolerance(self):
        assert rules.perf_verdict(self.BASE, self.cand(build_secs=111.0), tolerance=0.1)
        assert not rules.perf_verdict(self.BASE, self.cand(build_secs=109.0), tolerance=0.1)


class TestFreshnessVerdict:
    @staticmethod
    def entry(ttf=5.0, missing=0, cap=120.0):
        kinds = {"graph_missing": missing} if missing else {}
        return {"time_to_fresh": ttf, "error_kinds": kinds, "cap_secs": cap}

    def test_clean_passes(self):
        res = {"scenarios": {"a": self.entry(), "b": self.entry(0.0)}}
        assert rules.freshness_verdict(res) == []

    def test_graph_missing_fails(self):
        reasons = rules.freshness_verdict({"scenarios": {"a": self.entry(missing=2)}})
        assert len(reasons) == 1 and "graph_missing" in reasons[0]

    def test_never_fresh_fails(self):
        reasons = rules.freshness_verdict({"scenarios": {"a": self.entry(ttf=None)}})
        assert len(reasons) == 1 and "not fresh" in reasons[0]

    def test_other_errors_do_not_fail(self):
        e = self.entry()
        e["error_kinds"] = {"timeout": 3, "other": 1}
        assert rules.freshness_verdict({"scenarios": {"a": e}}) == []

    def test_ttf_zero_is_fresh(self):
        assert rules.freshness_verdict({"scenarios": {"a": self.entry(ttf=0)}}) == []

    def test_fatal(self):
        reasons = rules.freshness_verdict({"fatal": "map failed", "scenarios": {}})
        assert len(reasons) == 1 and "map failed" in reasons[0]

    def test_expected_scenarios_missing(self):
        res = {"scenarios": {"a": self.entry()}, "expected_scenarios": ["a", "b"]}
        reasons = rules.freshness_verdict(res)
        assert len(reasons) == 1 and "b" in reasons[0]

    def test_empty_result(self):
        assert rules.freshness_verdict({}) == []

    def test_both_reasons_counted(self):
        reasons = rules.freshness_verdict({"scenarios": {"a": self.entry(ttf=None, missing=1)}})
        assert len(reasons) == 2


def _case(cid="x1", set_name="django", **over):
    case = {"id": cid, "set": set_name, "repo_url": "https://github.com/django/django.git",
            "sha": "a" * 40, "gold_files": ["a/b.py"]}
    case.update(over)
    return case


def _manifest(*cases):
    return {"version": 1, "cases": list(cases)}


class TestValidateManifest:
    def test_valid(self):
        assert manifest.validate_manifest(_manifest(_case("a"), _case("b"))) == []

    def test_not_dict(self):
        assert manifest.validate_manifest([])

    @pytest.mark.parametrize("data", [{}, {"cases": []}, {"cases": "x"}])
    def test_bad_cases(self, data):
        assert manifest.validate_manifest(data)

    @pytest.mark.parametrize("field", ["id", "set", "repo_url", "sha", "gold_files"])
    def test_missing_field(self, field):
        case = _case()
        del case[field]
        assert manifest.validate_manifest(_manifest(case))

    def test_duplicate_ids(self):
        errs = manifest.validate_manifest(_manifest(_case("a"), _case("a")))
        assert any("duplicate" in e for e in errs)

    @pytest.mark.parametrize("sha", ["abc", "A" * 40, "g" * 40, "a" * 39, "a" * 41, "", None, 5])
    def test_bad_sha(self, sha):
        assert manifest.validate_manifest(_manifest(_case(sha=sha)))

    @pytest.mark.parametrize("gold", [[], None, "a.py"])
    def test_empty_or_bad_gold(self, gold):
        assert manifest.validate_manifest(_manifest(_case(gold_files=gold)))

    @pytest.mark.parametrize("gold", [["/abs/a.py"], ["../a.py"], ["a/../b.py"], ["C:/a.py"], [""], ["a\x00b"], [3]])
    def test_unsafe_gold(self, gold):
        assert manifest.validate_manifest(_manifest(_case(gold_files=gold)))

    def test_duplicate_gold(self):
        assert manifest.validate_manifest(_manifest(_case(gold_files=["a.py", "a.py"])))

    @pytest.mark.parametrize("key", ["problem_statement", "question", "query", "text"])
    def test_question_text_rejected(self, key):
        errs = manifest.validate_manifest(_manifest(_case(**{key: "fix the bug"})))
        assert any("unexpected keys" in e for e in errs)

    @pytest.mark.parametrize("url", ["http://github.com/a/b.git", "https://evil.com/a/b.git",
                                      "https://github.com/a", "git@github.com:a/b.git", "", None])
    def test_bad_url(self, url):
        assert manifest.validate_manifest(_manifest(_case(repo_url=url)))

    def test_set_mixing_urls(self):
        other = _case("b", repo_url="https://github.com/other/repo.git")
        errs = manifest.validate_manifest(_manifest(_case("a"), other))
        assert any("mixes" in e for e in errs)

    @pytest.mark.parametrize("cid", ["", "a b", "a/b", None, 3])
    def test_bad_id(self, cid):
        assert manifest.validate_manifest(_manifest(_case(cid)))

    def test_non_object_case(self):
        assert manifest.validate_manifest({"cases": ["x"]})

    def test_load_manifest_roundtrip(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text(json.dumps(_manifest(_case())))
        assert manifest.load_manifest(p)["cases"][0]["id"] == "x1"

    def test_load_manifest_invalid(self, tmp_path):
        p = tmp_path / "m.json"
        p.write_text(json.dumps(_manifest(_case(sha="bad"))))
        with pytest.raises(manifest.ManifestError):
            manifest.load_manifest(p)

    def test_load_manifest_missing_and_garbage(self, tmp_path):
        with pytest.raises(manifest.ManifestError):
            manifest.load_manifest(tmp_path / "nope.json")
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        with pytest.raises(manifest.ManifestError):
            manifest.load_manifest(bad)


class TestParseAndSelect:
    def test_parse_instance_lines(self):
        text = "id1 django sha1\n\n  id2   cli   sha2  \n"
        assert manifest.parse_instance_lines(text) == [("id1", "django", "sha1"), ("id2", "cli", "sha2")]

    def test_parse_empty(self):
        assert manifest.parse_instance_lines("") == []
        assert manifest.parse_instance_lines("\n  \n") == []

    @pytest.mark.parametrize("text", ["a b", "a b c d"])
    def test_parse_bad_arity(self, text):
        with pytest.raises(manifest.ManifestError):
            manifest.parse_instance_lines(text)

    def test_select_all(self):
        m = _manifest(_case("a", "django"), _case("b", "cli", repo_url="https://github.com/cli/cli.git"))
        assert [c["id"] for c in manifest.select_cases(m)] == ["a", "b"]
        assert [c["id"] for c in manifest.select_cases(m, [])] == ["a", "b"]

    def test_select_subset(self):
        m = _manifest(_case("a", "django"), _case("b", "cli", repo_url="https://github.com/cli/cli.git"))
        assert [c["id"] for c in manifest.select_cases(m, ["cli"])] == ["b"]

    def test_select_unknown_set(self):
        with pytest.raises(manifest.ManifestError):
            manifest.select_cases(_manifest(_case()), ["nope"])

    def test_select_returns_copy(self):
        m = _manifest(_case())
        manifest.select_cases(m).clear()
        assert len(m["cases"]) == 1

    def test_gold_files_from_context(self):
        raw = json.dumps([{"file": "/workspace/r/b.py"}, {"file": "./a.py"}, {"file": "b.py"}])
        assert manifest.gold_files_from_context(raw) == ["a.py", "b.py"]

    def test_build_manifest_sha_mismatch(self):
        rows = [{"instance_id": "i", "repo_url": "https://github.com/django/django.git",
                 "base_commit": "b" * 40, "gold_context": [{"file": "a.py"}]}]
        with pytest.raises(manifest.ManifestError):
            manifest.build_manifest([("i", "django", "a" * 40)], rows, "x")

    def test_build_manifest_unknown_instance(self):
        with pytest.raises(manifest.ManifestError):
            manifest.build_manifest([("i", "django", "a" * 40)], [], "x")

    def test_build_manifest_ok_has_no_text(self):
        rows = [{"instance_id": "i", "repo_url": "https://github.com/django/django.git",
                 "base_commit": "a" * 40, "gold_context": [{"file": "a.py"}], "problem_statement": "secret"}]
        data = manifest.build_manifest([("i", "django", "a" * 40)], rows, "deadbeef")
        assert "secret" not in json.dumps(data)
        assert data["cases"][0]["gold_files"] == ["a.py"]


class TestCommittedManifest:
    @pytest.fixture
    def data(self):
        return manifest.load_manifest()

    def test_validates(self):
        raw = json.loads(manifest.MANIFEST_PATH.read_text(encoding="utf-8"))
        assert manifest.validate_manifest(raw) == []

    def test_115_cases(self, data):
        assert len(data["cases"]) == 115

    def test_sets(self, data):
        assert {c["set"] for c in data["cases"]} == set(manifest.SETS)
        assert manifest.SETS == ("django", "cli", "sympy", "svelte", "mui")

    def test_unique_ids(self, data):
        ids = [c["id"] for c in data["cases"]]
        assert len(ids) == len(set(ids))

    def test_no_question_text(self, data):
        for c in data["cases"]:
            assert set(c) == {"id", "set", "repo_url", "sha", "gold_files"}
        raw = manifest.MANIFEST_PATH.read_text(encoding="utf-8")
        for needle in ("problem_statement", "question", "hints_text", "issue_text"):
            assert needle not in raw

    def test_gold_nonempty_and_relative(self, data):
        for c in data["cases"]:
            assert c["gold_files"] and all(manifest.safe_relpath(g) for g in c["gold_files"])

    def test_source_pinned(self, data):
        assert len(data["source"]["revision"]) == 40
        assert len(data["source"]["parquet_sha256"]) == 64

    def test_select_each_set(self, data):
        total = 0
        for s in manifest.SETS:
            sel = manifest.select_cases(data, [s])
            assert sel and all(c["set"] == s for c in sel)
            total += len(sel)
        assert total == 115


class TestParseFind:
    def test_matches_name_and_path(self):
        out = "Foo() — pkg/a.go:L10-L20\nBar — pkg/b.go:L1\n"
        assert freshness.parse_find(out, "Foo") == ["pkg/a.go"]
        assert freshness.parse_find(out, "Bar") == ["pkg/b.go"]

    def test_no_match(self):
        assert freshness.parse_find("Foo — a.go:L1\n", "Baz") == []

    def test_empty(self):
        assert freshness.parse_find("", "Foo") == []

    def test_multiple_paths(self):
        out = "Foo — a.go:L1\nFoo() — b/c.go:12\n"
        assert freshness.parse_find(out, "Foo") == ["a.go", "b/c.go"]

    def test_requires_exact_name(self):
        assert freshness.parse_find("FooBar — a.go:L1\n", "Foo") == []

    def test_line_without_range(self):
        assert freshness.parse_find("Foo — a.go:\n", "Foo") == ["a.go"]

    def test_leading_whitespace(self):
        assert freshness.parse_find("   Foo — a.go:L1   \n", "Foo") == ["a.go"]


class TestIsFresh:
    def probe(self, found=True, paths=("a.go",), error=None):
        return {"found": found, "paths": list(paths), "error": error}

    def test_error_never_fresh(self):
        assert not freshness.is_fresh(self.probe(error={"kind": "other"}), {"present": True})
        assert not freshness.is_fresh(self.probe(found=False, paths=[], error={"kind": "x"}), {"present": False})

    def test_absent_expected(self):
        expect = {"present": False, "path": None}
        assert freshness.is_fresh(self.probe(found=False, paths=[]), expect)
        assert not freshness.is_fresh(self.probe(), expect)

    def test_present_not_found(self):
        assert not freshness.is_fresh(self.probe(found=False, paths=[]), {"present": True, "path": "a.go"})

    def test_present_no_path_constraint(self):
        assert freshness.is_fresh(self.probe(), {"present": True})
        assert freshness.is_fresh(self.probe(), {"present": True, "path": None})

    def test_path_exact_and_suffix(self):
        expect = {"present": True, "path": "pkg/a.go"}
        assert freshness.is_fresh(self.probe(paths=["pkg/a.go"]), expect)
        assert freshness.is_fresh(self.probe(paths=["root/pkg/a.go"]), expect)

    def test_path_mismatch(self):
        expect = {"present": True, "path": "pkg/a.go"}
        assert not freshness.is_fresh(self.probe(paths=["pkg/old.go"]), expect)
        assert not freshness.is_fresh(self.probe(paths=["xpkg/a.go"]), expect)


class TestClassifyGnError:
    def res(self, rc=1, stderr=""):
        return {"rc": rc, "stdout": "", "stderr": stderr}

    def test_timeout(self):
        assert freshness.classify_gn_error(self.res(None, "TIMEOUT after 5s")) == "timeout"

    def test_graph_missing(self):
        assert freshness.classify_gn_error(self.res(1, "error: no knowledge graph found")) == "graph_missing"

    def test_unreadable(self):
        assert freshness.classify_gn_error(self.res(1, "could not read graph.json")) == "graph_unreadable"

    def test_other(self):
        assert freshness.classify_gn_error(self.res(2, "boom")) == "other"

    def test_timeout_wins_over_message(self):
        assert freshness.classify_gn_error(self.res(None, "no knowledge graph")) == "timeout"


class TestApplyEdit:
    def targets(self):
        return {
            "add_func_shallow": {"file": "a/b.go"},
            "add_func_deep": {"file": "a/b/c/d/e.go", "dir_depth": 4},
            "rebuild_window": {"file": "a/b.go"},
            "new_file": {"dir": "pkg/x", "package": "x"},
            "rename_file": {"file": "pkg/y/old.go", "function": "RenameMeFunction"},
            "delete_func": {"file": "pkg/z/del.go", "function": "DeleteMeFunction"},
        }

    @pytest.fixture
    def repo(self, tmp_path):
        files = {
            "a/b.go": "package a\n",
            "a/b/c/d/e.go": "package e\n",
            "pkg/x/x.go": "package x\n",
            "pkg/y/old.go": "package y\n\nfunc RenameMeFunction() {}\n",
            "pkg/z/del.go": ("package z\n\nfunc Keep() {\n}\n\n// DeleteMeFunction does a thing.\n"
                             "// more doc\nfunc DeleteMeFunction(a int) {\n\tx := 1\n\t_ = x\n}\n\nfunc After() {\n}\n"),
        }
        for rel, body in files.items():
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        return tmp_path

    @pytest.mark.parametrize("scenario,label", [("add_func_shallow", "Shallow"), ("add_func_deep", "Deep"),
                                                ("rebuild_window", "Window")])
    def test_add_func(self, repo, scenario, label):
        t = self.targets()
        expect, info = freshness.apply_edit(scenario, str(repo), t, "R000001")
        assert expect == {"name": f"GnRegressProbe{label}R000001", "present": True, "path": t[scenario]["file"]}
        assert f"func {expect['name']}() {{}}" in (repo / t[scenario]["file"]).read_text()
        assert info["scenario"] == scenario

    def test_new_file(self, repo):
        expect, info = freshness.apply_edit("new_file", str(repo), self.targets(), "R000002")
        assert expect["path"] == "pkg/x/gn_regress_probe_r000002.go"
        body = (repo / expect["path"]).read_text()
        assert body.startswith("package x\n")
        assert f"func {expect['name']}()" in body
        assert freshness.NEW_FILE_IMPORT in body

    def test_rename_file(self, repo):
        expect, info = freshness.apply_edit("rename_file", str(repo), self.targets(), "R000003")
        assert not (repo / "pkg/y/old.go").exists()
        assert (repo / expect["path"]).is_file()
        assert expect["path"] == "pkg/y/old_gnregr000003.go"
        assert expect["name"] == "RenameMeFunction" and expect["present"] is True
        assert info["old"] == "pkg/y/old.go" and info["new"] == expect["path"]

    def test_delete_func(self, repo):
        expect, info = freshness.apply_edit("delete_func", str(repo), self.targets(), "R000004")
        text = (repo / "pkg/z/del.go").read_text()
        assert "DeleteMeFunction" not in text
        assert "more doc" not in text
        assert "func Keep()" in text and "func After()" in text
        assert expect == {"name": "DeleteMeFunction", "present": False, "path": None}
        assert info["deleted_lines"] == 6

    def test_unknown_scenario(self, repo):
        with pytest.raises(KeyError):
            freshness.apply_edit("bogus", str(repo), self.targets(), "R1")

    def test_scenarios_constant(self):
        assert set(freshness.SCENARIOS) == set(self.targets())


class TestSelectTargets:
    def tree(self):
        blobs = {
            "cmd/gh/main.go": "package main\nfunc main() {}\n",
            "pkg/cmd/shallow.go": "package cmd\nfunc Small() {}\n",
            "pkg/cmd/shallow_test.go": "package cmd\n",
            "vendor/a/b/c/d/e/v.go": "package v\n",
            "a/b/c/d/e/deep.go": "package deep\nfunc Deep() {}\n",
            "internal/ghrepo/sub/g.go": "package ghrepo\n",
            "internal/tool/sub/t.go": "package tool\nfunc RareFunctionName1() {}\nfunc Common() {}\n",
            "internal/other/sub/o.go": "package other\nfunc AnotherRareFunc2() {}\nfunc Common() {}\n",
            "internal/busy/sub/b.go": "package busy\nfunc UsedEverywhereFn() {}\nUsedEverywhereFn UsedEverywhereFn\n",
        }
        return sorted(blobs), blobs

    def test_selection(self):
        files, blobs = self.tree()
        t = freshness.select_targets(files, blobs)
        assert freshness.dir_depth(t["add_func_shallow"]["file"]) == 2
        assert t["add_func_shallow"]["file"] == "cmd/gh/main.go"
        assert t["add_func_deep"] == {"file": "a/b/c/d/e/deep.go", "dir_depth": 5}
        assert t["rebuild_window"] == t["add_func_shallow"]
        assert "/ghrepo" not in t["new_file"]["dir"]
        assert t["new_file"]["package"] in {"tool", "other", "busy", "main"}
        assert t["delete_func"]["file"] != t["rename_file"]["file"]
        assert t["delete_func"]["function"] != t["rename_file"]["function"]

    def test_delete_and_rename_pick_unique_long_names(self):
        files, blobs = self.tree()
        t = freshness.select_targets(files, blobs)
        chosen = {t["delete_func"]["function"], t["rename_file"]["function"]}
        assert chosen <= {"RareFunctionName1", "AnotherRareFunc2", "UsedEverywhereFn"}
        assert "UsedEverywhereFn" not in chosen

    def test_deep_excludes_vendor(self):
        files, blobs = self.tree()
        t = freshness.select_targets(files, blobs)
        assert not t["add_func_deep"]["file"].startswith("vendor/")

    def test_no_deep_file_raises(self):
        files, blobs = self.tree()
        del blobs["a/b/c/d/e/deep.go"]
        with pytest.raises(StopIteration):
            freshness.select_targets(sorted(blobs), blobs)

    def test_eligible(self):
        assert freshness.eligible("a/b/c.go")
        assert not freshness.eligible("a/b/c_test.go")
        assert not freshness.eligible("vendor/a/c.go")
        assert not freshness.eligible("a/testdata/c.go")
        assert not freshness.eligible(".github/a/c.go")
        assert not freshness.eligible("a/b/mock_thing.go")
        assert not freshness.eligible("a/b/c.py")


class TestSummariseAndHelpers:
    def probe(self, elapsed, fresh, error=None, stale=False):
        return {"elapsed": elapsed, "fresh": fresh, "error": error, "stale_notice": stale, "paths": ["x"]}

    def test_summarise(self):
        probes = [self.probe(0, False, {"kind": "graph_missing"}, True), self.probe(5, True),
                  self.probe(10, False)]
        s = freshness.summarise(probes, 5, 120)
        assert s["first_probe_fresh"] is False
        assert s["time_to_fresh"] == 5
        assert s["error_kinds"] == {"graph_missing": 1}
        assert s["regressed_after_fresh"] is True
        assert s["stale_notice_first_probe"] and s["stale_notice_any"]
        assert all("paths" not in p for p in s["probes"])

    def test_summarise_never_fresh(self):
        s = freshness.summarise([self.probe(0, False)], None, 60)
        assert s["time_to_fresh"] is None and s["regressed_after_fresh"] is False

    def test_truncate(self):
        assert freshness.truncate("abc") == "abc"
        out = freshness.truncate("x" * 600)
        assert out.endswith("...[truncated]") and len(out) == freshness.OUTPUT_CAP + len("...[truncated]")

    def test_summarise_feeds_verdict(self):
        s = freshness.summarise([self.probe(0, True)], 0, 120)
        assert rules.freshness_verdict({"scenarios": {"a": s}}) == []
