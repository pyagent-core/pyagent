"""The command line: every command, every exit code, and what is never printed."""

from __future__ import annotations

import io
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("langgraph")

from pyagent_conformance import cli
from pyagent_conformance.schema import SCHEMAS

PACKAGE = Path(__file__).parent.parent
EXAMPLES = PACKAGE / "examples" / "governed-effect"
PAYMENT = str(EXAMPLES / "payment-allowed.yaml")
CRASH = str(EXAMPLES / "crash-after-commit.yaml")


def invoke(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


@pytest.fixture(scope="module")
def outputs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("run")
    code, _, _ = invoke("run", CRASH, "-o", str(directory), "-q")
    assert code == 0
    return directory


class TestValidate:
    def test_a_good_scenario_is_ok(self) -> None:
        code, out, _ = invoke("validate", PAYMENT)
        assert code == 0
        assert "payment-allowed (behavior, 5 assertion(s))" in out

    def test_every_bad_file_is_reported_and_exit_is_two(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("api_version: pyagent/conformance/v1\nmode: nonsense\n")
        code, out, err = invoke("validate", PAYMENT, str(bad))
        assert code == 2
        assert "payment-allowed" in out
        assert f"{bad}: invalid" in err

    def test_a_missing_file_is_invalid_not_a_crash(self, tmp_path: Path) -> None:
        code, _, err = invoke("validate", str(tmp_path / "nope.yaml"))
        assert code == 2
        assert "invalid" in err

    def test_quiet_prints_nothing_on_success(self) -> None:
        assert invoke("validate", "-q", PAYMENT)[:2] == (0, "")


class TestRun:
    def test_a_passing_run_exits_zero_and_prints_the_verdicts(self) -> None:
        code, out, _ = invoke("run", PAYMENT)
        assert code == 0
        assert "PASS  CONF-EFF-001 [native]" in out
        assert "langgraph ~ native: same behavior" in out
        assert "11 passed, 0 failed" in out
        assert "\033[" not in out  # no colour when not a terminal

    def test_it_writes_every_report(self, outputs: Path) -> None:
        names = {p.name for p in outputs.iterdir()}
        assert {"report.json", "report.md", "junit.xml", "evidence"} <= names

    @pytest.mark.parametrize(
        ("format_", "marker"),
        [("json", '"report_version"'), ("markdown", "# Conformance"), ("junit", "<testsuites")],
    )
    def test_each_format_prints_only_that_document(self, format_: str, marker: str) -> None:
        code, out, _ = invoke("run", PAYMENT, "-f", format_)
        assert code == 0
        assert marker in out
        assert "wrote" not in out

    def test_quiet_still_prints_a_requested_format(self) -> None:
        _, out, _ = invoke("run", PAYMENT, "-f", "json", "-q")
        json.loads(out)

    def test_the_runtimes_can_be_narrowed(self) -> None:
        code, out, _ = invoke("run", PAYMENT, "-a", "native")
        assert code == 0
        assert "langgraph" not in out

    def test_a_runtime_that_is_not_installed_is_exit_three(self) -> None:
        code, out, err = invoke("run", PAYMENT, "-a", "ghost")
        assert code == 3
        assert "nothing could be judged" in err
        assert "not judged: the adapter is not installed" in out

    def test_one_missing_runtime_is_exit_three_though_the_others_pass(self) -> None:
        code, out, _ = invoke("run", PAYMENT, "-a", "native", "-a", "ghost")
        assert code == 3
        assert "PASS  CONF-EFF-001 [native]" in out
        assert "ERROR ghost: the adapter is not installed" in out

    @pytest.mark.parametrize("format_", ["json", "junit", "markdown"])
    def test_saving_files_leaves_stdout_holding_only_the_document(
        self, format_: str, tmp_path: Path
    ) -> None:
        code, out, err = invoke(
            "run", PAYMENT, "-a", "native", "-f", format_, "-o", str(tmp_path / "out")
        )
        assert code == 0
        assert "wrote" not in out
        assert "wrote" in err
        if format_ == "json":
            json.loads(out)
        elif format_ == "junit":
            ET.fromstring(out)

    def test_an_invalid_scenario_is_exit_two(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.yaml"
        bad.write_text("not: a scenario\n")
        code, _, err = invoke("run", str(bad))
        assert code == 2
        assert "invalid" in err

    def test_a_bad_timeout_is_exit_two(self) -> None:
        code, _, err = invoke("run", PAYMENT, "--timeout", "0")
        assert code == 2
        assert "--timeout" in err

    def test_a_runtime_the_scenario_excludes_is_exit_two(self, tmp_path: Path) -> None:
        text = (
            Path(PAYMENT)
            .read_text()
            .replace("subject:", "adapters:\n  include: [native]\nsubject:")
        )
        path = tmp_path / "narrow.yaml"
        path.write_text(text)
        code, _, err = invoke("run", str(path), "-a", "langgraph")
        assert code == 2
        assert "not in the scenario's adapters" in err

    def test_a_non_conforming_runtime_is_exit_one(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.syspath_prepend(str(Path(__file__).parent))
        from pyagent_conformance import runner

        original = runner.run_scenario

        def broken(loaded: Any, **kwargs: Any) -> Any:
            return original(
                loaded,
                runtimes={"native": "governed_worker:duplicate_effect"},
                python_path=(Path(__file__).parent,),
                **kwargs,
            )

        monkeypatch.setattr(cli, "run_scenario", broken)
        code, out, _ = invoke("run", PAYMENT, "-a", "native")
        assert code == 1
        assert "FAIL  CONF-EFF-001" in out

    def test_a_harness_crash_is_exit_three_and_debug_shows_why(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def explode(loaded: Any, **kwargs: Any) -> Any:
            raise RuntimeError("secret-token-123 is in the message")

        monkeypatch.setattr(cli, "run_scenario", explode)
        code, _, err = invoke("run", PAYMENT)
        assert code == 3
        assert "Traceback" not in err
        code, _, err = invoke("run", PAYMENT, "--debug")
        assert code == 3
        assert "Traceback" in err

    def test_a_runtime_that_cannot_start_is_exit_three(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from pyagent_conformance import runner

        original = runner.run_scenario
        monkeypatch.setattr(
            cli,
            "run_scenario",
            lambda loaded, **kw: original(loaded, runtimes={"ghost": "no_such_module:run"}, **kw),
        )
        code, out, _ = invoke("run", PAYMENT, "-a", "ghost")
        assert code == 3
        assert "ERROR ghost: the runtime could not be started" in out

    def test_colour_only_on_a_terminal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Tty(io.StringIO):
            def isatty(self) -> bool:
                return True

        out = Tty()
        assert cli.main(["run", PAYMENT, "-a", "native"], out=out, err=io.StringIO()) == 0
        assert "\033[32m" in out.getvalue()
        out = Tty()
        cli.main(["run", PAYMENT, "-a", "native", "--no-color"], out=out, err=io.StringIO())
        assert "\033[" not in out.getvalue()


class TestCompare:
    def test_equivalent_evidence_exits_zero(self, outputs: Path) -> None:
        code, out, _ = invoke(
            "compare",
            str(outputs / "evidence/native.json"),
            str(outputs / "evidence/langgraph.json"),
        )
        assert code == 0
        assert "native ~ langgraph: same behavior" in out

    def test_json_output(self, outputs: Path) -> None:
        a, b = (str(outputs / f"evidence/{n}.json") for n in ("native", "langgraph"))
        _, out, _ = invoke("compare", a, b, "-f", "json")
        assert json.loads(out)["equivalent"] is True

    def test_different_behavior_exits_one(self, outputs: Path, tmp_path: Path) -> None:
        from pyagent_conformance.loader import load_scenario
        from pyagent_conformance.runner import run_scenario

        run_scenario(
            load_scenario(CRASH),
            runtimes={"edited": "governed_worker:skips_journal"},
            python_path=(Path(__file__).parent,),
            output_dir=tmp_path,
        )
        code, out, _ = invoke(
            "compare", str(outputs / "evidence/native.json"), str(tmp_path / "evidence/edited.json")
        )
        assert code == 1
        assert "DIFFERENT behavior" in out
        assert "effects:" in out

    def test_evidence_that_was_edited_is_refused(self, outputs: Path, tmp_path: Path) -> None:
        data = json.loads((outputs / "evidence/native.json").read_text())
        data["events"] = data["events"][:-1]
        edited = tmp_path / "edited.json"
        edited.write_text(json.dumps(data))
        code, _, err = invoke("compare", str(edited), str(edited))
        assert code == 2
        assert "not a valid EvidenceBundle" in err

    def test_evidence_for_different_scenarios_is_a_usage_error(
        self, outputs: Path, tmp_path: Path
    ) -> None:
        run = tmp_path / "other"
        invoke("run", PAYMENT, "-o", str(run), "-q", "-a", "native")
        code, _, err = invoke(
            "compare", str(outputs / "evidence/native.json"), str(run / "evidence/native.json")
        )
        assert code == 2
        assert "different scenarios" in err

    @pytest.mark.parametrize("content", ["not json", "[1, 2]", '{"api_version": "x"}'])
    def test_a_file_that_is_not_evidence_is_exit_two(self, tmp_path: Path, content: str) -> None:
        bad = tmp_path / "bad.json"
        bad.write_text(content)
        code, _, err = invoke("compare", str(bad), str(bad))
        assert code == 2
        assert str(bad) in err

    def test_a_missing_file_is_exit_two(self, tmp_path: Path) -> None:
        code, _, err = invoke("compare", str(tmp_path / "a.json"), str(tmp_path / "b.json"))
        assert code == 2
        assert "a.json" in err


class TestInspect:
    def test_evidence_is_summarized_without_payloads(self, outputs: Path) -> None:
        code, out, _ = invoke("inspect", str(outputs / "evidence/native.json"))
        assert code == 0
        assert "10 event(s)" in out
        assert "unavailable: agents, intent, state, usage" in out
        assert "1.00" not in out  # the payment amount is never printed

    def test_a_report_is_summarized(self, outputs: Path) -> None:
        code, out, _ = invoke("inspect", str(outputs / "report.json"))
        assert code == 0
        assert "10 passed" in out
        assert "1 pairwise comparison(s)" in out

    def test_a_report_with_an_unjudged_runtime(self, tmp_path: Path) -> None:
        run = tmp_path / "ghost"
        invoke("run", PAYMENT, "-o", str(run), "-q", "-a", "native", "-a", "ghost")
        _, out, _ = invoke("inspect", str(run / "report.json"))
        assert "runtime ghost: not judged" in out

    def test_a_large_file_is_refused(self, monkeypatch: pytest.MonkeyPatch, outputs: Path) -> None:
        monkeypatch.setattr(cli, "MAX_FILE_BYTES", 10)
        code, _, err = invoke("inspect", str(outputs / "report.json"))
        assert code == 2
        assert "larger than" in err


class TestProbesAndSchema:
    def test_probes_lists_what_can_be_tested(self) -> None:
        code, out, _ = invoke("probes")
        assert code == 0
        assert "langgraph (LangGraphProbe)" in out
        assert "native (pyagent_conformance.governed.native:run)" in out

    @pytest.mark.parametrize("kind", sorted(SCHEMAS))
    def test_each_schema_is_printed(self, kind: str) -> None:
        code, out, _ = invoke("schema", kind)
        assert code == 0
        assert json.loads(out)["$schema"].startswith("https://json-schema.org")


class TestUsage:
    def test_no_command_is_exit_two(self) -> None:
        code, _, err = invoke()
        assert code == 2
        assert "pyagent-conformance:" in err

    def test_an_unknown_command_is_exit_two(self) -> None:
        assert invoke("frobnicate")[0] == 2

    def test_an_unknown_format_is_exit_two(self) -> None:
        assert invoke("run", PAYMENT, "-f", "pdf")[0] == 2

    def test_help_and_version_exit_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert invoke("--help")[0] == 0
        assert invoke("--version")[0] == 0
        assert "pyagent-conformance" in capsys.readouterr().out

    def test_an_unexpected_error_is_exit_three_and_hides_the_trace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(cli._COMMANDS, "probes", lambda a, c: 1 / 0)
        code, _, err = invoke("probes")
        assert code == 3
        assert "unexpected ZeroDivisionError" in err
        assert "Traceback" not in err

    def test_it_runs_as_a_module(self) -> None:
        import subprocess

        done = subprocess.run(
            [sys.executable, "-m", "pyagent_conformance.cli", "validate", PAYMENT],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0
