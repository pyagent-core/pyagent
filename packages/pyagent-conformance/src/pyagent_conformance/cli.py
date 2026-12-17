"""``pyagent-conformance``: run scenarios against runtimes and read the evidence.

Exit codes, the same for every command:

====  =====================================================================
0     everything conformed (or the input is valid)
1     a runtime did not conform, or two runtimes behave differently
2     a scenario or file is invalid, or the command was used wrongly
3     the harness could not run: a runtime asked for could not be judged or
      failed to start, or nothing could be judged
====  =====================================================================

``run`` exits 1 when two runtimes are seen to behave differently. Evidence only
one of them could provide is reported, and fails ``compare``, but not ``run``:
an assertion is how a scenario demands evidence.

Nothing is printed that the report does not already hold: verdicts, messages
and counts. Never an output, a payload or a secret.
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from pydantic import ValidationError

from pyagent_conformance import __version__
from pyagent_conformance.comparison import compare_pair
from pyagent_conformance.loader import ScenarioError, load_scenario
from pyagent_conformance.models import ConformanceReport, EvidenceBundle
from pyagent_conformance.reports import report_json, report_junit, report_markdown
from pyagent_conformance.reports.text import STATUS_ORDER, clean
from pyagent_conformance.runner import MODES, ScenarioRun, run_scenario
from pyagent_conformance.schema import SCHEMAS, render_schema

if TYPE_CHECKING:
    from collections.abc import Sequence

EXIT_OK = 0
EXIT_NONCONFORMING = 1
EXIT_INVALID = 2
EXIT_HARNESS = 3

MAX_FILE_BYTES = 64 * 1024 * 1024
FORMATS = ("text", "json", "markdown", "junit")
_COLORS = {"pass": "32", "fail": "31", "error": "31", "warn": "33", "skip": "36"}


class UsageError(Exception):
    """The command was used wrongly or given a file it cannot use."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:
        raise UsageError(message)


class _Console:
    def __init__(self, out: TextIO, err: TextIO, *, color: bool, quiet: bool, debug: bool) -> None:
        self.out, self.err, self.color, self.quiet, self.debug = out, err, color, quiet, debug

    def say(self, text: str = "") -> None:
        if not self.quiet:
            print(text, file=self.out)

    def data(self, text: str) -> None:
        """Requested output: printed even when ``--quiet``."""
        print(text.rstrip("\n"), file=self.out)

    def warn(self, text: str) -> None:
        print(text, file=self.err)

    def paint(self, status: str, text: str) -> str:
        return f"\033[{_COLORS[status]}m{text}\033[0m" if self.color else text

    def trace(self) -> None:
        if self.debug:
            traceback.print_exc(file=self.err)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="pyagent-conformance",
        description="Check that agent runtimes behave as a scenario says they must.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    common = _Parser(add_help=False)
    common.add_argument("-q", "--quiet", action="store_true", help="print only what was asked for")
    common.add_argument("--no-color", action="store_true", help="never use colour")
    common.add_argument("--debug", action="store_true", help="show tracebacks for harness errors")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    validate = sub.add_parser("validate", parents=[common], help="check scenario files")
    validate.add_argument("scenarios", nargs="+", type=Path)

    run = sub.add_parser("run", parents=[common], help="run a scenario and judge each runtime")
    run.add_argument("scenario", type=Path)
    run.add_argument("-a", "--adapter", action="append", dest="adapters", metavar="NAME")
    run.add_argument("-o", "--output-dir", type=Path, help="write report and evidence here")
    run.add_argument("-f", "--format", choices=FORMATS, default="text")
    run.add_argument("--timeout", type=float, default=60.0, help="seconds allowed per runtime")

    compare = sub.add_parser(
        "compare", parents=[common], help="compare two saved evidence files by behavior"
    )
    compare.add_argument("left", type=Path)
    compare.add_argument("right", type=Path)
    compare.add_argument("-f", "--format", choices=("text", "json"), default="text")

    inspect = sub.add_parser(
        "inspect", parents=[common], help="summarize a report or evidence file"
    )
    inspect.add_argument("path", type=Path)

    sub.add_parser("probes", parents=[common], help="list the runtimes that can be tested here")

    schema = sub.add_parser("schema", parents=[common], help="print a JSON Schema")
    schema.add_argument("kind", choices=sorted(SCHEMAS))
    return parser


# ---------------------------------------------------------------------- helpers


