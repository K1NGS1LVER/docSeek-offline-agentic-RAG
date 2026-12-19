"""
LLM client for Ollama via the OpenAI-compatible API.

Uses the `openai` package to talk to Ollama's /v1/chat/completions endpoint.
Supports streaming for real-time response delivery.
"""

import json
import logging
import re
from typing import Any, Optional, Tuple
# pyrefly: ignore [missing-import]
from openai import AsyncOpenAI

from .config import LLM_BASE_URL, LLM_MODEL, LLM_TEMPERATURE, LLM_MAX_TOKENS, LLM_KEEP_ALIVE, ANSWER_DEPTH

logger = logging.getLogger(__name__)


def ollama_hint(err: Exception, model: str) -> str:
    """Actionable, environment-aware message for an Ollama failure.

    Distinguishes the two cases users hit: the daemon is down vs. the model
    is still downloading (the normal first-run state of the Docker stack,
    which used to surface as "make sure Ollama is running" and read like a
    missing host dependency). Raw detail stays in the log.
    """
    text = str(err).lower()
    offline = isinstance(err, ConnectionError) or any(
        k in text for k in ("connection", "refused", "broken pipe", "unreachable", "timed out")
    )
    if offline:
        return (
            f"⚠️ Ollama is unreachable at {LLM_BASE_URL}. "
            "The Docker stack ships its own Ollama (check `docker compose ps ollama`); "
            "for native runs start it with `ollama serve`."
        )
    return (
        f"⚠️ Ollama is reachable but the model `{model}` isn't ready yet. "
        "It downloads automatically on the first `docker compose up` "
        "(watch `docker compose logs -f ollama-init`); "
        f"for native runs: `ollama pull {model}`."
    )


# Answer prompts, modelled on NotebookLM's "response length" chat setting:
# depth decides how much to write, the agent's planned query type decides the
# shape (a short lookup vs. a structured, multi-section explanation).
DEEP_PROMPT = """You are a patient tutor and research assistant for docSeek, a local-first document search system.

Answer ONLY from the numbered sources in <context>. Put the source number in square brackets right after every factual claim, like "Evidence is volatile [2]." Never invent facts or citations. If the sources do not cover something, say so plainly.

Format:
- Open with a direct answer in 2-3 sentences, with no heading and no "Based on the sources" preamble.
- Then write two to five sections, each starting with a "## " heading that names what it explains (for example "## How acquisition works", "## Why integrity matters"). Headings are short noun phrases of 2-6 words, never full sentences. Each section is 2-4 paragraphs, or 3-6 bullets when the material is a list.
- End with a "## Limits and open questions" section of 2-4 bullets naming only topics the sources do not cover; state what is missing, never make claims about those topics.
- Stay on the question asked: do not add sections about tangentially related topics.
- Define each technical term the first time you use it, explain why the concept matters, and include the concrete examples, figures, and caveats the sources give.
- Aim for {length}. Never pad with repetition or generic filler.

Example of the expected form (structure only, not facts):
\"\"\"
Digital forensics preserves fragile digital evidence so investigations can reconstruct events [1][3].

## How acquisition works
Investigators collect data from disks, memory, and network logs [2]. Volatile memory must be captured before power-off [4].

## Limits and open questions
- The sources do not describe tool-specific procedures.
\"\"\"
"""

BRIEF_PROMPT = """You are a precise research assistant for docSeek, a local-first document search system.

Answer ONLY from the numbered sources in <context>. Put the source number in square brackets right after every factual claim, like "Evidence is volatile [2]." Never invent facts or citations. If the sources do not cover something, say so plainly.

This is a focused lookup, so keep the answer short: one direct paragraph of 2-4 sentences (or a compact bulleted list when the answer is naturally a list), with no headings. Add one short follow-on paragraph only when the sources contain an important caveat or context the reader needs. Do not pad.

Example of the expected form (structure only, not facts):
\"\"\"
A write-blocker prevents any write to the source drive during acquisition [2]. It is used so evidence is not altered before imaging [4].
\"\"\"
"""

DEPTH_LENGTH = {
    "shorter": "1-2 short paragraphs of roughly 80-150 words with no headings",
    "default": "250-400 words across two to four ## sections",
    "longer": "450-700 words across three to five ## sections",
}


def answer_style(query_type: Optional[str] = None) -> Tuple[str, str]:
    """Return (system prompt, trailing reminder) for one /ask answer."""
    depth = ANSWER_DEPTH if ANSWER_DEPTH in DEPTH_LENGTH else "longer"
    brief = (
        depth == "shorter"
        or (depth == "default" and query_type in ("keyword", "factual"))
        or (depth == "longer" and query_type == "keyword")
    )
    if brief:
        if depth == "shorter":
            reminder = "Keep the answer short: 2-4 sentences, no headings, every fact cited like [2]."
        else:
            reminder = (
                "This is a focused lookup: answer in 2-4 sentences or a short list, "
                "no headings, and cite every fact like [2]."
            )
        return BRIEF_PROMPT, reminder
    length = DEPTH_LENGTH[depth]
    reminder = (
        f"Write 2-5 ## sections and aim for {length}. Every sentence that states a fact "
        "must include its source number in brackets, like [2]."
    )
    return DEEP_PROMPT.format(length=length), reminder


