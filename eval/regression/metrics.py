import inspect
import re

KS = (5, 10, 20)
_WORKSPACE_PREFIX = re.compile(r"^/workspace/[^/]+/")
_DOT_SLASH = re.compile(r"^(\./)+")


def norm(path):
    return _DOT_SLASH.sub("", _WORKSPACE_PREFIX.sub("", str(path).replace("\\", "/")))


def coverage(predicted, gold):
    gold_set = {norm(g) for g in gold}
    if not gold_set:
        raise ValueError("gold file set is empty")
    return len({norm(p) for p in predicted} & gold_set) / len(gold_set)


def coverage_at(predicted, gold, ks=KS):
    files = list(predicted)
    return {str(k): coverage(files[:k], gold) for k in ks}


def accepted_kwargs(func, kwargs):
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return dict(kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    allowed = {name for name, p in params.items()
               if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)}
    return {k: v for k, v in kwargs.items() if k in allowed}


def mean(values):
    values = list(values)
    return sum(values) / len(values) if values else float("nan")
