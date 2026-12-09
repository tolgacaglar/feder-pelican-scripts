# feder-scripts
A repo to keep all the useful scripts used in FEDER, NDP, Pelican

## OSDF origin-to-origin copy

Copies folders from a source Pelican federation to a target one, staging them
locally in `data/` (git-ignored). Listing uses
[pelicanfs](https://github.com/PelicanPlatform/pelicanfs); downloads use `curl`
straight from the origin; uploads use `pelican object put`.

Environment is managed with [uv](https://docs.astral.sh/uv/): `uv sync` creates
`.venv` from `pyproject.toml` / `uv.lock`. (`aiowebdav2` is pinned below 1.0:
pelicanfs 1.5.0 can't list folders with 1.x.)

1. Fill in `config/transfer.toml`: source/target federation + namespace, and the
   folder list. Paths become `<federation><namespace>/<folder>`; the target uses
   the same folder layout under its own namespace.
2. Download, in two steps:
   ```
   uv run scripts/download.py [--only FOLDER ...] [--progress]   # plan: writes generated/download-<time>.sh
   bash generated/download-<time>.sh                # download, one `fetch` (curl) per file
   ```
   `download.py` checks that every configured folder exists in the source (it
   stops if any is missing), lists every file with pelicanfs, asks the
   federation's director where each file is served (its origin URL, via
   `/api/v1.0/director/origin/<path>`), and writes a bash script with one
   `fetch '<origin url>' '<local path>' <size>` line per file, plus
   `generated/download-<time>-files.csv` (source, target, size). Targets mirror
   the source path: `/ndp/public/feder/bctf/...` -> `data/ndp/public/feder/bctf/...`.

   Why curl to the origin: the pelican client and the caches fail on names
   containing `%` (e.g. `0%V Test 1`), while the origin serves them. URLs are
   percent-encoded exactly once (`0%V Test 1` -> `0%25V%20Test%201`); local
   paths keep the real names. `fetch` downloads to `<path>.part` with
   `curl -f --retry 4` (never saves an error page; retries timeouts and 5xx with
   backoff, not 404), checks the size against the listing, then renames it into
   place. Each file prints `[i/N] <path>`; with `--progress` curl also draws a
   progress bar per file (the script's `CURL_OUTPUT=(-#)` line; `(-sS)` is
   silent). A failed file doesn't stop the script; failed sources are written to
   `logs/download-<time>-run-<time>-failed.txt`. Private namespaces need a
   token: see *Tokens* below.
3. Verify the download:
   ```
   uv run scripts/verify.py [--script generated/download-<time>.sh] [--only FOLDER ...] [--checksums]
   ```
   Compares every local file with the size from the source listing
   (`-files.csv`), which catches missing files, truncated downloads and error
   messages saved in place of data. If anything is wrong it writes
   `generated/verify-<time>-problems.csv` and `generated/retry-<time>.sh` (a
   download script for just those files), and exits 1. `--checksums` also
   compares each file's MD5 with the one the origin reports (slower: it reads
   every file and asks the origin once per file).
4. Upload, also in two steps:
   ```
   uv run scripts/upload.py [--script generated/download-<time>.sh] [--only FOLDER ...]
   bash generated/upload-<time>.sh
   ```
   `upload.py` reads a generated download script (default: the newest one) and
   turns every download line (`fetch <url> <local> <size>`) into
   `pelican object put <local> <target>`, mapping
   `data/<source namespace>/<path>` -> `<target federation><target namespace>/<path>`
   (target from `[target]` in the config). Files missing locally, or whose size
   differs from the source listing, are left out and listed in
   `generated/upload-<time>-missing.txt`.
   Failed uploads are written to `logs/upload-<time>-run-<time>-failed.txt`.

### Tokens

The planner asks the director whether the source namespace requires a token
(`require-token` in its answer): `/ndp/public` doesn't, `/ndp/private` does.

- **Public:** no token is used anywhere.
- **Private:** put the token in `.env` (git-ignored; keep it `chmod 600`):
  ```
  BEARER_TOKEN=eyJ...
  ```
  It needs read scope for the folders, e.g. `storage.read:/feder`.
  `download.py` lists with it and logs its expiry (it never logs the token).
  The generated script has a `# Token: required` header and:
  - checks the token against the origin before the first file and stops on
    401/403 (missing, expired or wrong scope);
  - reloads `BEARER_TOKEN` from `.env` before every file, so you can paste a
    fresh token there while it runs;
  - sends it from a private temp file (`curl -H @file`, removed on exit), so the
    token is never in the script, the command line or the output;
  - stops (exit 3) after 3 auth failures in a row; refresh the token, then run
    `verify.py` to get a retry script for what's left.

  `verify.py --checksums` sends the same token; retry scripts keep the header.
- **Uploads** call `pelican object put`, which handles its own login.

Generated files (`generated/` and `logs/` are git-ignored):

| file | contents |
| --- | --- |
| `generated/download-<time>.sh` | one `fetch` (curl from the origin) line per file |
| `generated/upload-<time>.sh` | one `pelican object put` line per file |
| `generated/<download\|upload>-<time>-files.csv` | folder, source, target, size per file |
| `generated/upload-<time>-missing.txt` | files in the download script missing locally or of the wrong size |
| `generated/verify-<time>-problems.csv` | files that failed `verify.py`, with expected/actual size |
| `generated/retry-<time>.sh` | download lines for just those files |
| `logs/<download\|upload>-plan-<time>.log`, `logs/verify-<time>.log` | log of the planning / verify run |
| `logs/<script>-run-<time>-failed.txt` | sources that failed while running a generated script |

A failed file doesn't stop a generated script; it prints `Done: X/N` at the end
and exits non-zero if anything failed.
