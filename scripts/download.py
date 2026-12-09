#!/usr/bin/env python3
"""Step 1: generate a bash script that downloads every configured SOURCE folder.

This script does not download anything itself. It:
  1. checks that every folder in the config exists in the source (stops if not),
  2. lists every file in those folders (with pelicanfs: `pelican object ls -r`
     in pelican 26.0.2 fails on folders whose names contain spaces or '%'),
  3. writes generated/download-<timestamp>.sh: one
     `pelican object get <source> <target>` line per file, with targets under
     data/<namespace>/<folder>/..., plus a CSV of the planned files.

Run the generated script yourself afterwards; pelican handles the token itself:

    uv run scripts/download.py [--only FOLDER ...]
    bash generated/download-<timestamp>.sh
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

from pelican_common import (
    DEFAULT_CONFIG,
    GENERATED_DIR,
    REPO_ROOT,
    Plan,
    check_folders_exist,
    cli_url,
    human_bytes,
    load_config,
    log,
    make_fs,
    remote_files,
    select_folders,
    setup_logging,
    write_transfer_script,
)

DESCRIPTION = "Generate a bash script that downloads every configured SOURCE folder."


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=DESCRIPTION)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                    help=f"config file (default: {DEFAULT_CONFIG.relative_to(REPO_ROOT)})")
    ap.add_argument("--only", nargs="+", metavar="FOLDER",
                    help="include only these folders from the config")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config(args.config, need=("source",))
    folders = select_folders(cfg.folders, args.only)
    logfile = setup_logging("download-plan")
    log.info("Planning download of %d folder(s) from %s into %s",
             len(folders), cfg.source.url(), cfg.source.local_dir())

    fs = make_fs(cfg.source)
    # Verify every configured folder exists before listing anything.
    check_folders_exist(fs, cfg.source, folders)

    plan: Plan = []
    problems: list[str] = []
    for i, folder in enumerate(folders, 1):
        log.info("[%d/%d] listing %s", i, len(folders), cfg.source.url(folder))
        try:
            files = remote_files(fs, cfg.source.path(folder))
        except Exception as exc:  # noqa: BLE001 - log and move on to the next folder
            log.error("%s: listing failed: %s: %s", folder, type(exc).__name__, exc)
            problems.append(folder)
            continue
        if not files:
            log.warning("%s: source folder is empty", folder)
        local = cfg.source.local_dir(folder).relative_to(REPO_ROOT)
        entries = [(cli_url(cfg.source, folder, rel), (local / rel).as_posix(), size)
                   for rel, size in sorted(files.items())]
        log.info("%s: %d file(s), %s", folder, len(entries),
                 human_bytes(sum(s for _, _, s in entries)))
        plan.append((folder, entries))

    GENERATED_DIR.mkdir(exist_ok=True)
    script = GENERATED_DIR / f"download-{datetime.now():%Y%m%d-%H%M%S}.sh"
    write_transfer_script(script, "get", [f"Source:  {cfg.source.url()}"], plan)

    n = sum(len(e) for _, e in plan)
    log.info("=" * 60)
    log.info("Script:  %s  (%d file(s), %s)", script.relative_to(REPO_ROOT), n,
             human_bytes(sum(s for _, e in plan for _, _, s in e)))
    log.info("Listing: %s", script.with_name(script.stem + "-files.csv").relative_to(REPO_ROOT))
    log.info("Log:     %s", logfile.relative_to(REPO_ROOT))
    if problems:
        log.error("Not in the script (listing failed): %s", ", ".join(problems))
        return 1
    log.info("Run it with:  bash %s", script.relative_to(REPO_ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
