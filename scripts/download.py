#!/usr/bin/env python3
"""Step 1: download every configured folder from the SOURCE federation into data/<namespace>/.

Before anything is downloaded, every folder in the config is checked to exist in
the source; if any is missing the run stops. Each folder is then re-downloaded
from scratch: an existing data/<namespace>/<folder> is deleted first.

    uv run scripts/download.py [--use-token] [--only FOLDER ...] [--dry-run]
"""

import os
import sys
from pathlib import Path

from pelican_common import (
    DATA_DIR,
    Item,
    base_parser,
    check_folders_exist,
    load_config,
    log,
    log_dry_run,
    make_fs,
    read_token,
    remote_files,
    rmtree_if_exists,
    select_folders,
    setup_logging,
    summarize,
    transfer_items,
)


def main() -> int:
    args = base_parser(__doc__.splitlines()[0]).parse_args()
    cfg = load_config(args.config, need=("source",))
    folders = select_folders(cfg, args.only)
    token = read_token() if args.use_token else None
    logfile, manifest = setup_logging("download")
    log.info("Downloading %d folder(s) from %s into %s",
             len(folders), cfg.source.url(), cfg.source.local_dir())
    log.info("Authentication: %s", "BEARER_TOKEN" if token
             else "none given (pelicanfs may ask for a browser login)")
    if args.dry_run:
        log.warning("DRY RUN: listing what would be transferred; nothing will be copied")

    fs = make_fs(cfg.source, token)
    # Verify every configured folder exists before touching data/ or downloading.
    check_folders_exist(fs, cfg.source, folders)

    def get(item: Item, cb) -> None:
        # Download to <name>.part and rename, so data/ never holds a half-written file
        # under its real name.
        part = item.dst + ".part"
        os.makedirs(os.path.dirname(item.dst), exist_ok=True)
        try:
            fs.get_file(item.src, part, callback=cb)
            os.replace(part, item.dst)
        finally:
            if os.path.exists(part):
                os.remove(part)

    def local_size(item: Item) -> int:
        return os.path.getsize(item.dst)

    results: dict[str, list[str]] = {}
    DATA_DIR.mkdir(exist_ok=True)
    for i, folder in enumerate(folders, 1):
        src = cfg.source.path(folder)
        dest = cfg.source.local_dir(folder)
        log.info("-" * 60)
        log.info("[%d/%d] %s -> %s", i, len(folders), cfg.source.url(folder), dest)
        try:
            files = remote_files(fs, src)
            if not files:
                log.warning("%s: source folder is empty", folder)
            items = [Item(rel, f"{src}/{rel}", str(dest / Path(rel)), size)
                     for rel, size in sorted(files.items())]
            if args.dry_run:
                log_dry_run(folder, items, manifest)
                results[folder] = []
                continue
            rmtree_if_exists(dest)
            results[folder] = transfer_items(
                folder, items, get, None if args.no_size_check else local_size, manifest,
                jobs=args.jobs, retries=args.retries, interval=args.progress_interval)
        except Exception as exc:  # noqa: BLE001 - log and move on to the next folder
            log.exception("%s: unexpected error", folder)
            results[folder] = [f"{folder}: {type(exc).__name__}: {exc}"]

    return summarize(results, logfile, manifest, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
