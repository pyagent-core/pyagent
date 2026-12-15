"""Reports a run produces."""

from pyagent_conformance.reports.json_report import (
    EVIDENCE_DIR,
    JUNIT_FILE,
    MARKDOWN_FILE,
    REPORT_FILE,
    evidence_filename,
    evidence_json,
    report_json,
    write_outputs,
)
from pyagent_conformance.reports.junit import report_junit
from pyagent_conformance.reports.markdown import report_markdown

__all__ = [
    "EVIDENCE_DIR",
    "JUNIT_FILE",
    "MARKDOWN_FILE",
    "REPORT_FILE",
    "evidence_filename",
    "evidence_json",
    "report_json",
    "report_junit",
    "report_markdown",
    "write_outputs",
]
