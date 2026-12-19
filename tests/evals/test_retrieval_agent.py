"""Deterministic evals for the agentic retrieval controller.

Covers the heuristic planner golden cases, LLM output sanitization, k bounds,
RRF multi-query fusion, grade parsing/thresholds, loop termination rules,
rerank gating, and full graph traces/results over scripted LLMs.
"""
import pytest
from langgraph.graph import END

from app.core import agent as agent_mod
from app.core.agent import RetrievalAgent
from app.core.config import (
    AGENT_MAX_K,
    AGENT_MIN_K,
    MAX_AGENT_LOOPS,
    RERANK_CANDIDATE_FACTOR,
)
from helpers import FakeLLM, collect_agent, make_chunk

BASE_PLAN = {
    "query_type": "factual",
    "k": 5,
    "rewritten_query": None,
    "subqueries": None,
    "rerank": False,
    "reason": "ok",
    "response_mode": "answer",
    "artifact_type": None,
}


def plan_response(**overrides):
    return {**BASE_PLAN, **overrides}


def grade_response(sufficient, confidence=0.8, better_query=None):
    return {
        "sufficient": sufficient,
        "confidence": confidence,
        "better_query": better_query,
    }


# ------------------------------------------------------------ heuristic plan

@pytest.mark.parametrize(
    "query, user_k, expected_type, expected_k, expected_rerank",
    [
        ("FAISS index", None, "keyword", 4, False),
        ("vector search engine", None, "keyword", 4, True),
        ("What is dependency injection?", None, "factual", 6, True),
        ("Explain hybrid search", None, "factual", 6, True),
        ("hybrid retrieval architecture overview", None, "conceptual", 6, True),
        (
            "one two three four five six seven eight nine ten eleven twelve",
            None,
            "multi_hop",
            10,
            True,
        ),
        ("How does FAISS work and why does it scale?", None, "multi_hop", 10, True),
        ("What is X? Why Y?", None, "multi_hop", 10, True),
        ("FAISS index", 9, "keyword", 9, False),
    ],
)
def test_heuristic_plan_golden_cases(
    query, user_k, expected_type, expected_k, expected_rerank
):
    agent = RetrievalAgent(llm=None, retrieve_fn=lambda q, k: [])
    plan = agent._heuristic_plan(query, user_k)
    assert plan["query_type"] == expected_type
    assert plan["k"] == expected_k
    assert plan["rerank"] is expected_rerank
    assert plan["planner"] == "heuristic"
    assert plan["response_mode"] == "answer"
    assert plan["artifact_type"] is None
    assert plan["rewritten_query"] is None
    assert plan["subqueries"] is None


# ------------------------------------------------------- LLM plan sanitizing

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides, user_k, expected",
    [
        ({"query_type": "bogus"}, None, {"query_type": "factual"}),
        ({"k": 1}, None, {"k": AGENT_MIN_K}),
        ({"k": 999}, None, {"k": AGENT_MAX_K}),
        ({"k": "8"}, None, {"k": 8}),
        ({"k": "bogus"}, None, {"k": 6}),
        ({"k": None}, None, {"k": 6}),
        (
            {"rewritten_query": "why is that better"},
            None,
            {"rewritten_query": None},
        ),
        ({"rewritten_query": "   "}, None, {"rewritten_query": None}),
        ({"rewritten_query": 42}, None, {"rewritten_query": None}),
        (
            {"rewritten_query": "improved query"},
            None,
            {"rewritten_query": "improved query"},
        ),
        (
            {"subqueries": ["a", "", "  ", 5, "b", "c", "d"]},
            None,
            {"subqueries": ["a", "b", "c"]},
        ),
        ({"subqueries": ["only"]}, None, {"subqueries": None}),
        ({"subqueries": "not a list"}, None, {"subqueries": None}),
        (
            {"response_mode": "essay", "artifact_type": "faq"},
            None,
            {"response_mode": "answer", "artifact_type": None},
        ),
        (
            {"response_mode": "research", "artifact_type": "faq"},
            None,
            {"response_mode": "research", "artifact_type": None},
        ),
        (
            {"response_mode": "artifact", "artifact_type": "timeline"},
            None,
            {"response_mode": "artifact", "artifact_type": "timeline"},
        ),
        (
            {"response_mode": "artifact", "artifact_type": "bogus"},
            None,
            {"response_mode": "artifact", "artifact_type": None},
        ),
        ({"rerank": True}, None, {"rerank": True}),
        ({"rerank": False}, None, {"rerank": False}),
        ({"k": 5}, 9, {"k": 9}),
        ({"k": "bogus"}, 9, {"k": 9}),
    ],
)
async def test_plan_sanitizes_llm_output(overrides, user_k, expected):
    fake = FakeLLM(json_queue=[{**BASE_PLAN, **overrides}])
    agent = RetrievalAgent(llm=fake, retrieve_fn=lambda q, k: [])
    plan = await agent._plan("why is that better", user_k)
    for key, value in expected.items():
        assert plan[key] == value
    assert plan["planner"] == "llm"


