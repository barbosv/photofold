"""photofold command-line interface.

Usage:
    photofold SOURCE DESTINATION [--mode move|copy] [--dry-run] [--log PATH]
"""

import argparse
import os
import sys
from datetime import datetime

from . import __version__
from .core import Runner, build_log_text, check_layout, default_log_path


def build_parser():
    parser = argparse.ArgumentParser(
        prog="photofold",
        description="Organize photos and videos into YYYY/Mon folders, "
                    "trashing duplicates.",
    )
    parser.add_argument("source", help="folder to scan recursively")
    parser.add_argument("destination", help="folder to organize into "
                                            "(may be the same as source)")
    parser.add_argument("--mode", choices=["move", "copy"], default="move",
                        help="move files (default) or copy them")
    parser.add_argument("--dry-run", action="store_true",
                        help="print planned operations without changing "
                             "anything; no log is written unless --log is given")
    parser.add_argument("--log", metavar="PATH",
                        help="write the run log here instead of "
                             "<destination>/photofold-<timestamp>.log")
    parser.add_argument("--version", action="version",
                        version="photofold {}".format(__version__))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    source = os.path.abspath(args.source)
    destination = os.path.abspath(args.destination)
    if not os.path.isdir(source):
        print("photofold: source is not a folder: {}".format(source), file=sys.stderr)
        return 2
    try:
        check_layout(source, destination)
    except ValueError as exc:
        print("photofold: {}".format(exc), file=sys.stderr)
        return 2
    if not args.dry_run:
        os.makedirs(destination, exist_ok=True)

    started = datetime.now()
    runner = Runner(source, destination, mode=args.mode, dry_run=args.dry_run)
    stats = runner.run()
    ended = datetime.now()

    log_text = build_log_text(source, destination, args.mode, started,
                              runner.lines, stats)
    if args.log:
        log_path = args.log
    elif args.dry_run:
        log_path = None  # dry runs only log on explicit request
    else:
        log_path = default_log_path(destination, ended)
    if log_path:
        with open(log_path, "w", encoding="utf-8") as fh:
            fh.write(log_text)
    print(stats.summary_line())
    return 0


if __name__ == "__main__":
    sys.exit(main())
