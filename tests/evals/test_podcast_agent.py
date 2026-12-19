"""Deterministic evals for the two-host podcast graph.

Covers context assembly (ordering, source scoping, length cap), outline/script
LLM output sanitization, error short-circuits, TTS failure/empty-clip handling,
progress monotonicity, and the generate_podcast sidecar/job contract.
"""
import json

import numpy as np
import pytest

from app.core import database
from app.core import podcast as podcast_mod
from app.core.podcast import (
    MAX_CONTEXT_CHARS,
    MAX_TALKING_POINTS,
    PodcastGraph,
    generate_podcast,
    list_episodes,
)
from helpers import FakeLLM


def _meta(source_file, chunk_index):
    return json.dumps({"source_file": source_file, "chunk_index": chunk_index})


def _patch_tts(monkeypatch, *, available=True, samples=None):
    """Fake Kokoro/playback layer; returns the list of synthesize calls."""
    monkeypatch.setattr(podcast_mod.tts, "is_available", lambda: available)
    monkeypatch.setattr(podcast_mod.tts, "SAMPLE_RATE", 100)
    monkeypatch.setattr(podcast_mod.tts, "VOICE_A", "af_a")
    monkeypatch.setattr(podcast_mod.tts, "VOICE_B", "af_b")
    calls = []

    def synthesize(text, voice):
        calls.append((text, voice))
        if samples is not None:
            return samples(text, voice) if callable(samples) else samples
        return np.ones(10, dtype=np.float32) * 0.1

    monkeypatch.setattr(podcast_mod.tts, "synthesize", synthesize)
    return calls


async def _run_graph(
    monkeypatch,
    tmp_path,
    *,
    context="Source material about volcanoes.",
    llm=None,
    tts_available=True,
    samples=None,
    job_id="job-1",
):
    monkeypatch.setattr(
        podcast_mod, "_assemble_context", lambda db_path, files: context
    )
    calls = _patch_tts(monkeypatch, available=tts_available, samples=samples)
    graph = PodcastGraph(llm=llm)
    progress = []
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(exist_ok=True)
    state = await graph.run(
        job_id,
        "unused.db",
        audio_dir,
        ["a.txt"],
        "Volcano Notebook",
        progress.append,
    )
    return state, progress, calls, audio_dir


# ---------------------------------------------------------- context assembly

def test_assemble_context_sorts_by_source_and_chunk(tmp_path):
    db_path = str(tmp_path / "docs.db")
    database.init_db(db_path)
    long_content = "L" * (MAX_CONTEXT_CHARS + 50)
    database.insert_document(db_path, "B0", _meta("b.txt", 0))
    database.insert_document(db_path, "A1", _meta("a.txt", 1))
    database.insert_document(db_path, "A0", _meta("a.txt", 0))
    database.insert_document(db_path, "", _meta("a.txt", 2))

    assert podcast_mod._assemble_context(db_path, []) == "A0\n\nA1\n\nB0"
    assert podcast_mod._assemble_context(db_path, ["a.txt"]) == "A0\n\nA1"
    assert podcast_mod._assemble_context(db_path, ["missing.txt"]) == ""
    assert len(podcast_mod._assemble_context(db_path, [])) <= MAX_CONTEXT_CHARS

    # A source over the cap is truncated to MAX_CONTEXT_CHARS.
    db_path2 = str(tmp_path / "docs2.db")
    database.init_db(db_path2)
    database.insert_document(db_path2, long_content, _meta("big.txt", 0))
    assert len(podcast_mod._assemble_context(db_path2, [])) == MAX_CONTEXT_CHARS


# --------------------------------------------------------- outline / script

@pytest.mark.asyncio
async def test_outline_filters_points_caps_list_and_truncates_title(monkeypatch, tmp_path):
    outline = {
        "title": "T" * 200,
        "talking_points": [
            "A",
            None,
            "none",
            "null",
            "  ",
            "B",
            "C",
            "D",
            "E",
            "F",
        ],
    }
    script_responses = [
        {"turns": [{"speaker": "A", "text": f"Point {p}."}]} for p in "ABCDE"
    ]
    llm = FakeLLM(json_queue=[outline, *script_responses])
    state, progress, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm
    )

    assert "error" not in state
    assert state["title"] == "T" * 120
    assert state["talking_points"] == ["A", "B", "C", "D", "E"]
    assert len(state["talking_points"]) == MAX_TALKING_POINTS
    # 1 outline call + one script call per talking point.
    assert len(llm.json_calls) == 1 + MAX_TALKING_POINTS
    assert len(state["turns"]) == 1 + MAX_TALKING_POINTS + 1
    assert progress[0]["stage"] == "gather"
    assert progress[-1]["stage"] == "done"
    assert progress[-1]["progress"] == 100
    assert (audio_dir / "job-1.wav").exists()


