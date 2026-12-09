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
2. Download. Every folder in the config is first checked to exist in the source;
   if any is missing, nothing is downloaded. Each folder is then re-downloaded
   from scratch into `data/<namespace>/<folder>`, mirroring the source path
   (e.g. `/ndp/private/feder/DiMES` -> `data/ndp/private/feder/DiMES`):
   ```
   uv run scripts/download.py [--use-token]
   ```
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
