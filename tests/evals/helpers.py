"""Shared fakes and small builders for the deterministic agent evals.

No network, no Ollama, no model weights: each eval drives a real agent graph
with a scripted LLM and a fake retriever so it can assert the exact contract
(plans, trace stages, loop bounds, citation numbering, fallbacks).
"""
from typing import Any, Dict, List


def make_chunk(doc_id, score=0.9, content=None, source="notes.txt", **extra):
    return {
        "id": doc_id,
        "score": score,
        "content": content if content is not None else f"chunk {doc_id} content",
        "source": {"source_file": source, "filename": source},
        **extra,
    }


class FakeLLM:
    """Scriptable stand-in for OllamaLLM.

    - json_queue: responses popped in call order (None simulates LLM failure).
    - json_fn: optional callable(system, prompt, call_index) overriding the queue.
    - streams: list of token lists, one per stream_complete call.
    """

    def __init__(self, json_queue=None, json_fn=None, streams=None):
        self.json_queue = list(json_queue) if json_queue is not None else []
        self.json_fn = json_fn
        self.streams = list(streams) if streams is not None else []
        self.json_calls: List[Dict[str, Any]] = []
        self.stream_calls: List[Dict[str, str]] = []

    async def complete_json(self, system, prompt, max_tokens=400, **kwargs):
        self.json_calls.append({
            "system": system,
            "prompt": prompt,
            "max_tokens": max_tokens,
        })
        if self.json_fn is not None:
            return self.json_fn(system, prompt, len(self.json_calls))
        if not self.json_queue:
            return None
        item = self.json_queue.pop(0)
        return item(system, prompt) if callable(item) else item

    async def stream_complete(self, system, user):
        self.stream_calls.append({"system": system, "user": user})
        tokens = self.streams.pop(0) if self.streams else []
        if isinstance(tokens, str):
            tokens = [tokens]
        for token in tokens:
            yield token


async def collect_agent(agent, query, user_k=None):
    """Drain RetrievalAgent.run() into a list of events."""
    return [event async for event in agent.run(query, user_k)]


async def collect_research(agent, query, source_files=None):
    """Drain ResearchGraph.run() into a list of (kind, payload) tuples."""
    return [item async for item in agent.run(query, source_files)]
