# Benchmark regression suite

Compares a baseline git ref of GraphNav against the current working tree on real repositories, side by side in one run, and exits 1 if the working tree regressed. It is not part of the pytest suite: it needs graphify, network access on first use, and minutes of compute.

## What is measured

- **Retrieval coverage.** 115 ContextBench cases in five sets (django 50, cli 20, sympy 15, svelte 15, mui 15). Each ref ranks files through its own public path (`graph_query.GraphIndex` + `query_files`) using its own `QueryConfig()` defaults. Keyword arguments a ref does not accept (`repo_root`, `index_bodies`, `clean_query`, `demote_docs` on v2.0.3) are dropped by signature. Two arms:
  - `served`: the ref's own `top_k` and `keep_ratio`, as users get them.
  - `full`: top 20, `keep_ratio=0`, other defaults unchanged.
  Coverage is the share of gold files in the top 5, 10 and 20. Recency boosting is off (`recency=None`) so results do not depend on git history.
- **Freshness.** On a fresh worktree of cli/cli at a pinned commit, each ref runs `python -m graphnav.cli map`, then six edits (shallow add, depth-5 add, new file, rename, delete, a rebuild window probed every 0.5 s). After each edit `graphnav find <symbol>` is polled until the answer is correct, with a 120 s cap. It records time to fresh, `graph_missing` and other probe errors, and whether the stale notice was printed.
- **Speed and memory.** On the largest django graph, 3 fresh subprocesses per ref: index build time, 20 served queries, peak RSS. Medians are compared.

Graphs are built once by graphify and shared by both refs, so only GraphNav changes are measured.

## Thresholds

| check | fails when |
|---|---|
| retrieval | for any set and arm, candidate mean @10 is more than 0.01 below baseline, or the two-sided sign test on per-case @10 (ties dropped) shows more losses than wins at p < 0.05; any candidate worker error or unprepared tree also fails |
| freshness | candidate has any `graph_missing` probe, or any scenario not fresh within 120 s (baseline shown for context only) |
| perf | candidate median build time, query time or peak RSS is more than 25% above the perf baseline |

Exit codes: 0 pass, 1 regression, 2 setup error (bad ref, missing dataset, worker crash).

## Running

```
python eval/regression/run.py [--baseline REF] [--perf-baseline REF] [--only retrieval,freshness,perf]
                              [--sets django,cli,...] [--cache DIR] [--reuse-trees DIR]
                              [--source-repos DIR] [--contextbench PATH]
```

- `--baseline` defaults to the newest `v*` tag. It is checked out with `git worktree add --detach` under the cache. The candidate is the working tree. Each side runs in its own subprocess with `PYTHONPATH` pointing at its checkout.
- `--cache` defaults to `~/.cache/graphnav-regress` (or `$GRAPHNAV_REGRESS_CACHE`). It holds blobless clones, case worktrees with graphs, ref worktrees, the freshness worktrees and the downloaded dataset. A full build of every case needs about 20 GB and graphify runs two at a time.
- `--reuse-trees DIR` symlinks existing `DIR/<case id>` trees that already have `graphify-out/graph.json` at the right commit instead of building them.
- `--source-repos DIR` clones `DIR/<set>` with `--shared` instead of cloning from GitHub.
- `--contextbench PATH` points at `contextbench_verified.parquet`. Without it the file is downloaded once from Hugging Face (`Contextbench/ContextBench`, pinned revision, sha256 checked) into the cache. Question text is read at run time and never stored in this repo.
- `--perf-baseline REF` compares speed against a different ref, for example when a release deliberately trades build time for quality.

Results go to `eval/regression/results/<timestamp>_<baseline>_vs_<candidate>/` (gitignored): `summary.md`, per-case `retrieval_*.jsonl`, `freshness_*.json`, `perf.json`, `meta.json`.

`manifest.json` holds each case's id, set, repository, commit and gold file list. It was generated with:

```
python eval/regression/manifest.py --contextbench PATH instances.txt instances_third.txt instances_mui.txt
```

Runtime dependencies: Python 3.11+, graphify on the interpreter's path, `pyarrow` or `pandas` to read the parquet. `scipy` and `psutil` are optional.
