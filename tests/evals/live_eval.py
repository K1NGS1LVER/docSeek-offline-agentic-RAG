"""Opt-in live answer-quality eval using the real docSeek server and local Ollama.

Boots the real FastAPI server against an isolated temp data directory, ingests
the synthetic golden corpus, asks each golden question through the agentic
/ask SSE endpoint, then computes deterministic metrics (expected source hit,
citation validity, required fact coverage) and grades the answer with a local
Ollama LLM judge.

Run directly:
    DOCSEEK_LIVE_EVALS=1 .venv/bin/python tests/evals/live_eval.py

Or via pytest:
    DOCSEEK_LIVE_EVALS=1 .venv/bin/python -m pytest tests/evals/test_live_answer_quality.py -s -q

Optional env vars:
    DOCSEEK_LLM_MODEL       answer model (default llama3.2:3b)
    DOCSEEK_JUDGE_MODEL     judge model (default: same as DOCSEEK_LLM_MODEL)
    DOCSEEK_LLM_BASE_URL    Ollama OpenAI-compatible base URL
"""
import contextlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import requests

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]
PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"
DATASET_PATH = pathlib.Path(__file__).with_name("golden_qa.json")

LLM_BASE_URL = os.environ.get("DOCSEEK_LLM_BASE_URL", "http://localhost:11434/v1")
ANSWER_MODEL = os.environ.get("DOCSEEK_LLM_MODEL", "llama3.2:3b")
JUDGE_MODEL = os.environ.get("DOCSEEK_JUDGE_MODEL") or ANSWER_MODEL

SERVER_READY_TIMEOUT = 180
HTTP_TIMEOUT = (10, 300)

_CITATION_RE = re.compile(r"\[(\d+)\]")
_ABSTAIN_CUES = (
    "not mention", "does not mention", "doesn't mention",
    "not provide", "does not provide", "doesn't provide",
    "not state", "does not state", "doesn't state",
    "not specify", "does not specify", "doesn't specify",
    "not list", "does not list", "doesn't list",
    "no information", "not available", "not included",
    "not contain", "does not contain", "doesn't contain",
    "cannot find", "can't find", "do not cover", "does not cover",
    "doesn't cover", "unknown",
)

JUDGE_SYSTEM = """You are a strict evaluator of a retrieval-augmented question-answering system.
You receive a question, the expected behavior, required gold facts, the numbered source snippets the system retrieved, and the system's answer.
Grade the answer and respond with ONLY a JSON object:
{
  "correct": <true or false>,
  "grounded": <true if every factual claim in the answer is supported by the numbered source snippets, else false>,
  "citations_support": <true if inline [n] citations point to snippets that support the claim next to them, else false>,
  "reason": <one short sentence>
}
Rules:
- If expected behavior is "answer": correct is true only if the answer contains the required gold facts (allow paraphrases or equivalent units) and actually answers the question.
- If expected behavior is "abstain": correct is true if any sentence of the answer clearly says the requested detail is not specified, not listed, not mentioned, or not provided in the sources, even if the answer also contains other sections; it is false if the answer guesses or states a specific value for the missing detail.
- grounded is evaluated independently: it is true only if every factual claim anywhere in the answer is supported by the numbered source snippets.
- citations_support is evaluated independently: check each inline [n] against the snippet numbered [n].
- Never reward knowledge that is not present in the numbered source snippets.
- For an abstain answer with no factual claims and no citations, citations_support is true.
- If any inline [n] points to a missing snippet or to a snippet that does not support the nearby claim, citations_support is false."""


class LiveEvalUnavailable(RuntimeError):
    """Live eval prerequisites (Ollama, models) are unavailable."""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def require_models():
    """Fail early with a clear message when Ollama or a required model is absent."""
    try:
        r = requests.get(f"{LLM_BASE_URL.rstrip('/')}/models", timeout=3)
        r.raise_for_status()
        names = {m.get("id") for m in r.json().get("data", [])}
    except Exception as e:
        raise LiveEvalUnavailable(
            f"Local Ollama is not reachable at {LLM_BASE_URL}: {e}"
        ) from e
    missing = sorted(m for m in {ANSWER_MODEL, JUDGE_MODEL} if m not in names)
    if missing:
        raise LiveEvalUnavailable(
            f"Ollama model(s) not installed: {', '.join(missing)}. Available: "
            f"{', '.join(sorted(n for n in names if n))}"
        )


