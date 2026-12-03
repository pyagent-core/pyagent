"""Runner for the doc-snippet test (tests/test_docs_accuracy.py).

Usage::

    PYTHONPATH=src python3 tests/doc_snippet_runner.py docs/phase-2-registration.md
    PYTHONPATH=src python3 tests/doc_snippet_runner.py docs/phase-3-durability.md \\
        --live-postgres-dsn "host=127.0.0.1 dbname=swarm_test ..."

Extracts every ```python fenced block from the Markdown file and
executes them in order in one shared namespace (later blocks may
build on earlier ones, as a reader would). Blocks whose first line
is ``# requires-live: postgres`` run only when
``--live-postgres-dsn`` is given (the DSN is also exported as
``PYAGENT_SWARM_PG_DSN`` for blocks that read it); otherwise they
are skipped with a note. Blocks whose first line is
``# doc-test: skip: <reason>`` are skipped with the reason.

Exits 0 when every executed block ran clean, 1 with the failing
block number and traceback otherwise. Prints a one-line summary.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import traceback

BLOCK_RE = re.compile(r"^```python[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)


def extract_blocks(text: str) -> list[str]:
    """Fenced ```python blocks, in file order."""
    return [match.group(1) for match in BLOCK_RE.finditer(text)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a doc file's Python blocks.")
    parser.add_argument("path", help="Markdown file to check.")
    parser.add_argument(
        "--live-postgres-dsn",
        default=None,
        help="Postgres DSN; enables blocks tagged requires-live: postgres.",
    )
    args = parser.parse_args(argv)
    with open(args.path, encoding="utf-8") as handle:
        blocks = extract_blocks(handle.read())
    namespace: dict[str, object] = {"__name__": "__main__"}
    ran = 0
    skipped: list[str] = []
    if args.live_postgres_dsn:
        os.environ["PYAGENT_SWARM_PG_DSN"] = args.live_postgres_dsn
    for index, block in enumerate(blocks, start=1):
        first_line = block.strip().splitlines()[0].strip() if block.strip() else ""
        if first_line.startswith("# requires-live:"):
            service = first_line[len("# requires-live:"):].strip()
            if service == "postgres" and not args.live_postgres_dsn:
                skipped.append(f"block {index} (needs live postgres)")
                continue
        if first_line.startswith("# doc-test: skip:"):
            skipped.append(
                f"block {index} ({first_line[len('# doc-test: skip:'):].strip()})"
            )
            continue
        try:
            compiled = compile(block, f"{args.path}#block-{index}", "exec")
            exec(compiled, namespace)
        except Exception:
            print(f"FAIL {args.path} block {index}:", file=sys.stderr)
            traceback.print_exc()
            return 1
        ran += 1
    summary = f"OK {args.path}: {ran} block(s) ran"
    if skipped:
        summary += f", {len(skipped)} skipped: {', '.join(skipped)}"
    print(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