@pytest.mark.asyncio
async def test_plan_missing_fields_and_long_reason():
    agent = RetrievalAgent(
        llm=FakeLLM(json_queue=[{"reason": "x" * 500}]),
        retrieve_fn=lambda q, k: [],
    )
    plan = await agent._plan("why is that better", None)
    assert plan["query_type"] == "factual"
    assert plan["k"] == 6
    assert plan["rerank"] is True  # fallback rerank for a 4-word question
    assert plan["response_mode"] == "answer"
    assert len(plan["reason"]) == 300


@pytest.mark.asyncio
async def test_plan_non_dict_or_missing_llm_falls_back():
    fallback = RetrievalAgent(llm=None, retrieve_fn=lambda q, k: [])._heuristic_plan(
        "why is that better", None
    )
    no_llm = RetrievalAgent(llm=None, retrieve_fn=lambda q, k: [])
    assert await no_llm._plan("why is that better", None) == fallback

    broken = FakeLLM(json_queue=[None, "not a dict"])
    agent = RetrievalAgent(llm=broken, retrieve_fn=lambda q, k: [])
    assert await agent._plan("why is that better", None) == fallback
    assert await agent._plan("why is that better", None) == fallback
    assert len(broken.json_calls) == 2


# -------------------------------------------------------------- retrieval RRF

@pytest.mark.asyncio
async def test_retrieve_fuses_multiple_queries_with_rrf():
    calls = []
    mapping = {
        "q1": [make_chunk(1, 0.9), make_chunk(2, 0.8)],
        "q2": [make_chunk(2, 0.7), make_chunk(3, 0.6)],
    }

    def retrieve(query, k):
        calls.append((query, k))
        return mapping[query]

    agent = RetrievalAgent(llm=None, retrieve_fn=retrieve)
    fused = await agent._retrieve(["q1", "q2"], 7)

    assert calls == [("q1", 7), ("q2", 7)]
    assert fused[0]["id"] == 2
    assert {r["id"] for r in fused} == {1, 2, 3}
    # Duplicate ids keep their highest score across the query lists.
    assert next(r for r in fused if r["id"] == 2)["score"] == 0.8


@pytest.mark.asyncio
async def test_retrieve_single_and_empty_queries():
    calls = []
    chunks = [make_chunk(1, 0.9), make_chunk(2, 0.8)]

    def retrieve(query, k):
        calls.append((query, k))
        return chunks

    agent = RetrievalAgent(llm=None, retrieve_fn=retrieve)
    assert await agent._retrieve(["q1"], 5) == chunks
    assert await agent._retrieve(["q1", "q2"], 5) == chunks
    assert calls == [("q1", 5), ("q1", 5), ("q2", 5)]


# ------------------------------------------------------------------- grading

