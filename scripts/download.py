#!/usr/bin/env python3
"""Step 1: generate a bash script that downloads every configured SOURCE folder.

This script does not download anything itself. It:
  1. checks that every folder in the config exists in the source (stops if not),
  2. lists every file in those folders (with pelicanfs: `pelican object ls -r`
     in pelican 26.0.2 fails on folders whose names contain spaces or '%'),
  3. asks the federation's director where each file is served (its origin
     URL), and
  4. writes generated/download-<timestamp>.sh: one
     `fetch <origin url> <target> <size>` line per file (curl, no pelican
     client and no caches), with targets under data/<namespace>/<folder>/...,
     plus a CSV of the planned files.

The pelican client and the caches can't fetch names containing '%'; the origin
serves them when the path is encoded once. Run the generated script yourself:

    uv run scripts/download.py [--only FOLDER ...]
    bash generated/download-<timestamp>.sh
"""

import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from pelican_common import (
    DEFAULT_CONFIG,
    GENERATED_DIR,
    REPO_ROOT,
    Plan,
    FETCH,
    check_folders_exist,
    director_url,
    human_bytes,
    load_config,
    log,
    make_fs,
    origin_url,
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
    ap.add_argument("--lookups", type=int, default=8, metavar="N",
                    help="parallel director lookups (default: 8)")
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
    try:
        director = director_url(cfg.source)
    except Exception as exc:  # noqa: BLE001
        sys.exit(f"Cannot find the director for {cfg.source.federation}: {exc}")
    log.info("Director: %s", director)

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
        rels = sorted(files)
        try:
            with ThreadPoolExecutor(max(1, args.lookups)) as pool:
                urls = list(pool.map(lambda rel: origin_url(director, cfg.source.path(folder, rel)),
                                     rels))
        except RuntimeError as exc:
            log.error("%s: origin lookup failed: %s", folder, exc)
            problems.append(folder)
            continue
        origins = sorted({u.split("/", 3)[2] for u in urls})
        entries = [(url, (local / rel).as_posix(), files[rel]) for rel, url in zip(rels, urls)]
        log.info("%s: %d file(s), %s, from %s", folder, len(entries),
                 human_bytes(sum(s for _, _, s in entries)), ", ".join(origins) or "-")
        plan.append((folder, entries))

    GENERATED_DIR.mkdir(exist_ok=True)
    script = GENERATED_DIR / f"download-{datetime.now():%Y%m%d-%H%M%S}.sh"
    write_transfer_script(script, FETCH, [f"Source:  {cfg.source.url()}"], plan, "download.py")

    n = sum(len(e) for _, e in plan)
    log.info("=" * 60)
    log.info("Script:  %s  (%d file(s), %s)", script.relative_to(REPO_ROOT), n,
             human_bytes(sum(s for _, e in plan for _, _, s in e)))
    log.info("Listing: %s", script.with_name(script.stem + "-files.csv").relative_to(REPO_ROOT))
    log.info("Log:     %s", logfile.relative_to(REPO_ROOT))
    if problems:
        log.error("Not in the script (listing or origin lookup failed): %s", ", ".join(problems))
        return 1
    log.info("Run it with:  bash %s", script.relative_to(REPO_ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