@pytest.mark.asyncio
async def test_script_normalizes_speakers_and_drops_bad_turns(monkeypatch, tmp_path):
    outline = {"title": "Episode", "talking_points": ["One point"]}
    script = {
        "turns": [
            "not a dict",
            {"speaker": "B", "text": "  Valid B.  "},
            {"speaker": "b", "text": "lower b."},
            {"speaker": "Alex", "text": "Speaker defaults A."},
            {"speaker": None, "text": "No speaker -> A."},
            {"speaker": "B", "text": "   "},
            {"speaker": "A", "text": None},
            {"speaker": "B"},
        ]
    }
    llm = FakeLLM(json_queue=[outline, script])
    state, _, _, _ = await _run_graph(monkeypatch, tmp_path, llm=llm)

    assert "error" not in state
    assert state["turns"] == [
        {"speaker": "A", "text": "Welcome to your audio overview: Episode."},
        {"speaker": "B", "text": "Valid B."},
        {"speaker": "B", "text": "lower b."},
        {"speaker": "A", "text": "Speaker defaults A."},
        {"speaker": "A", "text": "No speaker -> A."},
        {"speaker": "B", "text": "That's it for this overview. Thanks for listening."},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outline_response, error_fragment",
    [
        (None, "unavailable"),
        ("not a dict", "unavailable"),
        ({"title": "X", "talking_points": []}, "talking points"),
        ({"title": "X", "talking_points": ["none", None, "null", "  "]}, "talking points"),
        ({"title": "X"}, "talking points"),
    ],
)
async def test_outline_failures_short_circuit_graph(
    monkeypatch, tmp_path, outline_response, error_fragment
):
    llm = FakeLLM(json_queue=[outline_response])
    state, progress, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm
    )

    assert error_fragment in state["error"].lower()
    assert len(llm.json_calls) == 1
    assert calls == []
    assert [p["stage"] for p in progress] == ["gather", "outline"]
    assert not (audio_dir / "job-1.wav").exists()


@pytest.mark.asyncio
async def test_script_with_no_usable_dialogue_errors(monkeypatch, tmp_path):
    outline = {"title": "Episode", "talking_points": ["P1", "P2"]}
    llm = FakeLLM(
        json_queue=[
            outline,
            {"turns": [{"speaker": "A", "text": "   "}]},
            None,
        ]
    )
    state, progress, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm
    )

    assert "usable dialogue" in state["error"]
    assert calls == []
    assert [p["stage"] for p in progress] == ["gather", "outline", "script", "script"]
    assert not (audio_dir / "job-1.wav").exists()


@pytest.mark.asyncio
async def test_gather_empty_context_short_circuits(monkeypatch, tmp_path):
    llm = FakeLLM()
    state, progress, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm, context="   "
    )

    assert state["error"] == "No content found for the selected sources."
    assert llm.json_calls == []
    assert calls == []
    assert [p["stage"] for p in progress] == ["gather"]
    assert not (audio_dir / "job-1.wav").exists()


@pytest.mark.asyncio
async def test_script_tolerates_one_failed_point_and_continues(monkeypatch, tmp_path):
    outline = {"title": "Episode", "talking_points": ["P1", "P2"]}
    llm = FakeLLM(
        json_queue=[
            outline,
            None,
            {"turns": [{"speaker": "B", "text": "From P2."}]},
        ]
    )
    state, _, _, _ = await _run_graph(monkeypatch, tmp_path, llm=llm)
    assert "error" not in state
    assert [t["text"] for t in state["turns"]] == [
        "Welcome to your audio overview: Episode.",
        "From P2.",
        "That's it for this overview. Thanks for listening.",
    ]


# -------------------------------------------------------------------- audio

@pytest.mark.asyncio
async def test_success_writes_audio_with_monotonic_progress(monkeypatch, tmp_path):
    outline = {"title": "Volcano Episode", "talking_points": ["Formation", "Eruption"]}
    llm = FakeLLM(
        json_queue=[
            outline,
            {
                "turns": [
                    {"speaker": "A", "text": "How do they form?"},
                    {"speaker": "b", "text": "Magma rises."},
                ]
            },
            {"turns": [{"speaker": "Expert", "text": "Pressure builds."}]},
        ]
    )
    state, progress, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm, job_id="job-9"
    )

    audio_path = audio_dir / "job-9.wav"
    assert "error" not in state
    assert state["audio_path"] == str(audio_path)
    assert audio_path.exists() and audio_path.stat().st_size > 0
    assert state["duration"] > 0
    assert state["title"] == "Volcano Episode"
    assert [t["text"] for t in state["turns"]] == [
        "Welcome to your audio overview: Volcano Episode.",
        "How do they form?",
        "Magma rises.",
        "Pressure builds.",
        "That's it for this overview. Thanks for listening.",
    ]
    # A speaks with VOICE_A, B with VOICE_B; turns keep their parsed speakers.
    assert [voice for _, voice in calls] == ["af_a", "af_a", "af_b", "af_a", "af_b"]
    stages = [p["stage"] for p in progress]
    assert stages == [
        "gather",
        "outline",
        "script",
        "script",
        "synthesize",
        "synthesize",
        "synthesize",
        "synthesize",
        "synthesize",
        "synthesize",
        "done",
    ]
    values = [p["progress"] for p in progress]
    assert values == sorted(values)
    assert values[0] == 5 and values[-1] == 100
    assert all("Notebook Title/Topic: Volcano Notebook" in c["prompt"] for c in llm.json_calls[1:])


