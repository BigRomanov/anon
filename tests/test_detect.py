from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from anon.detect import Detection, llm, merge, regex
from anon.detect.columns import classify_header
from anon.detect.vault_match import VaultMatcher
from anon.policy import Policy


def types(text: str) -> dict[str, str]:
    return {d.text: d.type for d in regex.detect("b", text)}


def test_regex_requires_valid_checksums() -> None:
    found = types("IBAN GB82 WEST 1234 5698 7654 32 and GB82 WEST 1234 5698 7654 33")
    assert found == {"GB82 WEST 1234 5698 7654 32": "iban"}
    assert types("card 4111 1111 1111 1111")["4111 1111 1111 1111"] == "card_number"
    assert "4111 1111 1111 1112" not in types("card 4111 1111 1111 1112")


def test_regex_routing_needs_label_and_checksum() -> None:
    assert types("ABA routing: 026009593") == {"026009593": "routing_number"}
    assert "026009593" not in types("Reference 026009593")


def test_regex_labelled_ids_and_masked() -> None:
    found = types("Investor ID: LP-23798\nCustodian account: ****1913\nAccount: 5187908837\nDOB: 04/12/1961")
    assert found["LP-23798"] == "account_id"
    assert found["****1913"] == "masked_account"
    assert found["5187908837"] == "account_id"
    assert found["04/12/1961"] == "dob"


def test_vault_matcher_ignores_separators_for_ids() -> None:
    matcher = VaultMatcher([("e1", "account_id", "8860-901913", "8860901913"), ("e2", "person", "Megan Smith", "megan smith")])
    found = {d.text for d in matcher.detect("b", "acct 8860901913 / 8860 901913; MEGAN SMITH; Megan Smithson")}
    assert found == {"8860901913", "8860 901913", "MEGAN SMITH"}


def test_column_headers() -> None:
    assert classify_header("Account number") == ("account_id", None)
    assert classify_header("Investor") == ("person", "investor")
    assert classify_header("Fund name") is None
    assert classify_header("Commitment") is None


def _det(start: int, end: int, type: str, detector: str, public: bool = False, conf: float = 0.95) -> Detection:
    return Detection(block_id="b", start=start, end=end, text="x" * (end - start), type=type, is_public=public,
                     confidence=conf, detector=detector)


def test_merge_prefers_longer_then_stronger() -> None:
    kept = merge.merge([_det(0, 5, "person", "llm"), _det(0, 11, "person", "vault"), _det(20, 25, "email", "regex")])
    assert [(d.start, d.end, d.detector) for d in kept] == [(0, 11, "vault"), (20, 25, "regex")]


def test_merge_conflict_lowers_confidence() -> None:
    [kept] = merge.merge([_det(0, 9, "person", "llm"), _det(0, 9, "organization", "llm", public=True)])
    assert kept.confidence <= 0.5


def test_policy_decisions() -> None:
    policy = Policy.load(None)
    assert policy.decide(_det(0, 5, "person", "llm")).status == "auto"
    assert policy.decide(_det(0, 5, "person", "llm", conf=0.7)).status == "pending"
    assert policy.decide(_det(0, 5, "routing_number", "regex")).action == "keep"
    assert policy.decide(_det(0, 5, "organization", "llm", public=True)).action == "keep"
    assert policy.decide(_det(0, 5, "signature", "signature")).status == "pending"


def test_policy_file_overrides(tmp_path: Path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_text("categories:\n  person.public_staff: replace\nthresholds:\n  auto_accept: 0.5\n")
    policy = Policy.load(path)
    det = _det(0, 5, "person", "llm", conf=0.6).model_copy(update={"role": "public_staff"})
    assert policy.decide(det).action == "replace"
    assert policy.decide(det).status == "auto"


def test_llm_findings_become_detections_at_every_occurrence() -> None:
    finding = llm.LlmFinding(text="Megan Smith", type="person", role="investor", is_public=False,
                             confidence=0.9, reason="addressee")
    dets = list(llm.to_detections("b", "To: Megan Smith\nSigned: Megan Smith", [finding]))
    assert [d.start for d in dets] == [4, 24]


class FakeResponses:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def parse(self, **kwargs):
        self.calls.append(kwargs)
        finding = llm.LlmFinding(text="Megan Smith", type="person", role="investor", is_public=False,
                                 confidence=0.9, reason="r")
        return SimpleNamespace(output_parsed=llm.LlmFindings(findings=[finding]))


def test_openai_call_shape_and_cache(tmp_path: Path) -> None:
    responses = FakeResponses()
    classifier = llm.OpenAIClassifier(tmp_path, model="test-model", client=SimpleNamespace(responses=responses))
    first = classifier.classify("page 1", "To: Megan Smith", ["Known Person"], ["Public Fund"])
    second = classifier.classify("page 1", "To: Megan Smith", ["Known Person"], ["Public Fund"])
    assert first == second and len(responses.calls) == 1
    call = responses.calls[0]
    assert call["store"] is False
    assert call["model"] == "test-model"
    assert call["text_format"] is llm.LlmFindings
    assert "To: Megan Smith" in call["input"] and "Known Person" in call["input"]
