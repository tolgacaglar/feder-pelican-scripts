# feder-scripts
A repo to keep all the useful scripts used in FEDER, NDP, Pelican

## OSDF origin-to-origin copy

Copies folders from a source Pelican federation to a target one, staging them
locally in `data/` (git-ignored). Transfers use [pelicanfs](https://github.com/PelicanPlatform/pelicanfs).

Environment is managed with [uv](https://docs.astral.sh/uv/): `uv sync` creates
`.venv` from `pyproject.toml` / `uv.lock`. (`aiowebdav2` is pinned below 1.0:
pelicanfs 1.5.0 can't list folders with 1.x.)

1. Fill in `config/transfer.toml`: source/target federation + namespace, and the
   folder list. Paths become `<federation><namespace>/<folder>`; the target uses
   the same folder layout under its own namespace.
2. Download, in two steps:
   ```
   uv run scripts/download.py [--only FOLDER ...]   # plan: writes generated/download-<time>.sh
   bash generated/download-<time>.sh                # download, one `pelican object get` per file
   ```
   `download.py` checks that every configured folder exists in the source (it
   stops if any is missing), lists every file with pelicanfs, and writes a bash
   script with one `pelican object get '<source>' '<target>'` line per file, plus
   `generated/download-<time>-files.csv` (source, target, size). Targets mirror
   the source path: `/ndp/public/feder/bctf/...` -> `data/ndp/public/feder/bctf/...`.
   The generated script needs the `pelican` CLI on `PATH` and handles no tokens
   itself (pelican does). A failed file doesn't stop it; failed sources are
   written to `logs/download-run-<time>-failed.txt`. In source URLs `%`, `#` and
   `?` are written as `%25`, `%23`, `%3F` (the CLI rejects a raw `%`).
3. Upload `data/<source namespace>/<folder>` to `<target namespace>/<folder>` (writing usually
   needs a token):
   ```
   uv run scripts/upload.py --use-token
   ```

Tokens: with `--use-token` the scripts send `BEARER_TOKEN` from `.env` (see
`.env.example`) or the environment. Without it, pelicanfs finds a token itself,
which can end in a browser (OIDC device) login prompt. Tokens are hidden from
terminal output.

Common flags (both scripts):

| flag | effect |
| --- | --- |
| `--use-token` | authenticate with `BEARER_TOKEN` (default: no token) |
| `--only A B` | process only these folders from the config |
| `--dry-run` | list what would be copied; nothing transferred or deleted |
| `--jobs N` | files transferred in parallel (default 4) |
| `--retries N` | extra attempts per file after a failure (default 2) |
| `--no-size-check` | skip comparing each file's size at the destination |
| `--progress-interval S` | seconds between progress summary lines (default 30, 0 = off) |

Tracking a run:

- live progress bars in the terminal (folder total + each file in flight)
- an `OK` / `FAIL` log line per file, and a summary line per folder every
  `--progress-interval` seconds (done/total, %, rate, ETA)
- `logs/<download|upload>-<timestamp>.log`: everything except the bars
- `logs/<download|upload>-<timestamp>-manifest.csv`: one row per file with
  source, destination, expected/actual size, status, attempts, times and error

Errors on one file or folder are logged and the run continues; a summary is
printed at the end and the exit code is non-zero if anything failed.
