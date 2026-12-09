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
3. Upload, also in two steps:
   ```
   uv run scripts/upload.py [--script generated/download-<time>.sh] [--only FOLDER ...]
   bash generated/upload-<time>.sh
   ```
   `upload.py` reads a generated download script (default: the newest one) and
   turns every `pelican object get <source> <local>` line into
   `pelican object put <local> <target>`, mapping
   `data/<source namespace>/<path>` -> `<target federation><target namespace>/<path>`
   (target from `[target]` in the config). Files missing locally (failed
   downloads) are left out and listed in `generated/upload-<time>-missing.txt`.
   Failed uploads are written to `logs/upload-<time>-run-<time>-failed.txt`.

Tokens: the Python scripts never handle tokens. Listing goes through pelicanfs,
which gets one via `pelican token fetch` (tokens are hidden from its output);
the generated scripts call `pelican`, which handles its own login.

Generated files (`generated/` and `logs/` are git-ignored):

| file | contents |
| --- | --- |
| `generated/<download\|upload>-<time>.sh` | one `pelican object get\|put` line per file |
| `generated/<download\|upload>-<time>-files.csv` | folder, source, target, size per file |
| `generated/upload-<time>-missing.txt` | files in the download script not present locally |
| `logs/<download\|upload>-plan-<time>.log` | log of the planning run |
| `logs/<script>-run-<time>-failed.txt` | sources that failed while running a generated script |

A failed file doesn't stop a generated script; it prints `Done: X/N` at the end
and exits non-zero if anything failed.