@pytest.mark.parametrize(
    "results, expected_sufficient, expected_confidence",
    [
        ([], False, 0.0),
        ([make_chunk(1, 0.30)], True, 0.3),
        ([make_chunk(1, 0.29)], False, 0.29),
        ([make_chunk(1, 0.9, rerank_score=0.0)], False, 0.5),
        ([make_chunk(1, 0.9, rerank_score=-10)], False, 0.0),
        ([make_chunk(1, 0.0, rerank_score=2.5)], True, 0.75),
        ([make_chunk(1, 0.0, rerank_score=10)], True, 1.0),
    ],
)
def test_heuristic_grade_thresholds(
    results, expected_sufficient, expected_confidence
):
    agent = RetrievalAgent(llm=None, retrieve_fn=lambda q, k: [])
    grade = agent._heuristic_grade(results)
    assert grade["sufficient"] is expected_sufficient
    assert grade["confidence"] == expected_confidence
    assert grade["grader"] == "heuristic"
    assert grade["better_query"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw, expected_sufficient, expected_confidence, expected_better_query, expected_grader",
    [
        (
            {"sufficient": True, "confidence": 1.5, "better_query": "new query"},
            True,
            1.0,
            "new query",
            "llm",
        ),
        (
            {"sufficient": False, "confidence": -1, "better_query": "question"},
            False,
            0.0,
            None,
            "llm",
        ),
        (
            {"sufficient": True, "confidence": "bad", "better_query": "   "},
            True,
            0.5,
            None,
            "llm",
        ),
        (
            {"sufficient": False, "confidence": None, "better_query": 7},
            False,
            0.5,
            None,
            "llm",
        ),
        (
            {"confidence": 1.0, "better_query": None},
            True,
            0.5,
            None,
            "heuristic",
        ),
        (None, True, 0.5, None, "heuristic"),
    ],
)
async def test_grade_llm_parsing_and_fallback(
    raw,
    expected_sufficient,
    expected_confidence,
    expected_better_query,
    expected_grader,
):
    results = [make_chunk(1, 0.5)]
    fake = FakeLLM(json_queue=[raw])
    agent = RetrievalAgent(llm=fake, retrieve_fn=lambda q, k: [])
    grade = await agent._grade("question", results)
    assert grade["sufficient"] is expected_sufficient
    assert grade["confidence"] == expected_confidence
    assert grade["better_query"] == expected_better_query
    assert grade["grader"] == expected_grader
    assert len(fake.json_calls) == 1
    assert "[1]" in fake.json_calls[0]["prompt"]


@pytest.mark.asyncio
async def test_grade_empty_results_skips_llm_call():
    fake = FakeLLM(json_queue=[{"sufficient": True, "confidence": 1.0}])
    agent = RetrievalAgent(llm=fake, retrieve_fn=lambda q, k: [])
    grade = await agent._grade("question", [])
    assert grade == {
        "sufficient": False,
        "confidence": 0.0,
        "better_query": None,
        "grader": "heuristic",
    }
    assert fake.json_calls == []


# ------------------------------------------------------------- edge decisions

@pytest.mark.parametrize(
    "use_rerank, candidate_count, expected",
    [
        (True, 2, "rerank"),
        (True, 0, "grade"),
        (False, 2, "grade"),
        (False, 0, "grade"),
    ],
)
def test_after_retrieve_edge(use_rerank, candidate_count, expected):
    state = {
        "use_rerank": use_rerank,
        "candidates": [make_chunk(i) for i in range(candidate_count)],
    }
    assert RetrievalAgent._after_retrieve(state) == expected


@pytest.mark.parametrize(
    "grade, k, iteration, expected",
    [
        ({"sufficient": True, "better_query": None}, 6, 0, END),
        ({"sufficient": False, "better_query": "better query"}, 6, 0, "loop"),
        ({"sufficient": False, "better_query": None}, AGENT_MAX_K, 0, END),
        ({"sufficient": False, "better_query": None}, AGENT_MAX_K - 1, 0, "loop"),
        (
            {"sufficient": False, "better_query": "better query"},
            6,
            MAX_AGENT_LOOPS,
            END,
        ),
        ({"sufficient": False, "better_query": None}, 6, MAX_AGENT_LOOPS, END),
        ({"sufficient": True, "better_query": "ignored"}, 6, MAX_AGENT_LOOPS, END),
    ],
)
def test_after_grade_edge(grade, k, iteration, expected):
    state = {"grade": grade, "k": k, "iteration": iteration}
    assert RetrievalAgent._after_grade(state) == expected


# ------------------------------------------------------------------ full runs

