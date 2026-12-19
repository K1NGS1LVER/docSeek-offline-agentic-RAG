"""Deterministic checks for live_eval.py scoring and SSE helpers (no Ollama)."""
import live_eval


class _FakeResp:
    def __init__(self, lines):
        self._lines = lines

    def iter_lines(self, decode_unicode=True):
        return iter(self._lines)


def test_source_name_uses_filename_or_basename():
    assert live_eval._source_name({"filename": "a.txt", "source_file": "/x/b.txt"}) == "a.txt"
    assert live_eval._source_name({"source_file": "/x/b.txt"}) == "b.txt"
    assert live_eval._source_name(None) == "unknown"


def test_citation_metrics_answer_and_abstain():
    answer = {"cited": [1, 2], "invalid": [], "ok": True}
    assert live_eval._citation_metrics("Fact [1][2].", 2, "answer") == answer
    assert not live_eval._citation_metrics("Fact without cites.", 2, "answer")["ok"]
    bad = live_eval._citation_metrics("Fact [3].", 2, "answer")
    assert bad["invalid"] == [3] and not bad["ok"]
    assert live_eval._citation_metrics("Not in sources.", 2, "abstain")["ok"]
    assert not live_eval._citation_metrics("Not in sources [3].", 2, "abstain")["ok"]


def test_fact_coverage_groups_and_citations():
    groups = [["18 kilogram", "18 kg"], ["salt", "corros"]]
    assert live_eval._fact_coverage("Payload is 18 kg [1]. It resists salt [1].", groups) == 1.0
    assert live_eval._fact_coverage("Payload is 18 Kg; it resists corrosion.", groups) == 1.0
    assert live_eval._fact_coverage("Payload is 18 kilograms.", groups) == 0.5
    assert live_eval._fact_coverage("", []) == 1.0


def test_parse_json_object_handles_wrapped_and_fenced_json():
    assert live_eval._parse_json_object('{"correct": true}') == {"correct": True}
    text = 'Here is the grade: {"correct": false, "grounded": true}'
    assert live_eval._parse_json_object(text)["grounded"] is True
    assert live_eval._parse_json_object("not json") is None


def test_parse_sse_collects_typed_events_and_answer():
    lines = [
        "event: trace",
        'data: {"type":"trace","stage":"plan"}',
        "",
        "event: sources",
        'data: [{"id":1,"content":"x","source":{}}]',
        "",
        'data: "Hello "',
        "",
        'data: "world"',
        "",
    ]
    events, answer = live_eval._parse_sse(_FakeResp(lines))
    assert answer == "Hello world"
    assert events[0] == ("trace", {"type": "trace", "stage": "plan"})
    assert events[1][0] == "sources" and events[1][1][0]["id"] == 1
    assert [e[0] for e in events[2:]] == ["message", "message"]
