"""Deterministic evals for prompt shape and citation context formatting.

Covers the answer-style prompt matrix (ANSWER_DEPTH x query_type), source
label fallbacks, reorder-for-context (lost-in-the-middle mitigation), and
1:1 citation numbering in build_context.
"""
import re

import pytest

from app.core import llm as llm_mod
from app.core.config import ANSWER_DEPTH
from app.core.llm import OllamaLLM, answer_style
from helpers import make_chunk


@pytest.mark.parametrize("depth", ["shorter", "default", "longer"])
@pytest.mark.parametrize("query_type", ["keyword", "factual", "conceptual", "multi_hop", None])
def test_answer_style_matrix(monkeypatch, depth, query_type):
    monkeypatch.setattr(llm_mod, "ANSWER_DEPTH", depth)
    system, reminder = answer_style(query_type)
    brief = (
        depth == "shorter"
        or (depth == "default" and query_type in ("keyword", "factual"))
        or (depth == "longer" and query_type == "keyword")
    )
    if brief:
        assert system == llm_mod.BRIEF_PROMPT
        if depth == "shorter":
            assert reminder == (
                "Keep the answer short: 2-4 sentences, no headings, every fact cited like [2]."
            )
        else:
            assert "focused lookup" in reminder
    else:
        assert system != llm_mod.BRIEF_PROMPT
        assert "patient tutor" in system
        assert llm_mod.DEPTH_LENGTH[depth] in system
        assert "Every sentence that states a fact" in reminder


def test_default_config_depth_is_valid():
    assert ANSWER_DEPTH in ("shorter", "default", "longer")


@pytest.mark.parametrize(
    "source, expected",
    [
        ({"filename": "f.pdf", "source_file": "/up/f.pdf"}, "f.pdf"),
        ({"source_file": "/up/a.txt"}, "/up/a.txt"),
        ({"filename": "only.txt"}, "only.txt"),
        ({}, "unknown"),
        (None, "unknown"),
        ("not a dict", "unknown"),
    ],
)
def test_source_label_fallbacks(source, expected):
    assert OllamaLLM.source_label(source) == expected


@pytest.mark.parametrize(
    "count, expected_ids",
    [
        (0, []),
        (1, [0]),
        (2, [0, 1]),
        (3, [0, 2, 1]),
        (4, [0, 2, 3, 1]),
        (5, [0, 2, 4, 3, 1]),
    ],
)
def test_reorder_for_context_frontloads_best_and_backloads_second(count, expected_ids):
    items = list(range(count))
    assert OllamaLLM.reorder_for_context(items) == expected_ids


def test_build_context_empty_corpus_message():
    llm = OllamaLLM()
    assert llm.build_context([]) == "No relevant documents were found."


@pytest.mark.parametrize("reorder", [False, True])
def test_build_context_numbers_citations_by_source_order(reorder):
    llm = OllamaLLM()
    results = [
        make_chunk(i, content=f"UNIQUE_{i}", source=f"file{i}.txt")
        for i in range(1, 6)
    ]
    ctx = llm.build_context(results, reorder=reorder)

    # Numbering is 1..n with no duplicates and matches the emitted source order
    # (the reorder only changes prompt placement, never the [n] labels).
    markers = re.findall(r"\[(\d+)\]", ctx)
    assert sorted(markers) == ["1", "2", "3", "4", "5"]
    for i in range(1, 6):
        block = f"[{i}] file{i}.txt\nUNIQUE_{i}"
        assert block in ctx

    if reorder:
        # Reordered placement: 1,3,5,4,2.
        order = [int(m) for m in re.findall(r"\[(\d+)\]", ctx)]
        assert order == [1, 3, 5, 4, 2]
    else:
        order = [int(m) for m in re.findall(r"\[(\d+)\]", ctx)]
        assert order == [1, 2, 3, 4, 5]
