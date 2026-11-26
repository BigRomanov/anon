"""A stand-in for the OpenAI classifier: it 'knows' the synthetic investors from the manifest."""

from __future__ import annotations

import json
from pathlib import Path

from anon.detect.llm import LlmFinding
from fixtures.synth import ADMINISTRATOR, BANK, FUND, GP


class StubClassifier:
    def __init__(self, manifest_path: Path) -> None:
        self.investors = json.loads(manifest_path.read_text())["investors"]
        self.calls: list[tuple[str, str]] = []

    def classify(self, label: str, text: str, known_private: list[str], known_public: list[str]) -> list[LlmFinding]:
        self.calls.append((label, text))
        findings = []

        def add(value: str, type: str, role: str | None, public: bool) -> None:
            if value in text:
                findings.append(LlmFinding(text=value, type=type, role=role, is_public=public,  # type: ignore[arg-type]
                                           confidence=0.95, reason="stub"))

        for inv in self.investors:
            add(f"{inv['given']} {inv['surname']}", "person", "investor", False)
            add(inv["trust"], "investing_entity", "investor", False)
            add(inv["street"], "address", "investor", False)
            add(inv["city_line"], "address", "investor", False)
        for org, role in ((FUND, "fund"), (GP, "gp"), (ADMINISTRATOR, "administrator"), (BANK, "bank")):
            add(org, "organization", role, True)
        return findings
