"""Inspect or explicitly resume a reviewed WTARG canonical catch-up; default is read-only."""

import argparse
import json
from pathlib import Path

from cloudflare.cutover_store import run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true")
    action.add_argument("--rollback", action="store_true")
    parser.add_argument("--max-batches", type=int)
    args = parser.parse_args()
    print(json.dumps(run(args.package, apply=args.apply, rollback=args.rollback,
                         max_batches=args.max_batches), indent=2))


if __name__ == "__main__":
    main()
