#!/usr/bin/env python3
"""Step 1: download every configured folder from the SOURCE federation into data/.

Each folder is re-downloaded from scratch: an existing data/<folder> is deleted first.
Needs BEARER_TOKEN with read access to the source namespace.

    .venv/bin/python scripts/download.py [--only FOLDER ...] [--verify] [--dry-run]
"""

import shutil
import sys

from pelican_common import (
    DATA_DIR,
    Progress,
    base_parser,
    check_folders_exist,
    load_config,
    local_totals,
    log,
    read_token,
    remote_totals,
    run_pelican,
    select_folders,
    setup_logging,
    summarize,
    token_file,
    verify_folder,
)


def main() -> int:
    args = base_parser(__doc__.splitlines()[0]).parse_args()
    cfg = load_config(args.config, need=("source",))
    folders = select_folders(cfg, args.only)
    token = read_token()
    logfile = setup_logging("download")
    log.info("Downloading %d folder(s) from %s%s into %s",
             len(folders), cfg.source.federation, cfg.source.namespace, DATA_DIR)

    if args.dry_run:
        log.warning("DRY RUN: listing what would be transferred; nothing will be copied")
    results: dict[str, list[str]] = {}
    DATA_DIR.mkdir(exist_ok=True)
    with token_file(token) as tok:
        # Verify every configured folder exists before touching data/ or downloading.
        check_folders_exist(cfg.source, folders, tok)
        for i, folder in enumerate(folders, 1):
            src = cfg.source.url(folder)
            dest = DATA_DIR / folder
            log.info("-" * 60)
            log.info("[%d/%d] %s -> %s", i, len(folders), src, dest)
            try:
                if dest.exists() and not args.dry_run:
                    log.info("removing existing %s (re-download)", dest)
                    shutil.rmtree(dest)
                dest.parent.mkdir(parents=True, exist_ok=True)

                cmd = ["object", "get", "-r", "-t", tok]
                progress = None
                if args.dry_run:
                    cmd.append("--dry-run")
                elif args.progress_interval > 0:
                    total = remote_totals(src, tok)
                    if total:
                        log.info("%s: %d file(s) to download", folder, total[1])
                    else:
                        log.warning("%s: could not list source; progress without totals", folder)
                    progress = Progress(folder, lambda: local_totals(dest), total,
                                        args.progress_interval)
                if not run_pelican([*cmd, src, str(dest)], progress):
                    results[folder] = [f"{folder}: pelican get failed (see log)"]
                    continue
                if args.dry_run or (args.no_size_check and not args.verify):
                    results[folder] = []
                    continue
                results[folder] = verify_folder(dest, cfg.source, folder, tok,
                                                args.verify, args.workers)
            except Exception as exc:  # noqa: BLE001 - log and move on to the next folder
                log.exception("%s: unexpected error", folder)
                results[folder] = [f"{folder}: {exc}"]

    return summarize(results, logfile, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