def _read_json(path: Path) -> Any:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise UsageError(f"{path}: larger than {MAX_FILE_BYTES} bytes")
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise UsageError(f"{path}: {exc.strerror or exc}") from None
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise UsageError(f"{path}: not valid JSON") from None


def _load_model(path: Path, model: type[Any]) -> Any:
    try:
        return model.model_validate(_read_json(path))
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise UsageError(
            f"{path}: not a valid {model.__name__} ({where}: {first['msg']})"
        ) from None


def _result_line(console: _Console, status: str, code: str, adapter: str, message: str) -> str:
    return f"  {console.paint(status, status.upper().ljust(5))} {code} [{adapter}] {clean(message)}"


# ---------------------------------------------------------------------- commands


def _validate(args: argparse.Namespace, console: _Console) -> int:
    invalid = 0
    for path in args.scenarios:
        try:
            loaded = load_scenario(path)
        except ScenarioError as exc:
            invalid += 1
            console.warn(f"{path}: invalid")
            for problem in exc.problems:
                console.warn(f"  {clean(str(problem))}")
            continue
        console.say(
            f"{path}: ok — {loaded.scenario.metadata.id} "
            f"({loaded.scenario.mode}, {len(loaded.scenario.assertions)} assertion(s))"
        )
    return EXIT_INVALID if invalid else EXIT_OK


def _render_run(run: ScenarioRun, console: _Console) -> str:
    report = run.report
    lines = [f"{report.scenario.title or report.scenario.scenario_id}"]
    for adapter in report.adapters:
        note = "" if adapter.supported else f" — not judged: {clean(adapter.reason)}"
        lines.append(f"runtime {adapter.name} {adapter.version or ''}".rstrip() + note)
    ranked = sorted(report.assertions, key=lambda a: (STATUS_ORDER.index(a.status), a.code))
    lines += [_result_line(console, a.status, a.code, a.adapter_name, a.message) for a in ranked]
    for pair in report.pairwise_comparisons:
        verdict = "same behavior" if pair.equivalent else "DIFFERENT behavior"
        lines.append(f"  {pair.left} ~ {pair.right}: {verdict}")
        lines += [f"    {d.category}: {clean(d.message)}" for d in pair.divergences]
    for name, why in sorted(run.errors.items()):
        lines.append(f"  {console.paint('error', 'ERROR')} {name}: {clean(why)}")
    s = report.summary
    lines.append(
        f"{s.passed} passed, {s.failed} failed, {s.errored} errored, "
        f"{s.warned} warned, {s.skipped} skipped"
    )
    return "\n".join(lines)


def _run(args: argparse.Namespace, console: _Console) -> int:
    if args.timeout <= 0:
        raise UsageError("--timeout must be greater than zero")
    try:
        loaded = load_scenario(args.scenario)
    except ScenarioError as exc:
        console.warn(f"{args.scenario}: invalid")
        for problem in exc.problems:
            console.warn(f"  {clean(str(problem))}")
        return EXIT_INVALID
    if loaded.scenario.mode not in MODES:  # pragma: no cover - the model allows only these
        raise UsageError(f"unsupported scenario mode {loaded.scenario.mode!r}")
    allowed = loaded.scenario.adapters
    if args.adapters and allowed.include:
        unknown = sorted(set(args.adapters) - set(allowed.include))
        if unknown:
            raise UsageError(
                f"{', '.join(unknown)} not in the scenario's adapters ({', '.join(allowed.include)})"
            )
    try:
        run = run_scenario(
            loaded,
            only=tuple(args.adapters) if args.adapters else None,
            timeout=args.timeout,
            output_dir=args.output_dir,
        )
    except Exception as exc:
        console.warn(f"the harness failed: {type(exc).__name__}: {clean(str(exc))}")
        console.trace()
        return EXIT_HARNESS

    if args.format == "json":
        console.data(report_json(run.report))
    elif args.format == "markdown":
        console.data(report_markdown(run.report))
    elif args.format == "junit":
        console.data(report_junit(run.report))
    else:
        console.say(_render_run(run, console))
    if args.output_dir:
        note = f"wrote {len(run.files)} file(s) to {args.output_dir}"
        if args.format == "text":
            console.say(note)
        elif not console.quiet:
            console.warn(note)

    if not run.bundles:
        console.warn("nothing could be judged: no requested runtime ran")
    if run.errors or not run.bundles:
        return EXIT_HARNESS
    return EXIT_OK if run.passed else EXIT_NONCONFORMING


