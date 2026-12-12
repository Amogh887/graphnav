import math

from eval.regression.metrics import KS, mean

GATE_K = "10"
MEAN_DROP_TOLERANCE = 0.01
SIGN_TEST_ALPHA = 0.05
PERF_TOLERANCE = 0.25
EPSILON = 1e-9
ARMS = ("served", "full")


def binom_two_sided_p(successes, trials):
    if trials < 0 or not 0 <= successes <= trials:
        raise ValueError("need 0 <= successes <= trials")
    if trials == 0:
        return 1.0
    tail = min(successes, trials - successes)
    total = sum(math.comb(trials, i) for i in range(tail + 1))
    return min(1.0, 2.0 * total / 2.0 ** trials)


def sign_test_p(wins, losses):
    n = wins + losses
    if n == 0:
        return 1.0
    try:
        from scipy.stats import binomtest
    except ImportError:
        return binom_two_sided_p(wins, n)
    return float(binomtest(wins, n, 0.5).pvalue)


def wins_losses_ties(pairs):
    wins = losses = ties = 0
    for base, cand in pairs:
        if cand > base + EPSILON:
            wins += 1
        elif cand < base - EPSILON:
            losses += 1
        else:
            ties += 1
    return wins, losses, ties


def retrieval_verdict(base_mean, cand_mean, wins, losses, p_value):
    reasons = []
    if base_mean - cand_mean > MEAN_DROP_TOLERANCE + EPSILON:
        reasons.append(f"mean @{GATE_K} dropped {base_mean - cand_mean:.3f} (> {MEAN_DROP_TOLERANCE})")
    if losses > wins and p_value < SIGN_TEST_ALPHA:
        reasons.append(f"sign test: {losses} losses vs {wins} wins, p={p_value:.3g} < {SIGN_TEST_ALPHA}")
    return reasons


def compare_retrieval(base_rows, cand_rows, arms=ARMS):
    base = {r["id"]: r for r in base_rows}
    cand = {r["id"]: r for r in cand_rows}
    common = sorted(base.keys() & cand.keys())
    sets = sorted({base[i]["set"] for i in common})
    groups = []
    losses = []
    for set_name in sets:
        ids = [i for i in common if base[i]["set"] == set_name]
        for arm in arms:
            row = {"set": set_name, "arm": arm, "n": len(ids)}
            for k in KS:
                row[f"base@{k}"] = mean(base[i][arm][str(k)] for i in ids)
                row[f"cand@{k}"] = mean(cand[i][arm][str(k)] for i in ids)
            pairs = [(base[i][arm][GATE_K], cand[i][arm][GATE_K]) for i in ids]
            w, l, t = wins_losses_ties(pairs)
            p = sign_test_p(w, l)
            row.update(wins=w, losses=l, ties=t, p=p)
            row["reasons"] = retrieval_verdict(row[f"base@{GATE_K}"], row[f"cand@{GATE_K}"], w, l, p)
            row["passed"] = not row["reasons"]
            groups.append(row)
            for i in ids:
                b, c = base[i][arm][GATE_K], cand[i][arm][GATE_K]
                if c < b - EPSILON:
                    losses.append({"id": i, "set": set_name, "arm": arm, "base": b, "cand": c})
    cand_errors = sorted(i for i in common if cand[i].get("error"))
    missing = sorted((base.keys() | cand.keys()) - (base.keys() & cand.keys()))
    passed = all(g["passed"] for g in groups) and not cand_errors and not missing
    return {"groups": groups, "losses": losses, "candidate_errors": cand_errors, "missing": missing,
            "passed": passed}


def aggregate(base_rows, cand_rows, ids, arm):
    base = {r["id"]: r for r in base_rows}
    cand = {r["id"]: r for r in cand_rows}
    ids = [i for i in ids if i in base and i in cand]
    out = {"n": len(ids)}
    for k in KS:
        out[f"base@{k}"] = mean(base[i][arm][str(k)] for i in ids)
        out[f"cand@{k}"] = mean(cand[i][arm][str(k)] for i in ids)
    return out


def perf_verdict(base, cand, tolerance=PERF_TOLERANCE):
    reasons = []
    for key, label in (("build_secs", "build time"), ("query_secs", "query time"), ("peak_rss_mb", "peak RSS")):
        b, c = base.get(key), cand.get(key)
        if b is None or c is None:
            reasons.append(f"{label} missing")
            continue
        if b > 0 and c > b * (1 + tolerance) + EPSILON:
            reasons.append(f"{label} {c:.3f} vs {b:.3f} (+{(c / b - 1) * 100:.0f}% > {tolerance * 100:.0f}%)")
    return reasons


def freshness_verdict(result):
    if result.get("fatal"):
        return [f"setup failed: {result['fatal']}"]
    reasons = []
    for name, entry in result.get("scenarios", {}).items():
        missing = entry.get("error_kinds", {}).get("graph_missing", 0)
        if missing:
            reasons.append(f"{name}: {missing} graph_missing probe(s)")
        if entry.get("time_to_fresh") is None:
            reasons.append(f"{name}: not fresh within {entry.get('cap_secs')}s")
    expected = result.get("expected_scenarios")
    if expected:
        absent = [s for s in expected if s not in result.get("scenarios", {})]
        if absent:
            reasons.append(f"scenarios not run: {', '.join(absent)}")
    return reasons