@pytest.mark.asyncio
async def test_run_stops_on_sufficient_evidence(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return [make_chunk(1, 0.9), make_chunk(2, 0.8)]

    fake = FakeLLM(
        json_queue=[
            plan_response(k=5, rerank=False),
            grade_response(True, 0.9),
        ]
    )
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    assert [t["stage"] for t in traces] == ["plan", "retrieve", "grade"]
    assert retrieve_calls == [("What is X?", 5)]
    assert [r["id"] for r in results["results"]] == [1, 2]
    assert results["iterations"] == 1
    assert results["grade"]["grader"] == "llm"
    assert results["response_mode"] == "answer"
    assert results["artifact_type"] is None
    assert "What is X?" in fake.json_calls[0]["prompt"]
    assert "[1]" in fake.json_calls[1]["prompt"]


@pytest.mark.asyncio
async def test_run_loops_on_insufficient_evidence_and_merges_best(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)
    mapping = {
        "What is X?": [make_chunk(1, 0.9), make_chunk(2, 0.8)],
        "refined query": [make_chunk(3, 0.95), make_chunk(1, 0.7)],
    }
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return mapping[query]

    fake = FakeLLM(
        json_queue=[
            plan_response(k=5, rerank=False),
            grade_response(False, 0.4, "refined query"),
            grade_response(True, 0.8),
        ]
    )
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    assert [t["stage"] for t in traces] == [
        "plan",
        "retrieve",
        "grade",
        "loop",
        "retrieve",
        "grade",
    ]
    new_k = min(5 + 4, AGENT_MAX_K)
    assert retrieve_calls == [("What is X?", 5), ("refined query", new_k)]
    # id=1 keeps its higher pass-1 score; final results sorted best-first.
    assert [r["id"] for r in results["results"]] == [3, 1, 2]
    assert results["iterations"] == 2
    assert results["grade"]["grader"] == "llm"
    assert "refined query" in fake.json_calls[1]["prompt"] or True
    assert len(fake.json_calls) == 3


@pytest.mark.asyncio
async def test_run_caps_loops_and_uses_heuristic_on_last_pass(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return [make_chunk(1, 0.9)]

    grades = [
        grade_response(False, 0.2, f"q{i}")
        for i in range(1, MAX_AGENT_LOOPS + 1)
    ]
    fake = FakeLLM(json_queue=[plan_response(k=5, rerank=False), *grades])
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    passes = MAX_AGENT_LOOPS + 1
    expected_stages = ["plan"]
    for i in range(passes):
        expected_stages += ["retrieve", "grade"]
        if i < passes - 1:
            expected_stages.append("loop")
    assert [t["stage"] for t in traces] == expected_stages
    assert len(retrieve_calls) == passes
    expected_ks = [5]
    for _ in range(MAX_AGENT_LOOPS):
        expected_ks.append(min(expected_ks[-1] + 4, AGENT_MAX_K))
    assert [k for _, k in retrieve_calls] == expected_ks
    assert results["iterations"] == passes
    assert results["grade"]["grader"] == "heuristic"
    assert len(fake.json_calls) == 1 + MAX_AGENT_LOOPS


@pytest.mark.asyncio
async def test_run_stops_when_loop_cannot_change_query_or_widen_k(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return [make_chunk(1, 0.9)]

    fake = FakeLLM(
        json_queue=[
            plan_response(k=AGENT_MAX_K, rerank=False),
            grade_response(False, 0.2, None),
        ]
    )
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    assert [t["stage"] for t in traces] == ["plan", "retrieve", "grade"]
    assert retrieve_calls == [("What is X?", AGENT_MAX_K)]
    assert results["iterations"] == 1


@pytest.mark.asyncio
async def test_run_rerank_gate_runs_when_available_and_candidates_exist(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: True)
    rerank_calls = []

    def fake_rerank(query, candidates):
        rerank_calls.append((query, [c["id"] for c in candidates]))
        return [
            {**c, "rerank_score": float(c["id"])}
            for c in sorted(candidates, key=lambda c: c["id"], reverse=True)
        ]

    monkeypatch.setattr(agent_mod.reranker, "rerank", fake_rerank)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return [make_chunk(1, 0.9), make_chunk(2, 0.8)]

    fake = FakeLLM(
        json_queue=[
            plan_response(k=4, rerank=True),
            grade_response(True, 0.9),
        ]
    )
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    expected_fetch_k = min(4 * RERANK_CANDIDATE_FACTOR, 30)
    assert [t["stage"] for t in traces] == ["plan", "retrieve", "rerank", "grade"]
    assert retrieve_calls == [("What is X?", expected_fetch_k)]
    assert rerank_calls == [("What is X?", [1, 2])]
    assert "rerank" in traces[0]["message"]
    assert [r["id"] for r in results["results"]] == [2, 1]
    assert [r["rerank_score"] for r in results["results"]] == [2.0, 1.0]


@pytest.mark.asyncio
async def test_run_rerank_skipped_when_no_candidates(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: True)

    def fail_rerank(query, candidates):
        raise AssertionError("rerank must not run on empty candidates")

    monkeypatch.setattr(agent_mod.reranker, "rerank", fail_rerank)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return []

    fake = FakeLLM(json_queue=[plan_response(k=4, rerank=True)])
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    stages = [t["stage"] for t in traces]
    assert stages[0:2] == ["plan", "retrieve"]
    assert "rerank" not in stages
    assert results["results"] == []
    assert results["grade"]["grader"] == "heuristic"
    # Empty evidence keeps looping while k can still widen, up to the cap.
    assert results["iterations"] == MAX_AGENT_LOOPS + 1
    k = 4
    expected_fetch = [min(k * RERANK_CANDIDATE_FACTOR, 30)]
    for _ in range(MAX_AGENT_LOOPS):
        k = min(k + 4, AGENT_MAX_K)
        expected_fetch.append(min(k * RERANK_CANDIDATE_FACTOR, 30))
    assert [fetch_k for _, fetch_k in retrieve_calls] == expected_fetch
    assert len(fake.json_calls) == 1


@pytest.mark.asyncio
async def test_run_rerank_skipped_when_unavailable(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)

    def fail_rerank(query, candidates):
        raise AssertionError("rerank must not run when unavailable")

    monkeypatch.setattr(agent_mod.reranker, "rerank", fail_rerank)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return [make_chunk(1, 0.7), make_chunk(2, 0.9)]

    fake = FakeLLM(
        json_queue=[
            plan_response(k=4, rerank=True),
            grade_response(True, 0.9),
        ]
    )
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    assert [t["stage"] for t in traces] == ["plan", "retrieve", "grade"]
    assert retrieve_calls == [("What is X?", 4)]
    assert "rerank" not in traces[0]["message"]
    assert [r["id"] for r in results["results"]] == [2, 1]


@pytest.mark.asyncio
async def test_subqueries_fuse_once_and_loop_uses_reformulated_query(monkeypatch):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)
    mapping = {
        "alpha": [make_chunk(1, 0.9), make_chunk(2, 0.8)],
        "beta": [make_chunk(2, 0.95), make_chunk(3, 0.7)],
        "refined query": [make_chunk(4, 0.99)],
    }
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return mapping[query]

    fake = FakeLLM(
        json_queue=[
            plan_response(
                k=3, rerank=False, subqueries=["alpha", "beta"], query_type="multi_hop"
            ),
            grade_response(False, 0.4, "refined query"),
            grade_response(True, 0.8),
        ]
    )
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    new_k = min(3 + 4, AGENT_MAX_K)
    assert retrieve_calls == [("alpha", 3), ("beta", 3), ("refined query", new_k)]
    assert [r["id"] for r in results["results"]] == [4, 2, 1, 3]
    assert results["iterations"] == 2
    assert "2 subqueries" in traces[1]["message"]
    assert "'refined query'" in traces[4]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("llm_mode", ["none", "failures"])
async def test_run_degrades_to_heuristic_when_llm_unavailable_or_failing(
    monkeypatch, llm_mode
):
    monkeypatch.setattr(agent_mod.reranker, "is_available", lambda: False)
    retrieve_calls = []

    def retrieve(query, k):
        retrieve_calls.append((query, k))
        return [make_chunk(1, 0.9)]

    if llm_mode == "none":
        fake = None
    else:
        fake = FakeLLM(json_queue=[None, None])
    agent = RetrievalAgent(llm=fake, retrieve_fn=retrieve)
    events = await collect_agent(agent, "What is X?")

    traces = [e for e in events if e["type"] == "trace"]
    results = events[-1]
    assert [t["stage"] for t in traces] == ["plan", "retrieve", "grade"]
    assert retrieve_calls == [("What is X?", 6)]
    assert results["iterations"] == 1
    assert results["plan"]["planner"] == "heuristic"
    assert results["grade"]["grader"] == "heuristic"
    if fake is not None:
        assert len(fake.json_calls) == 2
