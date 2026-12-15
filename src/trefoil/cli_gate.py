"""Commands for the acceptance gate: ``trefoil gate baseline``."""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any

from trefoil import gatebaseline
from trefoil.exitcodes import EXIT_OK, EXIT_USAGE

_MAX_REPORT_BYTES = 50 * 1024 * 1024


def register(commands: Any) -> None:
    gate = commands.add_parser("gate", help="helpers for the acceptance gate")
    actions = gate.add_subparsers(dest="gate_command", required=True, metavar="ACTION")
    baseline = actions.add_parser(
        "baseline", help="write a starter baseline of known failing tests from a JUnit XML report")
    baseline.add_argument("--from", dest="source", required=True, metavar="JUNIT_XML",
                          help="the report whose failing tests are listed")
    baseline.add_argument("--out", metavar="FILE", help="write the baseline to FILE (default: print it); "
                                                        "an existing file is never overwritten")
    baseline.add_argument("--reason", default="", metavar="TEXT",
                          help="the reason written for every entry (default: empty, to be filled in by hand)")
    baseline.set_defaults(handler=_baseline)


def _baseline(ctx: Any) -> int:
    source = Path(ctx.args.source)
    try:
        if source.stat().st_size > _MAX_REPORT_BYTES:
            ctx.complain(f"trefoil: {ctx.args.source} is larger than 50 MB")
            return EXIT_USAGE
        root = ElementTree.parse(source).getroot()
    except OSError as exc:
        ctx.complain(f"trefoil: cannot read {ctx.args.source}: {exc.strerror or exc}")
        return EXIT_USAGE
    except ElementTree.ParseError as exc:
        ctx.complain(f"trefoil: {ctx.args.source} is not a readable JUnit XML report: {exc}")
        return EXIT_USAGE
    found = gatebaseline.cases(root)
    if not found:
        ctx.complain(f"trefoil: {ctx.args.source} has no test cases; a baseline never covers an empty report")
        return EXIT_USAGE
    today = ctx.services.clock().date()
    text, listed, left_out = gatebaseline.starter(found, today, ctx.args.reason.strip())
    if ctx.args.out:
        target = Path(ctx.args.out)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
        except FileExistsError:
            ctx.complain(f"trefoil: {ctx.args.out} exists; it is not overwritten (edit it, or choose another --out)")
            return EXIT_USAGE
        except OSError as exc:
            ctx.complain(f"trefoil: cannot write {ctx.args.out}: {exc.strerror or exc}")
            return EXIT_USAGE
        ctx.complain(f"baseline with {listed} known failure(s) written to {ctx.args.out}")
    else:
        ctx.say(text.rstrip("\n"))
    if left_out:
        ctx.complain(f"{left_out} test(s) with an error or a timeout were left out: a baseline never covers them")
    if listed and not ctx.args.reason.strip():
        ctx.complain("write a reason for every entry: the gate refuses a baseline entry without one")
    return EXIT_OK

