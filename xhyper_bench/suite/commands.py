"""Discover tests, compose author documents and expand verified export evidence."""

from pathlib import Path
from ..files import encoded
from ..reporting import read_snapshot, report
from .catalog import catalog, compose, PLACEMENTS


def add(sub):
    suite = sub.add_parser("suite", help="discover and compose resident diagnostics")
    cmd = suite.add_subparsers(dest="action", required=True)
    cmd.add_parser("list")
    make = cmd.add_parser("compose")
    make.add_argument("select", nargs="+", help="suite names or individual registered cases")
    make.add_argument("--placement", action="append", choices=PLACEMENTS)
    make.add_argument("--repeats", type=int, default=1)
    make.add_argument("--pages", choices=("default", "base"), default="base")
    make.add_argument("--out", type=Path, required=True)
    gl = cmd.add_parser("check-gl", help="replay the two fixed glmark2 scenes from local output")
    gl.add_argument("validation", type=Path)
    gl.add_argument("measurement", type=Path)
    analyze = cmd.add_parser("analyze")
    analyze.add_argument("directory", type=Path)


def dispatch(args):
    if args.action == "list":
        return catalog()
    if args.action == "compose":
        author = compose(args.select, args.placement or ["across"], args.repeats, int(args.pages == "base"))
        with args.out.open("xb") as f:
            f.write(encoded(author))
        return dict(cases=len(author["cases"]), rounds=len(author["blocks"]), out=str(args.out))
    if args.action == "check-gl":
        from .external import glmark

        return dict(
            scope="offline_output_only",
            values=glmark(args.validation.read_text(), args.measurement.read_text()),
        )
    from .adapter import checked

    snap = read_snapshot(args.directory)
    general = report([args.directory])["plans"][0]
    return dict(
        plan_id=general["plan_id"],
        analysis_set=general["analysis_set"],
        state=general["state"],
        cleanup_pending=general["cleanup_pending"],
        observations=general["observations"],
        attempts=[
            dict(
                attempt_id=a["attempt_id"],
                completed=a["completed"],
                cleanup=a["cleanup_state"],
                reason=a["reason_code"],
            )
            for a in snap["attempts"]
        ],
        details=[
            dict(attempt_id=aid, instance=key, verified=rows is not None, measurements=rows)
            for aid, key, rows in checked(snap, args.directory)
        ],
    )
