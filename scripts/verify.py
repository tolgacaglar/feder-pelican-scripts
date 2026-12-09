#!/usr/bin/env python3
"""Check downloaded files against the sizes from the source listing.

Reads the <script>-files.csv that download.py wrote next to a generated download
script (default: the newest generated/download-*.sh) and checks that every local
file exists and has exactly the size the source listing reported. This catches
missing files, truncated downloads and error messages saved in place of data,
whatever tool downloaded them. With --checksums it also compares the MD5 of
every correctly sized file with the MD5 the origin reports (`Digest` header);
this reads every local file and asks the origin once per file.

    uv run scripts/verify.py [--script generated/download-<time>.sh] [--only FOLDER ...] [--checksums]

If anything is wrong it writes, under generated/:
    verify-<time>-problems.csv   folder, source, local path, expected/actual size, problem
    retry-<time>.sh              download lines for just those files
and exits 1.
"""

import argparse
import base64
import csv
import hashlib
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from pelican_common import (
    DOWNLOAD_COMMANDS,
    FETCH,
    GENERATED_DIR,
    PELICAN_GET,
    REPO_ROOT,
    TOKEN_VAR,
    Plan,
    human_bytes,
    load_token,
    log,
    origin_md5,
    read_files_csv,
    read_transfer_script,
    select_folders,
    setup_logging,
    write_transfer_script,
)

DESCRIPTION = "Check downloaded files against the sizes from the source listing."
ERROR_PREFIXES = (b"[ERROR]", b"Unable to ")  # bodies seen from failing caches


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=DESCRIPTION)
    ap.add_argument("--script", type=Path,
                    help="download script whose files to check (default: newest generated/download-*.sh)")
    ap.add_argument("--only", nargs="+", metavar="FOLDER",
                    help="check only these folders from the download script")
    ap.add_argument("--checksums", action="store_true",
                    help="also compare MD5 checksums with the origin's (https sources only)")
    return ap.parse_args()


def newest_download_script() -> Path:
    scripts = sorted(GENERATED_DIR.glob("download-*.sh"))
    if not scripts:
        sys.exit("No generated/download-*.sh found: run scripts/download.py first.")
    return scripts[-1]


def check(local: Path, expected: int) -> tuple[str, int | None]:
    """(problem or "", actual size or None)."""
    if not local.is_file():
        return "missing", None
    actual = local.stat().st_size
    if actual == expected:
        return "", actual
    with open(local, "rb") as fh:
        head = fh.read(32)
    if head.startswith(ERROR_PREFIXES):
        return "error message instead of data", actual
    return ("truncated" if actual < expected else "larger than expected"), actual


def local_md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode()


def check_md5(src: str, local: Path, token: str | None) -> str:
    """Problem string, or "" if the checksums match."""
    if not src.startswith("https://"):
        return "no checksum (not an https source)"
    remote = origin_md5(src, token)
    if remote is None:
        return "no checksum from origin"
    return "" if local_md5(local) == remote else "checksum mismatch"


def main() -> int:
    args = parse_args()
    script = (args.script or newest_download_script()).resolve()
    files_csv = script.with_name(script.stem + "-files.csv")
    if not files_csv.is_file():
        sys.exit(f"{files_csv} not found: it is written by download.py next to the script.")
    logfile = setup_logging("verify")
    log.info("Checking %s", files_csv.relative_to(REPO_ROOT) if files_csv.is_relative_to(REPO_ROOT)
             else files_csv)

    plan = read_files_csv(files_csv)
    # Plans of private namespaces have a "# Token: required" header line.
    needs_token = read_transfer_script(script, DOWNLOAD_COMMANDS)[0].get("Token", "").startswith("required")
    token = None
    if needs_token and args.checksums:
        token = load_token()
        if not token:
            sys.exit(f"--checksums: this plan needs a token; set {TOKEN_VAR} in .env")
    folders = select_folders([f for f, _ in plan], args.only, where="the download script")
    problems: list[list] = []
    retry: Plan = []
    n_ok = n_all = 0
    for folder, transfers in plan:
        if folder not in folders:
            continue
        bad = []
        sized = []
        for src, local, expected in transfers:
            problem, actual = check(REPO_ROOT / local, expected)
            if problem:
                bad.append((src, local, expected))
                problems.append([folder, src, local, expected, "" if actual is None else actual, problem])
            else:
                sized.append((src, local, expected))
        if args.checksums and sized:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda t: check_md5(t[0], REPO_ROOT / t[1], token), sized))
            for (src, local, expected), problem in zip(sized, results):
                if problem:
                    bad.append((src, local, expected))
                    problems.append([folder, src, local, expected, expected, problem])
        n_all += len(transfers)
        n_ok += len(transfers) - len(bad)
        log.info("%s: %d/%d OK%s", folder, len(transfers) - len(bad), len(transfers),
                 f", {len(bad)} problem(s)" if bad else "")
        if bad:
            retry.append((folder, bad))

    log.info("=" * 60)
    log.info("%d/%d file(s) OK", n_ok, n_all)
    if not problems:
        log.info("Log: %s", logfile.relative_to(REPO_ROOT))
        return 0

    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    report = GENERATED_DIR / f"verify-{stamp}-problems.csv"
    with open(report, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["folder", "source", "local", "expected_size", "actual_size", "problem"])
        w.writerows(problems)
    counts: dict[str, int] = {}
    for p in problems:
        counts[p[-1]] = counts.get(p[-1], 0) + 1
    for problem, count in sorted(counts.items()):
        log.warning("%5d %s", count, problem)
    for p in problems[:5]:
        log.warning("    %s: %s", p[-1], p[2])

    retry_script = GENERATED_DIR / f"retry-{stamp}.sh"
    # Older plans hold pelican:// sources; newer ones origin https:// URLs for fetch.
    command = FETCH if all(src.startswith("https://") for _, b in retry for src, _, _ in b) \
        else PELICAN_GET
    write_transfer_script(retry_script, command, [
        f"Retry of: {script.name} ({len(problems)} file(s) that failed verify.py)",
    ], retry, "verify.py", token=needs_token and command == FETCH,
        progress="CURL_OUTPUT=(-#)" in script.read_text())  # keep the original's choice
    log.info("Problems: %s", report.relative_to(REPO_ROOT))
    log.info("Retry:    bash %s  (%s)", retry_script.relative_to(REPO_ROOT),
             human_bytes(sum(s for _, b in retry for _, _, s in b)))
    log.info("Log:      %s", logfile.relative_to(REPO_ROOT))
    return 1


if __name__ == "__main__":
    sys.exit(main())
