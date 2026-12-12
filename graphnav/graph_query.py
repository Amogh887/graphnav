from __future__ import annotations

import json
import math
import os
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from graphnav import GraphNotFoundError
from graphnav.pathsafe import safe_join


@dataclass
class RankedFile:
    source_file: str
    score: float


ALLOWED_EXTENSIONS = {
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".java", ".kt", ".kts", ".cs", ".rb", ".rs", ".php",
    ".swift", ".scala", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
    ".hh", ".m", ".mm", ".lua", ".dart", ".ex", ".exs", ".clj",
    ".cljs", ".groovy", ".vue", ".svelte", ".sh", ".bash", ".zsh",
    ".pl", ".r", ".sql", ".proto", ".thrift", ".graphql", ".gql",
    ".md", ".mdx", ".markdown", ".rst", ".txt", ".adoc",
}

GENERATED_PATTERNS = (
    ".pb.go", ".pb.cc", ".pb.h", "_pb2.py", "_pb2.pyi", "_pb2_grpc.py",
    "pb2_grpc", "_grpc.pb.", "genproto/", "/generated/", ".generated.",
    ".g.dart", "_pb.dart",
)

MIGRATION_FILE = re.compile(r"/migrations/\d{4}_[^/]*\.py$", re.IGNORECASE)

MANIFESTS = frozenset({
    "go.mod", "go.sum", "package.json", "pyproject.toml", "setup.py",
    "setup.cfg", "cargo.toml", "pom.xml",
})

CODE_EXT = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".java", ".kt", ".kts", ".cs", ".rb", ".rs", ".php",
    ".swift", ".scala", ".c", ".cc", ".cpp", ".cxx", ".h", ".hpp",
    ".hh", ".m", ".mm", ".lua", ".dart", ".ex", ".exs", ".clj",
    ".cljs", ".groovy", ".vue", ".svelte", ".sql",
})

BODY_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
BODY_MAX_BYTES = 40000

TEMPLATE_LINE = re.compile(
    r"(?im)^\s*(?:[-*]\s*\[[ xX]\].*|thanks so much for your (?:pr|pull request).*|.*contributing guide.*|"
    r"#+\s*(?:description|steps to reproduce|expected|actual|environment|"
    r"context|your environment|search keywords).*)$"
)

DEMOTE_FACTOR = 0.5
DEMOTE_POOL = 300

DEFAULT_RELATION_WEIGHTS = {
    "calls": 1.0, "inherits": 1.0,
    "imports": 1.0, "imports_from": 1.0, "method": 1.0, "contains": 1.0,
    "references": 1.0, "uses": 1.0,
}
UNKNOWN_RELATION_WEIGHT = 1.0


def merge_relation_weights(user: dict[str, float] | None) -> dict[str, float]:
    merged = dict(DEFAULT_RELATION_WEIGHTS)
    if user:
        merged.update(user)
    return merged


def _is_rankable(source_file: str) -> bool:
    lower = source_file.lower()
    if MIGRATION_FILE.search(lower):
        return False
    if any(p in lower for p in GENERATED_PATTERNS):
        return False
    if os.path.basename(lower) in MANIFESTS:
        return True
    return os.path.splitext(lower)[1] in ALLOWED_EXTENSIONS


def _is_code_file(source_file: str) -> bool:
    lower = source_file.lower()
    return os.path.splitext(lower)[1] in CODE_EXT or os.path.basename(lower) in MANIFESTS


def clean_query(prompt: str) -> str:
    prompt = re.sub(r"<!--.*?-->", " ", prompt, flags=re.S)
    prompt = re.sub(r"https?://\S+", " ", prompt)
    prompt = re.sub(
        r"```.*?```", lambda m: m.group(0) if len(m.group(0)) < 600 else " ", prompt, flags=re.S
    )
    return TEMPLATE_LINE.sub(" ", prompt)


def demote_docs(ranked: list[RankedFile], factor: float = DEMOTE_FACTOR) -> list[RankedFile]:
    rescored = [
        RankedFile(rf.source_file, rf.score if _is_code_file(rf.source_file) else rf.score * factor)
        for rf in ranked
    ]
    return sorted(rescored, key=lambda rf: -rf.score)


_clean_query = clean_query
_demote_docs = demote_docs


