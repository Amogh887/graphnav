import math

from eval.regression.metrics import KS
from eval.regression.rules import GATE_K, MEAN_DROP_TOLERANCE, PERF_TOLERANCE, SIGN_TEST_ALPHA

INFO_GROUPS = (("cb70 (django+cli)", ("django", "cli")), ("third (sympy+svelte)", ("sympy", "svelte")))


def fmt(value, digits=3):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "-"
    return f"{value:.{digits}f}"


def verdict_word(passed):
    return "PASS" if passed else "FAIL"


def retrieval_section(meta, retrieval, info_rows):
    lines = ["## Retrieval", ""]
    for side in ("baseline", "candidate"):
        w = meta["workers"].get(side) or {}
        lines.append(f"- {side}: served top_k={w.get('served_top_k')}, full top_k={w.get('full_top_k')} keep_ratio=0; "
                     f"GraphIndex kwargs {w.get('index_kwargs')}; served query kwargs {w.get('query_kwargs', {}).get('served')}")
    lines += ["", f"Gate: per set and arm, candidate mean @{GATE_K} may not fall more than {MEAN_DROP_TOLERANCE} "
                  f"below baseline, and the sign test on per-case @{GATE_K} may not show more losses than wins "
                  f"at p<{SIGN_TEST_ALPHA}.", ""]
    head = ["set", "arm", "n"] + [f"{s} @{k}" for k in KS for s in ("base", "cand")] + \
           [f"Δ@{GATE_K}", f"W/L/T @{GATE_K}", "p", "check"]
    lines.append("| " + " | ".join(head) + " |")
    lines.append("|" + "---|" * len(head))
    for g in retrieval["groups"]:
        cells = [g["set"], g["arm"], str(g["n"])]
        for k in KS:
            cells += [fmt(g[f"base@{k}"]), fmt(g[f"cand@{k}"])]
        cells += [f"{g[f'cand@{GATE_K}'] - g[f'base@{GATE_K}']:+.3f}", f"{g['wins']}/{g['losses']}/{g['ties']}",
                  fmt(g["p"]), verdict_word(g["passed"])]
        lines.append("| " + " | ".join(cells) + " |")
    for name, arm, row in info_rows:
        cells = [name, arm, str(row["n"])]
        for k in KS:
            cells += [fmt(row[f"base@{k}"]), fmt(row[f"cand@{k}"])]
        cells += [f"{row[f'cand@{GATE_K}'] - row[f'base@{GATE_K}']:+.3f}", "", "", "info"]
        lines.append("| " + " | ".join(cells) + " |")
    failing = [g for g in retrieval["groups"] if not g["passed"]]
    if failing:
        lines += ["", "Failing groups:"]
        lines += [f"- {g['set']}/{g['arm']}: {'; '.join(g['reasons'])}" for g in failing]
    lines += ["", f"### Per-case losses @{GATE_K} ({len(retrieval['losses'])})", ""]
    if retrieval["losses"]:
        lines += ["| arm | set | case | base | cand |", "|---|---|---|---|---|"]
        for l in sorted(retrieval["losses"], key=lambda x: (x["arm"], x["set"], x["id"])):
            lines.append(f"| {l['arm']} | {l['set']} | {l['id']} | {fmt(l['base'])} | {fmt(l['cand'])} |")
    else:
        lines.append("None.")
    if retrieval["candidate_errors"] or retrieval["missing"]:
        lines += ["", f"Candidate errors: {', '.join(retrieval['candidate_errors']) or 'none'}",
                  f"Missing results: {', '.join(retrieval['missing']) or 'none'}"]
    if meta.get("baseline_errors"):
        lines += ["", f"Baseline errors (counted as 0 coverage): {', '.join(meta['baseline_errors'])}"]
    return lines


def freshness_cell(entry):
    if entry is None:
        return "-", "-", "-"
    ttf = "never" if entry["time_to_fresh"] is None else f"{entry['time_to_fresh']:.1f}s"
    errors = ", ".join(f"{k}×{v}" for k, v in sorted(entry["error_kinds"].items())) or "0"
    notice = "Y" if entry["stale_notice_first_probe"] else "N"
    return ttf, errors, notice


