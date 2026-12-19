"""Deterministic evals for the deep-research report graph.

Covers heuristic/LLM plan sanitization, stream cleanup (duplicate heading,
fenced markdown, preserved code blocks, fragmented tokens), global citation
dedup/numbering, context formatting, rerank gating, and full streamed output.
"""
import pytest

from app.core import research as research_mod
from app.core.config import AGENT_MAX_K, RESEARCH_MAX_SECTIONS
from app.core.research import ResearchGraph
from helpers import FakeLLM, collect_research, make_chunk


async def _aiter(items):
    for item in items:
        yield item


async def _clean(tokens, heading=None):
    return "".join(
        [chunk async for chunk in ResearchGraph._clean_stream(_aiter(tokens), heading=heading)]
    )


# ----------------------------------------------------------------------- plan

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query, expected_title",
    [
        ("What is dependency injection?", "What is dependency injection"),
        ("  Why does FAISS work?  ", "Why does FAISS work"),
        ("???", "Research Report"),
    ],
)
async def test_heuristic_plan_fallback(query, expected_title):
    graph = ResearchGraph(llm=None, retrieve_fn=lambda q, k: [])
    plan = await graph._plan(query)
    assert plan["title"] == expected_title
    assert plan["sections"] == [{"heading": "Findings", "query": query}]


@pytest.mark.asyncio
async def test_plan_llm_sanitizes_sections_and_title():
    raw = {
        "title": "T" * 200,
        "sections": [
            {"heading": "One", "query": "q1"},
            "not a dict",
            {"heading": "", "query": "q?"},
            {"heading": "Two", "query": ""},
            {"heading": "Three", "query": None},
            {"heading": "Four", "query": "q4"},
            {"heading": "Five", "query": "q5"},
            {"heading": "Six", "query": "q6"},
            {"heading": "Seven", "query": "q7"},
            {"heading": "Eight", "query": "q8"},
            {"heading": "Nine", "query": "q9"},
        ],
    }
    fake = FakeLLM(json_queue=[raw])
    graph = ResearchGraph(llm=fake, retrieve_fn=lambda q, k: [])
    plan = await graph._plan("question")

    assert plan["title"] == "T" * 160
    assert len(plan["sections"]) == RESEARCH_MAX_SECTIONS
    assert plan["sections"][0] == {"heading": "One", "query": "q1"}
    # Empty/null query falls back to the heading.
    assert plan["sections"][1] == {"heading": "Two", "query": "Two"}
    assert plan["sections"][2] == {"heading": "Three", "query": "Three"}
    assert fake.json_calls[0]["max_tokens"] == 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        None,
        "not a dict",
        {"title": "Ignored", "sections": []},
        {"title": "Ignored", "sections": [{"heading": "", "query": "x"}, "bad", {}]},
        {"title": "Ignored", "sections": "not a list"},
    ],
)
async def test_plan_invalid_llm_output_falls_back(raw):
    graph = ResearchGraph(llm=FakeLLM(json_queue=[raw]), retrieve_fn=lambda q, k: [])
    plan = await graph._plan("What is X?")
    assert plan == {
        "title": "What is X",
        "sections": [{"heading": "Findings", "query": "What is X?"}],
    }


# --------------------------------------------------------------- clean stream

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tokens, heading, expected",
    [
        (["Findings\n", "Body line.\n"], "Findings", "Body line.\n"),
        (["# Findings\n", "Body line.\n"], "Findings", "Body line.\n"),
        (["Findings:\n", "Body line.\n"], "Findings", "Body line.\n"),
        (
            ["```markdown\n", "Findings\n", "Real text.\n", "```\n"],
            "Findings",
            "Real text.\n",
        ),
        (
            ["```md\n", "Real text.\n", "```\n"],
            None,
            "Real text.\n",
        ),
        (
            ["```python\n", "x = 1\n", "```\n"],
            None,
            "```python\nx = 1\n```\n",
        ),
        (["\n", "  \n", "Body line.\n"], None, "Body line.\n"),
        (["Hel", "lo\nWo", "rld\n"], None, "Hello\nWorld\n"),
        (["one", " two", " three"], None, "one two three"),
        (["## Other\n", "Body\n"], "Findings", "## Other\nBody\n"),
        ([], "Findings", ""),
        (["Only line"], "Findings", "Only line"),
    ],
)
async def test_clean_stream_variants(tokens, heading, expected):
    assert await _clean(tokens, heading) == expected


# --------------------------------------------------------------- context/rerank

def test_context_for_formats_global_citations():
    evidence = [
        {"cite": 2, "content": "Alpha", "source": {"source_file": "a.txt"}},
        {"cite": 5, "content": "Beta", "source": {"filename": "b.pdf"}},
    ]
    ctx = ResearchGraph._context_for(evidence)
    assert ctx == "[2] a.txt\nAlpha\n\n[5] b.pdf\nBeta"
    assert ResearchGraph._context_for([]) == "No relevant context was found."


@pytest.mark.asyncio
async def test_research_retrieve_applies_rerank_and_k_cut(monkeypatch):
    rerank_calls = []

    def fake_rerank(query, candidates):
        rerank_calls.append((query, [c["id"] for c in candidates]))
        return [
            {**c, "rerank_score": float(3 - i)}
            for i, c in enumerate(reversed(candidates))
        ]

    monkeypatch.setattr(research_mod.reranker, "rerank", fake_rerank)
    mapping = {"q": [make_chunk(1, 0.5), make_chunk(2, 0.4), make_chunk(3, 0.3)]}
    graph = ResearchGraph(llm=None, retrieve_fn=lambda q, k: mapping[q])

    out = await graph._retrieve("q", 2, use_rerank=True)
    assert rerank_calls == [("q", [1, 2, 3])]
    assert [c["id"] for c in out] == [3, 2]
    assert [c["rerank_score"] for c in out] == [3.0, 2.0]

    rerank_calls.clear()
    out = await graph._retrieve("q", 2, use_rerank=False)
    assert rerank_calls == []
    assert [c["id"] for c in out] == [1, 2]


