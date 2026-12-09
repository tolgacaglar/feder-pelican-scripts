#!/usr/bin/env python3
"""Step 2: upload every configured folder from data/<source namespace>/ to the TARGET federation.

data/<source namespace>/<folder> is uploaded to <target federation><target namespace>/<folder>,
keeping the same layout. Writing normally needs a token: use --use-token.

    uv run scripts/upload.py --use-token [--only FOLDER ...] [--dry-run]
"""

import sys

from pelican_common import (
    Item,
    base_parser,
    load_config,
    local_files,
    log,
    log_dry_run,
    make_fs,
    read_token,
    select_folders,
    setup_logging,
    summarize,
    transfer_items,
)


def main() -> int:
    args = base_parser(__doc__.splitlines()[0]).parse_args()
    # The source namespace locates the staged files: data/<source namespace>/<folder>.
    cfg = load_config(args.config, need=("source", "target"))
    folders = select_folders(cfg, args.only)
    token = read_token() if args.use_token else None
    logfile, manifest = setup_logging("upload")
    assert manifest is not None
    log.info("Uploading %d folder(s) from %s to %s",
             len(folders), cfg.source.local_dir(), cfg.target.url())
    log.info("Authentication: %s", "BEARER_TOKEN" if token
             else "none given (pelicanfs may ask for a browser login)")
    if args.dry_run:
        log.warning("DRY RUN: listing what would be transferred; nothing will be copied")

    fs = make_fs(cfg.target, token)

    def put(item: Item, cb) -> None:
        fs.put_file(item.src, item.dst, callback=cb)

    def remote_size(item: Item) -> int:
        return int(fs.info(item.dst).get("size") or 0)

    results: dict[str, list[str]] = {}
    for i, folder in enumerate(folders, 1):
        src = cfg.source.local_dir(folder)
        dest = cfg.target.path(folder)
        log.info("-" * 60)
        log.info("[%d/%d] %s -> %s", i, len(folders), src, cfg.target.url(folder))
        try:
            if not src.is_dir():
                results[folder] = [f"{folder}: {src} does not exist (run download.py first)"]
                log.error(results[folder][0])
                continue
            files = local_files(src)
            if not files:
                log.warning("%s: local folder is empty", folder)
            items = [Item(rel, str(src / rel), f"{dest}/{rel}", size)
                     for rel, size in sorted(files.items())]
            if args.dry_run:
                log_dry_run(folder, items, manifest)
                results[folder] = []
                continue
            results[folder] = transfer_items(
                folder, items, put, None if args.no_size_check else remote_size, manifest,
                jobs=args.jobs, retries=args.retries, interval=args.progress_interval)
        except Exception as exc:  # noqa: BLE001 - log and move on to the next folder
            log.exception("%s: unexpected error", folder)
            results[folder] = [f"{folder}: {type(exc).__name__}: {exc}"]

    return summarize(results, logfile, manifest, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
