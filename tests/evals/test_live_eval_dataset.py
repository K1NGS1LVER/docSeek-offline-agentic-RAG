"""Dataset integrity check for the live golden QA eval (no Ollama needed)."""
import json
import pathlib

DATASET_PATH = pathlib.Path(__file__).with_name("golden_qa.json")


def test_golden_qa_dataset_is_well_formed():
    dataset = json.loads(DATASET_PATH.read_text())
    corpus = {doc["filename"]: doc["content"] for doc in dataset["corpus"]}
    assert len(corpus) == len(dataset["corpus"]) >= 1
    assert all(name and content.strip() for name, content in corpus.items())

    seen_ids = set()
    for case in dataset["cases"]:
        assert case["id"] not in seen_ids
        seen_ids.add(case["id"])
        assert case["query"].strip()
        assert case["behavior"] in ("answer", "abstain")
        assert case["expected_sources"]
        assert set(case["expected_sources"]) <= set(corpus)
        assert set(case.get("source_files") or []) <= set(corpus)
        groups = case["answer_facts"]
        if case["behavior"] == "abstain":
            assert groups == []
        else:
            assert groups
            for group in groups:
                assert group and all(isinstance(alt, str) and alt.strip() for alt in group)
    assert any(case["behavior"] == "abstain" for case in dataset["cases"])
    assert any(case["behavior"] == "answer" for case in dataset["cases"])