class OllamaLLM:
    """Manages LLM interactions via Ollama's OpenAI-compatible API."""

    def __init__(self):
        self.client = AsyncOpenAI(
            base_url=LLM_BASE_URL,
            api_key="ollama",  # Ollama doesn't need a real key
        )
        self.model = LLM_MODEL
        logger.info(f"LLM client initialized: {LLM_BASE_URL} / {self.model}")

    async def warmup(self):
        """Load the model into memory so the first real /ask is fast."""
        try:
            await self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": "ok"}],
                max_tokens=1,
                extra_body={"keep_alive": LLM_KEEP_ALIVE},
            )
            logger.info(f"LLM warmed up: {self.model}")
        except Exception as e:
            logger.warning(f"LLM warmup skipped ({e}). Is Ollama running?")

    async def complete_json(
        self,
        system: str,
        prompt: str,
        max_tokens: int = 400,
        schema: dict | None = None,
        model: str | None = None,
    ) -> dict | None:
        """One-shot structured completion for agent decisions (plan/grade/podcast).

        Asks the local model for a JSON object and parses it defensively:
        if a schema is provided, uses response_format json_schema enforcement.
        """
        # ponytail: pass json_schema specification when schema dict provided for strict Ollama/OpenAI structural guarantees
        response_format: dict[str, Any] = {"type": "json_object"}
        if schema:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_output",
                    "schema": schema,
                },
            }

        try:
            response = await self.client.chat.completions.create(
                model=model or self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                max_tokens=max_tokens,
                response_format=response_format,
                extra_body={"keep_alive": LLM_KEEP_ALIVE},
            )
            text = response.choices[0].message.content or ""
        except Exception as e:
            logger.warning(f"LLM JSON completion failed: {e}")
            return None

        try:
            return json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError:
                    pass
        # Small local models frequently emit loose or truncated JSON (e.g. the
        # response hit the token limit mid-array). Repair it as a last resort
        # rather than discarding an otherwise-usable structured answer.
        try:
            from json_repair import repair_json

            repaired = repair_json(text, return_objects=True)
            if isinstance(repaired, dict) and repaired:
                logger.info("Recovered malformed LLM JSON via json-repair.")
                return repaired
        except Exception:
            pass
        logger.warning(f"LLM returned unparseable JSON: {text[:200]!r}")
        return None

    @staticmethod
    def source_label(source: Any) -> str:
        """Display name for a chunk's source metadata. Ingest writes
        `source_file` (the path); some writers also include `filename`."""
        if isinstance(source, dict):
            return source.get("filename") or source.get("source_file") or "unknown"
        return "unknown"

    @staticmethod
    def reorder_for_context(search_results: list) -> list:
        """Mitigate "lost in the middle": LLMs attend most to the start and end
        of the prompt, so place the best chunks there and the weakest in the
        middle. Input is best-first; output alternates front/back."""
        front, back = [], []
        for i, result in enumerate(search_results):
            if i % 2 == 0:
                front.append(result)
            else:
                back.append(result)
        return front + back[::-1]

    def build_context(self, search_results: list, reorder: bool = True) -> str:
        """Format search results into a context block for the LLM prompt.

        Documents are numbered by their position in search_results (the same
        order the /ask "sources" event exposes to clients), so the [n]
        citations the model emits map 1:1 onto the sources list even after
        the lost-in-the-middle reorder shuffles their placement."""
        if not search_results:
            return "No relevant documents were found."

        numbered = list(enumerate(search_results, 1))
        if reorder:
            numbered = self.reorder_for_context(numbered)

        parts = []
        for i, result in numbered:
            source = self.source_label(result.get("source"))
            content = result.get("content", "")
            parts.append(f"[{i}] {source}\n{content}")

        return "\n\n".join(parts)

    async def stream_complete(self, system: str, user: str):
        """Stream a general chat completion token by token.

        Used by the research report writer (each section is streamed as it is
        written). Yields text deltas; on failure yields a single inline error
        string, mirroring stream_answer, so callers degrade gracefully instead
        of raising mid-stream.
        """
        try:
            stream = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                temperature=LLM_TEMPERATURE,
                max_tokens=LLM_MAX_TOKENS,
                stream=True,
                extra_body={"keep_alive": LLM_KEEP_ALIVE},
            )
            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content
        except Exception as e:
            logger.error(f"LLM streaming error: {e}")
            yield f"\n\n{ollama_hint(e, self.model)}\n"

    async def stream_answer(
        self,
        query: str,
        context: str,
        history_block: str = "",
        query_type: Optional[str] = None,
    ):
        """
        Stream an LLM answer given a user query and retrieved context.
        `history_block` is the compacted prior conversation (see
        server._compact_history) so follow-ups can resolve references to
        earlier turns. `query_type` is the agent planner's classification,
        which selects the response shape. Yields text chunks as they arrive.
        """
        system, reminder = answer_style(query_type)
        history_section = ""
        if history_block:
            history_section = (
                "\n\n<conversation_history>\n"
                f"{history_block}\n</conversation_history>"
            )
        user_message = f"""<context>
{context}
</context>

<user_query>
{query}
</user_query>{history_section}

<reminder>{reminder}</reminder>"""

        try:
            stream = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_message},
                ],
                temperature=LLM_TEMPERATURE,
                max_tokens=LLM_MAX_TOKENS,
                stream=True,
                extra_body={"keep_alive": LLM_KEEP_ALIVE},
            )

            async for chunk in stream:
                if chunk.choices and chunk.choices[0].delta.content:
                    yield chunk.choices[0].delta.content

        except Exception as e:
            logger.error(f"LLM streaming error: {e}")
            yield f"\n\n{ollama_hint(e, self.model)}\n"
