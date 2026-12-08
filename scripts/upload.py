#!/usr/bin/env python3
"""Step 2: upload every configured folder from data/ to the TARGET federation.

data/<folder> is uploaded to <target federation><target namespace>/<folder>.
Needs BEARER_TOKEN with write access to the target namespace.

    .venv/bin/python scripts/upload.py [--only FOLDER ...] [--verify] [--dry-run]
"""

import sys

from pelican_common import (
    DATA_DIR,
    Progress,
    base_parser,
    human_bytes,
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
    cfg = load_config(args.config, need=("target",))
    folders = select_folders(cfg, args.only)
    token = read_token()
    logfile = setup_logging("upload")
    log.info("Uploading %d folder(s) from %s to %s%s",
             len(folders), DATA_DIR, cfg.target.federation, cfg.target.namespace)

    if args.dry_run:
        log.warning("DRY RUN: listing what would be transferred; nothing will be copied")
    results: dict[str, list[str]] = {}
    with token_file(token) as tok:
        for i, folder in enumerate(folders, 1):
            src = DATA_DIR / folder
            dest = cfg.target.url(folder)
            log.info("-" * 60)
            log.info("[%d/%d] %s -> %s", i, len(folders), src, dest)
            try:
                if not src.is_dir():
                    results[folder] = [f"{folder}: {src} does not exist (run download.py first)"]
                    log.error(results[folder][0])
                    continue

                cmd = ["object", "put", "-r", "-t", tok]
                if args.verify:
                    # Target reports a checksum of what it received; pelican compares it.
                    cmd += ["--require-checksum", "--checksum-algorithm", "md5"]
                progress = None
                if args.dry_run:
                    cmd.append("--dry-run")
                elif args.progress_interval > 0:
                    # Progress is measured by listing the target, so it advances
                    # as files complete (a file in flight isn't visible yet).
                    total = local_totals(src)
                    log.info("%s: %d file(s), %s to upload", folder, total[1],
                             human_bytes(total[0]))
                    progress = Progress(folder, lambda: remote_totals(dest, tok) or (0, 0),
                                        total, args.progress_interval)
                if not run_pelican([*cmd, str(src), dest], progress):
                    results[folder] = [f"{folder}: pelican put failed (see log)"]
                    continue
                if args.dry_run or (args.no_size_check and not args.verify):
                    results[folder] = []
                    continue
                results[folder] = verify_folder(src, cfg.target, folder, tok,
                                                args.verify, args.workers)
            except Exception as exc:  # noqa: BLE001 - log and move on to the next folder
                log.exception("%s: unexpected error", folder)
                results[folder] = [f"{folder}: {exc}"]

    return summarize(results, logfile, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
