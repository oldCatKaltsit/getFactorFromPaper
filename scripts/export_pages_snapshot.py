"""CLI to export a sanitized static snapshot for GitHub Pages (docs/data/)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.pages_snapshot import (
    DEFAULT_PAGES_BRANCH,
    DEFAULT_REPO_URL,
    export_pages_snapshot,
    publish_pages_snapshot,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export sanitized GitHub Pages snapshot (docs/data/snapshot.json & factors_meta.csv)."
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=ROOT / "runs" / "state.sqlite",
        help="Path to SQLite state database (default: runs/state.sqlite)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "docs" / "data",
        help="Output directory for static data files (default: docs/data)",
    )
    parser.add_argument(
        "--repo-url",
        default=DEFAULT_REPO_URL,
        help="Public GitHub repository URL shown on the dashboard",
    )
    parser.add_argument(
        "--no-nojekyll",
        action="store_true",
        help="Skip creating docs/.nojekyll",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        default=False,
        help="Publish sanitized snapshot directly to dedicated Pages branch (default: gh-pages)",
    )
    parser.add_argument("--remote", default="origin", help="Git remote name (default: origin)")
    parser.add_argument(
        "--branch",
        default=DEFAULT_PAGES_BRANCH,
        help=f"Git branch to publish Pages snapshot (default: {DEFAULT_PAGES_BRANCH}; main/master forbidden)",
    )
    args = parser.parse_args(argv)

    if args.push:
        result = publish_pages_snapshot(
            args.db,
            ROOT,
            push=True,
            branch=args.branch,
            remote=args.remote,
            repo_url=args.repo_url,
        )
    else:
        result = export_pages_snapshot(
            args.db,
            args.out_dir,
            repo_url=args.repo_url,
            write_nojekyll=not args.no_nojekyll,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.push and result.get("sync_status") in (
        "git_error",
        "commit_failed",
        "push_failed",
        "protected_branch",
        "invalid_ref",
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
