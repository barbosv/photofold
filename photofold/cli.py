"""photofold command-line interface.

Usage:
    photofold SOURCE... DESTINATION [--mode move|copy] [--dry-run]
              [--visual] [--log PATH]
    photofold SOURCE... --output DESTINATION [same options]
"""

import argparse
import os
import sys
from datetime import datetime

from . import __version__
from .core import Runner, build_log_text, default_log_path


def build_parser():
    parser = argparse.ArgumentParser(
        prog="photofold",
        description="Organize photos and videos into YYYY/Mon folders, "
                    "trashing duplicates.",
    )
    parser.add_argument("paths", nargs="+", metavar="PATH",
                        help="one or more source folders followed by the "
                             "destination folder; with --output, all "
                             "positional paths are sources")
    parser.add_argument("-o", "--output", metavar="DESTINATION",
                        help="destination folder; every positional path "
                             "is then a source folder")
    parser.add_argument("--mode", choices=["move", "copy"], default="move",
                        help="move files (default) or copy them")
    parser.add_argument("--dry-run", action="store_true",
                        help="print planned operations without changing "
                             "anything; no log is written unless --log is given")
    parser.add_argument("--visual", action="store_true",
                        help="also treat images that are visually the same "
                             "photo (different format or compression) as "
                             "duplicates, keeping the best copy; needs the "
                             "macOS 'sips' tool")
    parser.add_argument("--log", metavar="PATH",
                        help="write the run log here instead of "
                             "<destination>/photofold-<timestamp>.log")
    parser.add_argument("--version", action="version",
                        version="photofold {}".format(__version__))
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.output:
        sources = args.paths
        destination = args.output
    else:
        if len(args.paths) < 2:
            print("photofold: expected at least a source and a destination",
                  file=sys.stderr)
            return 2
        sources = args.paths[:-1]
        destination = args.paths[-1]
    sources = [os.path.abspath(s) for s in sources]
    destination = os.path.abspath(destination)
    for source in sources:
        if not os.path.isdir(source):
            print("photofold: source is not a folder: {}".format(source),
                  file=sys.stderr)
            return 2
    if not args.dry_run:
        os.makedirs(destination, exist_ok=True)

    started = datetime.now()
    runner = Runner(sources, destination, mode=args.mode,
                    dry_run=args.dry_run, visual=args.visual)
    stats = runner.run()
    ended = datetime.now()

    log_text = build_log_text(sources, destination, args.mode, started,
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
