# feder-scripts
A repo to keep all the useful scripts used in FEDER, NDP, Pelican

## OSDF origin-to-origin copy

Copies folders from a source Pelican federation to a target one, staging them
locally in `data/` (git-ignored). Uses the `pelican` CLI, which must be on `PATH`.

Environment is managed with [uv](https://docs.astral.sh/uv/): `uv sync` creates
`.venv` from `pyproject.toml` / `uv.lock`.

1. Fill in `config/transfer.toml`: source/target federation + namespace, and the
   folder list. Paths become `<federation><namespace>/<folder>`; the target uses
   the same folder layout under its own namespace.
2. Put the **source** read token in `.env` (see `.env.example`):
   `BEARER_TOKEN=eyJ...`, then download:
   ```
   uv run scripts/download.py            # every folder re-downloaded into data/<folder>
   ```
3. Swap `.env` to the **target** write token, then upload:
   ```
   uv run scripts/upload.py              # data/<folder> -> target namespace/<folder>
   ```

Common flags (both scripts):

| flag | effect |
| --- | --- |
| `--only A B` | process only these folders from the config |
| `--dry-run` | pass `--dry-run` to pelican; nothing transferred or deleted |
| `--verify` | compare md5 of every file against the remote (origin must support checksums); upload also uses `--require-checksum` |
| `--no-size-check` | skip the default post-transfer size comparison |
| `--workers N` | parallel `stat` calls during verification (default 8) |

Errors on one folder are logged and the run continues; a summary is printed at
the end and the exit code is non-zero if anything failed. Full logs go to
`logs/<download|upload>-<timestamp>.log`.