@pytest.mark.asyncio
async def test_tts_unavailable_returns_error_without_audio(monkeypatch, tmp_path):
    outline = {"title": "E", "talking_points": ["P1"]}
    script = {"turns": [{"speaker": "B", "text": "Line."}]}
    llm = FakeLLM(json_queue=[outline, script])
    state, progress, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm, tts_available=False
    )

    assert "text-to-speech" in state["error"].lower()
    assert calls == []
    assert [p["stage"] for p in progress] == ["gather", "outline", "script", "synthesize"]
    assert not (audio_dir / "job-1.wav").exists()


@pytest.mark.asyncio
async def test_all_empty_tts_clips_returns_error(monkeypatch, tmp_path):
    outline = {"title": "E", "talking_points": ["P1"]}
    script = {"turns": [{"speaker": "B", "text": "Line."}]}
    llm = FakeLLM(json_queue=[outline, script])
    state, _, calls, audio_dir = await _run_graph(
        monkeypatch,
        tmp_path,
        llm=llm,
        samples=lambda text, voice: np.zeros(0, dtype=np.float32),
    )

    assert "no audio could be synthesized" in state["error"].lower()
    assert len(calls) > 0
    assert not (audio_dir / "job-1.wav").exists()


@pytest.mark.asyncio
async def test_partial_empty_tts_clips_are_skipped(monkeypatch, tmp_path):
    outline = {"title": "E", "talking_points": ["P1"]}
    script = {"turns": [{"speaker": "B", "text": "Line."}]}
    llm = FakeLLM(json_queue=[outline, script])
    priorities = {"index": 0}

    def samples(text, voice):
        order = priorities["index"]
        priorities["index"] += 1
        return np.zeros(0, dtype=np.float32) if order == 1 else np.ones(10, dtype=np.float32)

    state, _, calls, audio_dir = await _run_graph(
        monkeypatch, tmp_path, llm=llm, samples=samples
    )

    assert "error" not in state
    assert len(calls) == 3  # intro + 1 script turn + outro; the script clip was empty
    assert state["duration"] > 0
    assert (audio_dir / "job-1.wav").exists()


# ------------------------------------------------------------- job wrapper

@pytest.mark.asyncio
async def test_generate_podcast_writes_sidecar_and_lists_episode(monkeypatch, tmp_path):
    outline = {"title": "Volcano Episode", "talking_points": ["Formation"]}
    script = {"turns": [{"speaker": "B", "text": "Magma rises."}]}
    fake_llm = FakeLLM(json_queue=[outline, script])
    monkeypatch.setattr(podcast_mod, "OllamaLLM", lambda: fake_llm)
    monkeypatch.setattr(podcast_mod, "_assemble_context", lambda db_path, files: "context")
    _patch_tts(monkeypatch)
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    result = await generate_podcast(
        "unused.db", audio_dir, "job-42", ["a.txt"], "Volcano Notebook"
    )

    assert result["status"] == "completed"
    assert result["job_id"] == "job-42"
    assert result["title"] == "Volcano Episode"
    assert result["source_files"] == ["a.txt"]
    assert len(result["turns"]) == 3
    assert result["audio_file"] == "job-42.wav"
    assert isinstance(result["created_at"], float)
    assert (audio_dir / "job-42.wav").exists()
    sidecar = json.loads((audio_dir / "job-42.json").read_text())
    assert sidecar["job_id"] == "job-42"
    assert sidecar["audio_file"] == "job-42.wav"
    assert sidecar["turns"] == result["turns"]

    episodes = list_episodes(audio_dir)
    assert len(episodes) == 1
    assert episodes[0]["job_id"] == "job-42"
    assert episodes[0]["title"] == "Volcano Episode"
    assert episodes[0]["turns"] == 3
    assert episodes[0]["source_files"] == ["a.txt"]


@pytest.mark.asyncio
async def test_generate_podcast_failure_returns_failed_status_no_sidecar(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(podcast_mod, "OllamaLLM", lambda: FakeLLM(json_queue=[None]))
    monkeypatch.setattr(podcast_mod, "_assemble_context", lambda db_path, files: "context")
    _patch_tts(monkeypatch)
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    result = await generate_podcast("unused.db", audio_dir, "job-bad", ["a.txt"])

    assert result["status"] == "failed"
    assert "unavailable" in result["error"].lower()
    assert not (audio_dir / "job-bad.json").exists()
    assert list_episodes(audio_dir) == []


@pytest.mark.asyncio
async def test_generate_podcast_catches_unexpected_crash(monkeypatch, tmp_path):
    async def boom(self, *args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(podcast_mod.OllamaLLM, "__init__", lambda self: None)
    monkeypatch.setattr(podcast_mod.PodcastGraph, "run", boom)
    monkeypatch.setattr(podcast_mod, "_assemble_context", lambda db_path, files: "context")
    _patch_tts(monkeypatch)
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    result = await generate_podcast("unused.db", audio_dir, "job-crash", ["a.txt"])

    assert result["status"] == "failed"
    assert "boom" in result["error"]