@pytest.mark.asyncio
async def test_research_retrieve_skips_rerank_on_empty_candidates(monkeypatch):
    def fail_rerank(query, candidates):
        raise AssertionError("rerank must not run without candidates")

    monkeypatch.setattr(research_mod.reranker, "rerank", fail_rerank)
    graph = ResearchGraph(llm=None, retrieve_fn=lambda q, k: [])
    assert await graph._retrieve("q", 5, use_rerank=True) == []


# ------------------------------------------------------------------ full run

@pytest.mark.asyncio
async def test_research_run_streams_sections_sources_and_citations(monkeypatch):
    monkeypatch.setattr(research_mod.reranker, "is_available", lambda: False)
    mapping = {
        "section a query": [make_chunk(1, 0.9, source="a.txt"), make_chunk(2, 0.8, source="b.txt")],
        "section b query": [make_chunk(2, 0.7, source="b.txt"), make_chunk(3, 0.6, source="c.txt")],
    }
    calls = []

    def retrieve(query, k):
        calls.append((query, k))
        return mapping[query]

    fake = FakeLLM(
        json_queue=[
            {
                "title": "Report Title",
                "sections": [
                    {"heading": "Section A", "query": "section a query"},
                    {"heading": "Section B", "query": "section b query"},
                ],
            }
        ],
        streams=[
            ["Section A body [1][2]\n"],
            ["Section B body [2][3]\n"],
            ["Conclusion body [2]\n"],
        ],
    )
    graph = ResearchGraph(llm=fake, retrieve_fn=retrieve)
    events = await collect_research(graph, "What is X?")

    traces = [payload for kind, payload in events if kind == "trace"]
    sources_events = [payload for kind, payload in events if kind == "sources"]
    text = "".join(payload for kind, payload in events if kind == "delta")

    assert [t["stage"] for t in traces] == [
        "plan",
        "research",
        "research",
        "write",
        "write",
        "done",
    ]
    assert len(sources_events) == 1
    sources = sources_events[0]
    assert [s["id"] for s in sources] == [1, 2, 3]
    assert set(sources[0]) == {"id", "content", "score", "rerank_score", "source"}
    assert calls == [("section a query", AGENT_MAX_K), ("section b query", AGENT_MAX_K)]

    # Section B reuses chunk 2 with its global citation number (2), not a new one.
    assert "## Section A" in text
    assert "[1] a.txt" in fake.stream_calls[0]["user"]
    assert "[2] b.txt" in fake.stream_calls[0]["user"]
    assert "[2] b.txt" in fake.stream_calls[1]["user"]
    assert "[3] c.txt" in fake.stream_calls[1]["user"]
    assert "Section A body [1][2]" in text
    assert "Section B body [2][3]" in text
    assert "Conclusion body [2]" in text
    assert text.startswith("# Report Title\n\n")
    assert "## Conclusion" in text
    assert "## Sources" in text
    assert "1. a.txt" in text and "2. b.txt" in text and "3. c.txt" in text


@pytest.mark.asyncio
async def test_research_run_without_llm_emits_fallback_note_and_sources(monkeypatch):
    monkeypatch.setattr(research_mod.reranker, "is_available", lambda: False)
    graph = ResearchGraph(
        llm=None,
        retrieve_fn=lambda q, k: [make_chunk(7, 0.9, source="doc.md")],
    )
    events = await collect_research(graph, "Why does X happen?")

    traces = [payload for kind, payload in events if kind == "trace"]
    sources = [payload for kind, payload in events if kind == "sources"]
    text = "".join(payload for kind, payload in events if kind == "delta")

    assert [t["stage"] for t in traces] == ["plan", "research", "write", "done"]
    assert len(sources) == 1 and sources[0][0]["id"] == 7
    assert "# Why does X happen" in text
    assert "## Findings" in text
    assert "_The local LLM is unavailable, so this section could not be written._" in text
    assert "## Sources" in text
    assert "1. doc.md" in text


@pytest.mark.asyncio
async def test_research_run_rerank_reorders_sources(monkeypatch):
    monkeypatch.setattr(research_mod.reranker, "is_available", lambda: True)

    def fake_rerank(query, candidates):
        return [
            {**c, "rerank_score": 10.0 - c["id"]}
            for c in sorted(candidates, key=lambda c: c["id"], reverse=True)
        ]

    monkeypatch.setattr(research_mod.reranker, "rerank", fake_rerank)
    mapping = {"q": [make_chunk(1, 0.9), make_chunk(2, 0.8)]}
    fake = FakeLLM(
        json_queue=[
            {
                "title": "T",
                "sections": [{"heading": "H", "query": "q"}],
            }
        ],
        streams=[["body\n"], ["conclusion\n"]],
    )
    graph = ResearchGraph(llm=fake, retrieve_fn=lambda q, k: mapping[q])
    events = await collect_research(graph, "q")
    sources = [payload for kind, payload in events if kind == "sources"][0]
    assert [s["id"] for s in sources] == [2, 1]
    assert [s["rerank_score"] for s in sources] == [8.0, 9.0]