def freshness_section(fresh, verdicts):
    lines = ["## Freshness (cli/cli, gn-default)", "",
             "Gate: candidate must reach fresh in every scenario within the cap with no graph_missing probe. "
             "Baseline is context only.", ""]
    for side in ("baseline", "candidate"):
        rec = fresh.get(side)
        if rec and rec.get("fatal"):
            lines.append(f"- {side}: FATAL {rec['fatal']}")
        elif rec:
            lines.append(f"- {side}: {rec['ref']} ({rec['sha'][:7]}), initial map {rec['init']['secs']:.1f}s")
    lines += ["", "| scenario | base ttf | base errors | base stale notice | cand ttf | cand errors | cand stale notice |",
              "|---|---|---|---|---|---|---|"]
    scenarios = []
    for side in ("candidate", "baseline"):
        for s in (fresh.get(side) or {}).get("expected_scenarios", []):
            if s not in scenarios:
                scenarios.append(s)
    for s in scenarios:
        b = freshness_cell((fresh.get("baseline") or {}).get("scenarios", {}).get(s))
        c = freshness_cell((fresh.get("candidate") or {}).get("scenarios", {}).get(s))
        lines.append(f"| {s} | " + " | ".join(b + c) + " |")
    if verdicts.get("baseline"):
        lines += ["", "Baseline issues (not gated): " + "; ".join(verdicts["baseline"])]
    if verdicts.get("candidate"):
        lines += ["", "Candidate failures: " + "; ".join(verdicts["candidate"])]
    return lines


def perf_section(perf, reasons):
    lines = ["## Perf", "",
             f"Largest django tree `{perf['case']}`, {perf['n_queries']} served queries, {perf['repeats']} fresh "
             f"subprocesses per ref, medians. Gate: candidate build or query time, or peak RSS, more than "
             f"{PERF_TOLERANCE * 100:.0f}% above `{perf['baseline_ref']}` fails.", "",
             "| metric | baseline | candidate | change |", "|---|---|---|---|"]
    b, c = perf["results"]["baseline"]["median"], perf["results"]["candidate"]["median"]
    for key, label in (("load_secs", "graph.json load s (not gated)"), ("build_secs", "index build s"),
                       ("query_secs", f"{perf['n_queries']} queries s"), ("peak_rss_mb", "peak RSS MB")):
        change = f"{(c[key] / b[key] - 1) * 100:+.0f}%" if b[key] else "-"
        lines.append(f"| {label} | {fmt(b[key])} | {fmt(c[key])} | {change} |")
    if reasons:
        lines += ["", "Failures: " + "; ".join(reasons)]
    return lines


def render(meta, checks, retrieval=None, info_rows=(), fresh=None, fresh_verdicts=None, perf=None,
           perf_reasons=None):
    overall = all(v["passed"] for v in checks.values())
    lines = [f"# GraphNav regression: {meta['baseline']['name']} ({meta['baseline']['sha'][:7]}) vs "
             f"{meta['candidate']['label']}", "",
             f"- started {meta['started']}, graphify {meta.get('graphify')}"
             + (f", retrieval cases {meta['n_cases']}" if "n_cases" in meta else "")
             + f" (trees missing: {', '.join(meta.get('tree_failures') or []) or 'none'})",
             "- phase seconds: " + ", ".join(f"{k} {v:.0f}" for k, v in meta["phase_secs"].items()), "",
             "## Verdict", ""]
    for name, v in checks.items():
        detail = f" — {'; '.join(v['reasons'])}" if v["reasons"] else ""
        lines.append(f"- {name}: {verdict_word(v['passed'])}{detail}")
    lines += [f"- overall: {verdict_word(overall)}", ""]
    if retrieval is not None:
        lines += retrieval_section(meta, retrieval, info_rows) + [""]
    if fresh is not None:
        lines += freshness_section(fresh, fresh_verdicts or {}) + [""]
    if perf is not None:
        lines += perf_section(perf, perf_reasons or []) + [""]
    return "\n".join(lines)
