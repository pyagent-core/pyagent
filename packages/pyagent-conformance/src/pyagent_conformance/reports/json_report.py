"""The JSON report and evidence files a run leaves behind."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from pyagent_conformance.models import ConformanceReport, EvidenceBundle

REPORT_FILE = "report.json"
MARKDOWN_FILE = "report.md"
JUNIT_FILE = "junit.xml"
EVIDENCE_DIR = "evidence"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def report_json(report: ConformanceReport) -> str:
    """The report as stable, human-readable JSON."""
    return json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def evidence_json(bundle: EvidenceBundle) -> str:
    return json.dumps(bundle.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"


def evidence_filename(adapter_name: str) -> str:
    """A file name for an adapter's evidence, safe whatever the adapter is called."""
    safe = _UNSAFE.sub("_", adapter_name).lstrip(".") or "adapter"
    if safe != adapter_name:
        safe += "-" + hashlib.sha256(adapter_name.encode()).hexdigest()[:8]
    return f"{EVIDENCE_DIR}/{safe}.json"


def write_outputs(
    directory: Path, report: ConformanceReport, bundles: dict[str, EvidenceBundle]
) -> list[Path]:
    """Write the evidence files and the reports, and return every path written."""
    from pyagent_conformance.reports.junit import report_junit
    from pyagent_conformance.reports.markdown import report_markdown

    written = []
    for name, bundle in sorted(bundles.items()):
        path = directory / evidence_filename(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(evidence_json(bundle), encoding="utf-8")
        written.append(path)
    directory.mkdir(parents=True, exist_ok=True)
    for file, text in (
        (REPORT_FILE, report_json(report)),
        (MARKDOWN_FILE, report_markdown(report)),
        (JUNIT_FILE, report_junit(report)),
    ):
        path = directory / file
        path.write_text(text, encoding="utf-8")
        written.append(path)
    return written