def _compare(args: argparse.Namespace, console: _Console) -> int:
    left: EvidenceBundle = _load_model(args.left, EvidenceBundle)
    right: EvidenceBundle = _load_model(args.right, EvidenceBundle)
    if left.scenario_id != right.scenario_id:
        raise UsageError(
            f"the evidence is for different scenarios ({left.scenario_id}, {right.scenario_id})"
        )
    pair = compare_pair(left.adapter_name, left, right.adapter_name, right)
    if args.format == "json":
        console.data(json.dumps(pair.model_dump(mode="json"), indent=2, sort_keys=True))
    else:
        verdict = "same behavior" if pair.equivalent else "DIFFERENT behavior"
        console.data(f"{pair.left} ~ {pair.right}: {verdict}")
        for divergence in pair.divergences:
            console.data(f"  {divergence.category}: {clean(divergence.message)}")
    return EXIT_OK if pair.equivalent else EXIT_NONCONFORMING


def _inspect(args: argparse.Namespace, console: _Console) -> int:
    document = _read_json(args.path)
    if isinstance(document, dict) and "report_version" in document:
        report: ConformanceReport = _load_model(args.path, ConformanceReport)
        s = report.summary
        console.data(f"report for {report.scenario.scenario_id} ({report.scenario.digest})")
        for adapter in report.adapters:
            state = "judged" if adapter.supported else f"not judged: {clean(adapter.reason)}"
            console.data(f"  runtime {adapter.name}: {state}")
        console.data(
            f"  {s.passed} passed, {s.failed} failed, {s.errored} errored, "
            f"{s.warned} warned, {s.skipped} skipped"
        )
        console.data(f"  {len(report.pairwise_comparisons)} pairwise comparison(s)")
        return EXIT_OK
    bundle: EvidenceBundle = _load_model(args.path, EvidenceBundle)
    kinds: dict[str, int] = {}
    for event in bundle.events:
        kinds[event.kind.value] = kinds.get(event.kind.value, 0) + 1
    console.data(f"evidence for {bundle.scenario_id} from {bundle.adapter_name}")
    console.data(f"  digest {bundle.canonical_digest}")
    console.data(
        f"  {len(bundle.events)} event(s): "
        + ", ".join(f"{k} x{n}" for k, n in sorted(kinds.items()))
    )
    console.data(
        "  unavailable: " + (", ".join(sorted(c.value for c in bundle.unavailable)) or "nothing")
    )
    return EXIT_OK


def _probes(args: argparse.Namespace, console: _Console) -> int:
    from pyagent_conformance.probes import (
        discover_governed_runtimes,
        discover_probe_classes,
        installed_adapter_names,
    )

    probes = discover_probe_classes()
    console.data("blueprint adapters:")
    for name in installed_adapter_names():
        kind = probes[name].__name__ if name in probes else "GenericProbe"
        console.data(f"  {name} ({kind})")
    console.data("governed-effect runtimes:")
    for name, target in sorted(discover_governed_runtimes().items()):
        console.data(f"  {name} ({target})")
    return EXIT_OK


def _schema(args: argparse.Namespace, console: _Console) -> int:
    console.data(render_schema(args.kind))
    return EXIT_OK


_COMMANDS = {
    "validate": _validate,
    "run": _run,
    "compare": _compare,
    "inspect": _inspect,
    "probes": _probes,
    "schema": _schema,
}


def main(
    argv: Sequence[str] | None = None, *, out: TextIO | None = None, err: TextIO | None = None
) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    try:
        args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except UsageError as exc:
        print(f"pyagent-conformance: {exc}", file=err)
        return EXIT_INVALID
    except SystemExit as exc:  # --help and --version
        return int(exc.code or 0)
    color = not args.no_color and out.isatty()
    console = _Console(out, err, color=color, quiet=args.quiet, debug=args.debug)
    try:
        return _COMMANDS[args.command](args, console)
    except UsageError as exc:
        print(f"pyagent-conformance: {exc}", file=err)
        return EXIT_INVALID
    except Exception as exc:
        print(f"pyagent-conformance: unexpected {type(exc).__name__}: {clean(str(exc))}", file=err)
        console.trace()
        return EXIT_HARNESS


if __name__ == "__main__":
    sys.exit(main())