@contextlib.contextmanager
def boot_server():
    """Boot the real server subprocess against a throwaway data directory."""
    data_dir = tempfile.mkdtemp(prefix="docseek_live_eval_")
    port = _free_port()
    env = {
        **os.environ,
        "DOCSEEK_DATA_DIR": data_dir,
        "DOCSEEK_PORT": str(port),
    }
    log_path = pathlib.Path(data_dir) / "server.log"
    log_file = open(log_path, "wb")
    proc = subprocess.Popen(
        [str(PYTHON), "-m", "app.server"],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + SERVER_READY_TIMEOUT
        while True:
            if proc.poll() is not None:
                raise RuntimeError(
                    "Server exited during startup:\n"
                    + log_path.read_text(errors="replace")
                )
            try:
                if requests.get(f"{base}/notebooks", timeout=2).ok:
                    break
            except requests.exceptions.RequestException:
                pass
            if time.time() > deadline:
                raise RuntimeError("Server did not become ready in time")
            time.sleep(1)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_file.close()
        shutil.rmtree(data_dir, ignore_errors=True)


def _source_name(source) -> str:
    if not isinstance(source, dict):
        return "unknown"
    name = source.get("filename") or source.get("source_file") or "unknown"
    return os.path.basename(str(name))


def _parse_sse(resp):
    """Parse an SSE stream into (events, answer_text)."""
    events = []
    answer_parts = []
    name = ""
    data_lines = []
    for raw in resp.iter_lines(decode_unicode=True):
        if raw:
            if raw.startswith("event:"):
                name = raw[6:].strip()
            elif raw.startswith("data:"):
                data_lines.append(raw[5:].lstrip(" "))
            continue
        if not data_lines:
            name = ""
            continue
        payload = "\n".join(data_lines)
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = payload
        event_name = name or "message"
        events.append((event_name, parsed))
        if event_name == "message" and isinstance(parsed, str):
            answer_parts.append(parsed)
        name, data_lines = "", []
    if data_lines:
        payload = "\n".join(data_lines)
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = payload
        event_name = name or "message"
        events.append((event_name, parsed))
        if event_name == "message" and isinstance(parsed, str):
            answer_parts.append(parsed)
    return events, "".join(answer_parts)


def _ask(base: str, notebook_id: str, case):
    payload = {
        "query": case["query"],
        "notebook_id": notebook_id,
        "agentic": True,
    }
    if case.get("source_files"):
        payload["source_files"] = case["source_files"]
    if case.get("mode"):
        payload["mode"] = case["mode"]
    resp = requests.post(
        f"{base}/ask", json=payload, stream=True, timeout=HTTP_TIMEOUT
    )
    if resp.status_code != 200:
        raise RuntimeError(f"/ask {case['id']} failed: HTTP {resp.status_code} {resp.text[:300]}")
    events, answer = _parse_sse(resp)
    sources = next(
        (p for n, p in events if n == "sources" and isinstance(p, list)), []
    )
    traces = [p for n, p in events if n == "trace" and isinstance(p, dict)]
    return {"answer": answer.strip(), "sources": sources, "traces": traces}


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def _fact_coverage(answer: str, fact_groups) -> float:
    if not fact_groups:
        return 1.0
    norm = _normalize(re.sub(r"\[\d+\]", " ", answer))
    matched = sum(
        1 for group in fact_groups if any(_normalize(alt) in norm for alt in group)
    )
    return matched / len(fact_groups)


def _citation_metrics(answer: str, n_sources: int, behavior: str):
    cited = [int(x) for x in _CITATION_RE.findall(answer)]
    invalid = sorted({n for n in cited if n < 1 or n > n_sources})
    if behavior == "answer":
        ok = bool(cited) and not invalid
    else:
        ok = not invalid
    return {"cited": sorted(set(cited)), "invalid": invalid, "ok": ok}


def _parse_json_object(text: str):
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    try:
        from json_repair import repair_json

        data = repair_json(text, return_objects=True)
        if isinstance(data, dict) and data:
            return data
    except Exception:
        pass
    return None


def _truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1")
    return bool(value)


def _judge_prompt(case, sources, answer) -> str:
    context_parts = []
    for i, source in enumerate(sources, 1):
        content = str(source.get("content", ""))[:1200]
        context_parts.append(f"[{i}] ({_source_name(source.get('source'))})\n{content}")
    context = "\n\n".join(context_parts) if context_parts else "No sources were retrieved."

    if case["behavior"] == "abstain":
        gold = ("The sources do not contain the answer. The answer must clearly say the "
                "information is missing and must not guess or invent it.")
    else:
        groups = []
        for group in case["answer_facts"]:
            groups.append("  - one of: " + " | ".join(group))
        gold = "The answer must include these gold facts:\n" + "\n".join(groups)

    return (
        f"Question: {case['query']}\n\n"
        f"Expected behavior: {case['behavior']}\n"
        f"Gold facts:\n{gold}\n\n"
        f"Retrieved numbered sources:\n{context}\n\n"
        f"System answer:\n{answer}\n\n"
        "Respond with ONLY the JSON grade object."
    )


def judge_answer(case, sources, answer):
    """Ask the local judge model for a structured verdict (2 attempts)."""
    prompt = _judge_prompt(case, sources, answer)
    errors = []
    for _ in range(2):
        try:
            resp = requests.post(
                f"{LLM_BASE_URL.rstrip('/')}/chat/completions",
                json={
                    "model": JUDGE_MODEL,
                    "messages": [
                        {"role": "system", "content": JUDGE_SYSTEM},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.0,
                    "max_tokens": 300,
                    "response_format": {"type": "json_object"},
                    "keep_alive": "5m",
                },
                timeout=(10, 180),
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"] or ""
            parsed = _parse_json_object(text)
            if parsed and all(k in parsed for k in ("correct", "grounded", "citations_support")):
                return {
                    "correct": _truthy(parsed["correct"]),
                    "grounded": _truthy(parsed["grounded"]),
                    "citations_support": _truthy(parsed["citations_support"]),
                    "reason": str(parsed.get("reason", "")).strip()[:300],
                    "error": None,
                }
            errors.append(f"malformed judge JSON: {text[:200]!r}")
        except Exception as e:
            errors.append(str(e))
    return {
        "correct": False,
        "grounded": False,
        "citations_support": False,
        "reason": "",
        "error": " | ".join(errors)[:400],
    }


def evaluate_case(case, run):
    sources = run["sources"]
    answer = run["answer"]
    retrieved = [_source_name(s.get("source")) for s in sources]
    expected = case.get("expected_sources", [])
    allowed = case.get("source_files")

    retrieval_hit = all(name in retrieved for name in expected)
    scope_ok = True if not allowed else all(name in allowed for name in retrieved)
    citations = _citation_metrics(answer, len(sources), case["behavior"])
    facts = (
        _fact_coverage(answer, case.get("answer_facts", []))
        if case["behavior"] == "answer"
        else None
    )
    abstain_cue = any(cue in answer.lower() for cue in _ABSTAIN_CUES)
    llm_error = "⚠️" in answer or "Ollama" in answer
    judge = judge_answer(case, sources, answer)

    deterministic_ok = retrieval_hit and scope_ok and citations["ok"] and not llm_error
    judge_ok = (
        judge["error"] is None
        and judge["correct"]
        and judge["grounded"]
        and judge["citations_support"]
    )
    passed = deterministic_ok and judge_ok
    return {
        "id": case["id"],
        "query": case["query"],
        "behavior": case["behavior"],
        "answer": answer,
        "retrieved_sources": retrieved,
        "retrieval_hit": retrieval_hit,
        "scope_ok": scope_ok,
        "citations": citations,
        "fact_coverage": round(facts, 3) if facts is not None else None,
        "abstain_cue": abstain_cue,
        "llm_error": llm_error,
        "judge": judge,
        "deterministic_ok": deterministic_ok,
        "passed": passed,
    }


def run_live_eval():
    require_models()
    dataset = json.loads(DATASET_PATH.read_text())
    results = []
    with boot_server() as base:
        r = requests.post(
            f"{base}/notebooks", json={"name": "Golden QA Live Eval"}, timeout=30
        )
        r.raise_for_status()
        notebook_id = r.json()["id"]

        for doc in dataset["corpus"]:
            r = requests.post(
                f"{base}/upload",
                files={"file": (doc["filename"], doc["content"].encode())},
                data={"notebook_id": notebook_id},
                timeout=HTTP_TIMEOUT,
            )
            if r.status_code != 200:
                raise RuntimeError(
                    f"Upload {doc['filename']} failed: HTTP {r.status_code} {r.text[:300]}"
                )

        for case in dataset["cases"]:
            run = _ask(base, notebook_id, case)
            results.append(evaluate_case(case, run))

    passed = sum(1 for r in results if r["passed"])
    report = {
        "answer_model": ANSWER_MODEL,
        "judge_model": JUDGE_MODEL,
        "total": len(results),
        "passed_count": passed,
        "passed": passed == len(results),
        "retrieval_hit_count": sum(1 for r in results if r["retrieval_hit"]),
        "citations_ok_count": sum(1 for r in results if r["citations"]["ok"]),
        "cases": results,
    }
    return report


def print_report(report):
    for r in report["cases"]:
        status = "PASS" if r["passed"] else "FAIL"
        judge = r["judge"]
        facts = "n/a" if r["fact_coverage"] is None else f"{r['fact_coverage']:.2f}"
        print(
            f"[{status}] {r['id']}: source_hit={r['retrieval_hit']} "
            f"scope_ok={r['scope_ok']} citations_ok={r['citations']['ok']} "
            f"facts={facts} "
            f"judge=correct:{judge['correct']},grounded:{judge['grounded']},"
            f"citations:{judge['citations_support']}"
        )
        if judge["reason"]:
            print(f"       judge: {judge['reason']}")
        if judge["error"]:
            print(f"       judge error: {judge['error']}")
        if not r["passed"]:
            print(
                f"       citations: cited={r['citations']['cited']} "
                f"invalid={r['citations']['invalid']}"
            )
            print(f"       answer: {r['answer'][:800]}")
            print(f"       retrieved: {r['retrieved_sources']}")
    print(
        f"SUMMARY {report['passed_count']}/{report['total']} passed | "
        f"retrieval {report['retrieval_hit_count']}/{report['total']} | "
        f"citations {report['citations_ok_count']}/{report['total']} | "
        f"answer={report['answer_model']} judge={report['judge_model']}"
    )


def main() -> int:
    try:
        report = run_live_eval()
    except LiveEvalUnavailable as e:
        print(f"Live eval unavailable: {e}")
        return 2
    print_report(report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
