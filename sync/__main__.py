"""Command line entry point.

  python -m sync run             daily pipeline: scrape, match, queue proposals (no CRM writes)
  python -m sync run --dry-run   print what would be proposed, touch nothing
  python -m sync serve           review app on http://127.0.0.1:8765
  python -m sync status          queue counts
"""
import argparse
import sys
from pathlib import Path

from . import pipeline
from .store import Store


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python -m sync", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--fixtures", type=Path, help="folder with locations.json, accounts.json, contacts.json (offline)")
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8765)
    commands.add_parser("status")
    args = parser.parse_args()

    if args.command == "run":
        try:
            pipeline.run(dry_run=args.dry_run, fixtures=args.fixtures)
        except Exception:
            sys.exit(1)  # non-zero so cron / GitHub Actions flags the run
    elif args.command == "serve":
        from .app import serve as start
        start(args.port)
    else:
        counts = {}
        for proposal in Store().list_proposals():
            counts[proposal["status"]] = counts.get(proposal["status"], 0) + 1
        print(counts or "queue is empty; run `python -m sync run` first")


if __name__ == "__main__":
    main()
