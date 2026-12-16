"""Rank tools for a plan step by embedding similarity.

Plain Python (no numpy, no model, no Windows imports), so it runs and can be
unit-tested anywhere. ~50 vectors of 384 floats per step is negligible next to
an LLM call.
prompt_builder supplies the embeddings.

A tool is scored by its best match among several "views": its one-line
description plus, optionally, a few example step phrasings. One description
can't cover every way a step gets worded ("Navigate to User Desktop" never
matched "Change the working directory..."), while a handful of example
phrasings meets the step wording halfway. This is the query-side augmentation
idea from Re-Invoke (EMNLP Findings 2024) and the per-route utterances in
Semantic Router, reduced to max-similarity over a few hand-written examples.
Tools without examples are scored exactly as before (description only).
"""
from __future__ import annotations

import math
from typing import Collection, Dict, List, Optional, Sequence, Union


def _cos(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return float(dot / (na * nb + 1e-9))


def score_tools(
    query_emb: Sequence[float],
    desc_embs: Dict[str, Sequence[float]],
    example_embs: Optional[Dict[str, List[Sequence[float]]]] = None,
) -> Dict[str, float]:
    """Best cosine similarity per tool over its description and its examples."""
    q = [float(x) for x in query_emb]
    scores: Dict[str, float] = {}
    for name, emb in desc_embs.items():
        best = _cos(q, emb)
        for ex in (example_embs or {}).get(name, []):
            best = max(best, _cos(q, ex))
        scores[name] = best
    return scores


def rank_tools(scores: Dict[str, float], anchor: Optional[str], top_k: int,
               exclude: Collection[str] = ()) -> List[str]:
    """Top-k tool names by score, with the domain anchor (if any) forced first.

    Tools in exclude (switched off by policy, 1a.2) never appear, not even as
    the anchor.
    """
    if exclude:
        scores = {n: s for n, s in scores.items() if n not in exclude}
        if anchor in exclude:
            anchor = None
    # Same ordering as before this module existed (stable on ties).
    ranked = sorted(scores, key=scores.get, reverse=True)[:top_k]
    if anchor:
        if anchor in ranked:
            ranked = [anchor] + [t for t in ranked if t != anchor]
        else:
            ranked = [anchor] + ranked[:top_k - 1]
    return ranked


def resolve_anchor(anchor: Union[None, str, Sequence[str]], preferred: Optional[str] = None,
                   scores: Optional[Dict[str, float]] = None) -> Optional[str]:
    """The one tool to force first on a domain's menu.

    A domain anchor is usually one tool name, returned unchanged. It can also be
    a group (the file domain's create_folder / create_file): then the tool the
    step's own words ask for goes first, else the member that scores best for
    this step (ties keep the group's order), else the first member.
    """
    if not isinstance(anchor, (tuple, list)):
        return anchor
    if not anchor:
        return None
    if preferred in anchor:
        return preferred
    if scores:
        return max(anchor, key=lambda n: scores.get(n, float("-inf")))
    return anchor[0]