def _read_body_identifiers(repo_root: str, source_file: str) -> list[str]:
    path = safe_join(repo_root, source_file)
    if path is None or not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as f:
            text = f.read(BODY_MAX_BYTES).decode("utf-8", errors="ignore")
    except OSError:
        return []
    return _tokenize(" ".join(BODY_IDENT.findall(text)))


_IDENT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z][a-z]+|[a-z]+|[A-Z]+|[0-9]+")


def _stem(t: str) -> str:
    if len(t) <= 4 or t.endswith("ss"):
        return t
    if t.endswith("ies"):
        return t[:-3] + "y"
    if t.endswith("es"):
        return t[:-2]
    if t.endswith("us") or t.endswith("is"):
        return t
    if t.endswith("s"):
        return t[:-1]
    return t


def _tokenize(s: str) -> list[str]:
    toks: list[str] = []
    for word in re.split(r"[^A-Za-z0-9]+", s):
        if not word:
            continue
        for sub in (_IDENT_RE.findall(word) or [word]):
            t = sub.lower()
            if len(t) >= 2:
                toks.append(_stem(t))
    return toks


class TokenCounts(Counter):
    def count(self, token: str) -> int:
        return self[token]


class GraphIndex:
    _TYPE_WEIGHT = {"rationale": 3, "document": 2, "concept": 2, "code": 1}

    def __init__(
        self,
        graph_path: str,
        skip_patterns: list[str],
        relation_weights: dict[str, float] | None = None,
        graph: dict | None = None,
        repo_root: str | None = None,
        index_bodies: bool = True,
    ):
        if graph is None:
            with open(graph_path, encoding="utf-8") as f:
                graph = json.load(f)
        if not isinstance(graph, dict):
            graph = {}

        raw_nodes = graph.get("nodes")
        nodes = [n for n in raw_nodes if isinstance(n, dict)] if isinstance(raw_nodes, list) else []
        weights = merge_relation_weights(relation_weights)

        self.file_tokens: dict[str, TokenCounts] = defaultdict(TokenCounts)
        self.file_communities: dict[str, set[int]] = defaultdict(set)
        self.community_tokens: dict[int, set[str]] = defaultdict(set)
        self.file_neighbors: dict[str, dict[str, float]] = defaultdict(dict)

        id2file: dict[object, str] = {}
        for n in nodes:
            nid = n.get("id")
            sf = n.get("source_file", "")
            if (
                nid is not None and sf
                and not any(p in sf for p in skip_patterns)
                and _is_rankable(sf)
            ):
                id2file[nid] = sf

        links = graph.get("links")
        if links is None:
            links = graph.get("edges", [])
        if not isinstance(links, list):
            links = []
        for e in links:
            if not isinstance(e, dict):
                continue
            s = id2file.get(e.get("source"))
            t = id2file.get(e.get("target"))
            if s and t and s != t:
                w = weights.get(e.get("relation") or "", UNKNOWN_RELATION_WEIGHT)
                if w > self.file_neighbors[s].get(t, 0.0):
                    self.file_neighbors[s][t] = w
                    self.file_neighbors[t][s] = w

        for n in nodes:
            sf = n.get("source_file", "")
            label = n.get("norm_label") or n.get("label") or ""
            cid = n.get("community")
            tokens = _tokenize(label)

            if cid is not None:
                self.community_tokens[cid].update(tokens)

            if not sf or any(p in sf for p in skip_patterns) or not _is_rankable(sf):
                continue

            weight = self._TYPE_WEIGHT.get(n.get("file_type", "code"), 1)
            counts = self.file_tokens[sf]
            for t in tokens:
                counts[t] += weight
            if cid is not None:
                self.file_communities[sf].add(cid)

        for sf in list(self.file_tokens.keys()):
            stem_path = os.path.splitext(sf)[0]
            base_tokens = _tokenize(os.path.basename(stem_path))
            dir_tokens = _tokenize(os.path.dirname(stem_path))
            counts = self.file_tokens[sf]
            for t in base_tokens:
                counts[t] += 6
            for t in dir_tokens:
                counts[t] += 2

        if repo_root is not None and index_bodies:
            for sf in list(self.file_tokens.keys()):
                self.file_tokens[sf].update(_read_body_identifiers(repo_root, sf))

        self._N = len(self.file_tokens)
        self._doc_len: dict[str, int] = {sf: counts.total() for sf, counts in self.file_tokens.items()}
        self._avgdl = sum(self._doc_len.values()) / max(self._N, 1)
        self._df: dict[str, int] = defaultdict(int)
        for counts in self.file_tokens.values():
            for t in counts:
                self._df[t] += 1
        self._idf: dict[str, float] = {}

    def _idf_for(self, token: str) -> float:
        idf = self._idf.get(token)
        if idf is None:
            df = self._df[token]
            idf = math.log((self._N - df + 0.5) / (df + 0.5) + 1)
            self._idf[token] = idf
        return idf

    def _bm25(self, query_tokens: list[str], sf: str, k1: float, b: float) -> float:
        tf_counts = self.file_tokens.get(sf)
        if tf_counts is None:
            tf_counts = TokenCounts()
        dl = self._doc_len.get(sf, 0)
        score = 0.0
        for t in query_tokens:
            if not self._df.get(t):
                continue
            idf = self._idf_for(t)
            tf = tf_counts[t]
            tf_norm = (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / self._avgdl))
            score += idf * tf_norm
        return score

    def _community_boost(self, query_tokens: list[str], sf: str, boost_weight: float) -> float:
        qset = set(query_tokens)
        best = 0.0
        for cid in self.file_communities.get(sf, set()):
            ctokens = self.community_tokens[cid]
            overlap = len(qset & ctokens) / (len(qset) + 1)
            if overlap > best:
                best = overlap
        return best * boost_weight

    def rank(
        self,
        prompt: str,
        top_k: int,
        community_boost_weight: float,
        bm25_k1: float,
        bm25_b: float,
        keep_ratio: float = 0.3,
        edge_boost_weight: float = 0.4,
        recency: dict[str, float] | None = None,
        recency_boost_weight: float = 0.0,
        clean_query: bool = False,
        demote_docs: bool = False,
    ) -> list[RankedFile]:
        if clean_query:
            prompt = _clean_query(prompt)
        qtoks = _tokenize(prompt)
        if not qtoks:
            return []
        base = {
            sf: self._bm25(qtoks, sf, bm25_k1, bm25_b)
            + self._community_boost(qtoks, sf, community_boost_weight)
            for sf in self.file_tokens
        }
        if recency and recency_boost_weight > 0:
            base = {
                sf: sc * (1 + recency_boost_weight * recency.get(sf, 0.0))
                for sf, sc in base.items()
            }
        if edge_boost_weight > 0 and self.file_neighbors:
            scores = {
                sf: sc + edge_boost_weight * max(
                    (w * base.get(n, 0.0) for n, w in self.file_neighbors.get(sf, {}).items()),
                    default=0.0,
                )
                for sf, sc in base.items()
            }
        else:
            scores = base
        ranked = [RankedFile(source_file=sf, score=sc) for sf, sc in sorted(scores.items(), key=lambda x: -x[1])]
        if demote_docs:
            ranked = _demote_docs(ranked[:max(top_k, DEMOTE_POOL)])
        if not ranked or ranked[0].score <= 0:
            return []
        floor = ranked[0].score * keep_ratio
        return [rf for rf in ranked[:top_k] if rf.score > 0 and rf.score >= floor]


def load_index(
    graph_path: str,
    skip_patterns: list[str],
    relation_weights: dict[str, float] | None = None,
) -> GraphIndex:
    if not os.path.exists(graph_path):
        raise GraphNotFoundError(
            f"graph.json not found: {graph_path}\n"
            "Run Graphify on the repo first, or set [graph] path in config.toml"
        )
    return GraphIndex(graph_path, skip_patterns, relation_weights)


def query_files(
    prompt: str,
    index: GraphIndex,
    top_k: int,
    community_boost_weight: float = 2.0,
    bm25_k1: float = 1.5,
    bm25_b: float = 0.75,
    keep_ratio: float = 0.3,
    edge_boost_weight: float = 0.4,
    recency: dict[str, float] | None = None,
    recency_boost_weight: float = 0.0,
    clean_query: bool = False,
    demote_docs: bool = False,
) -> list[RankedFile]:
    return index.rank(
        prompt, top_k, community_boost_weight, bm25_k1, bm25_b, keep_ratio, edge_boost_weight,
        recency=recency, recency_boost_weight=recency_boost_weight,
        clean_query=clean_query, demote_docs=demote_docs,
    )
