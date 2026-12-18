# feder-scripts

Useful scripts for FEDER, NDP and Pelican.

## OSDF origin-to-origin copy

Copies folders from a source Pelican/OSDF namespace to a target one, staging
the files locally in `data/`.

The Python scripts don't transfer anything themselves. Each one *plans* a
transfer and writes a bash script under `generated/`, with one line per file.
You read that script and run it yourself.

| Step | Command | Status |
| --- | --- | --- |
| 1. Plan the download | `uv run scripts/download.py` | done, tested on public and private namespaces |
| 2. Download | `bash generated/download-<time>.sh` | done |
| 3. Verify | `uv run scripts/verify.py` | done |
| 4. Plan the upload | `uv run scripts/upload.py` | written; planning tested against the FEDER origin |
| 5. Upload | `bash generated/upload-<time>.sh` | written; **not yet run on real data** |
| 6. Verify the upload | `uv run scripts/verify.py --upload` | written |

For the problems behind this design (`%` in object names, tokens, checking
downloads), see [reports/](reports/).

### Requirements

- [uv](https://docs.astral.sh/uv/). `uv sync` creates `.venv` from
  `pyproject.toml` / `uv.lock`. `aiowebdav2` is pinned below 1.0 because
  pelicanfs 1.5.0 can't list folders with 1.x.
- `bash`, `curl` and `python3` on `PATH`, for the generated download scripts.
- The `pelican` CLI on `PATH`, only for uploads.

### Configuration: `config/transfer.toml`

```toml
folders = ["access_testing", "bctf"]   # must stay above the [source] section

[source]
federation = "pelican://osg-htc.org"
namespace  = "/ndp/private/feder"

[target]
federation = "pelican://osg-htc.org"
namespace  = "/<target-namespace>"
```

Remote paths are `<federation><namespace>/<folder>/...`. Local copies mirror
the namespace: `/ndp/private/feder/bctf/...` → `data/ndp/private/feder/bctf/...`.
The target uses the same layout under its own namespace.

### 1. Plan the download: `scripts/download.py`

```bash
uv run scripts/download.py [--only FOLDER ...] [--progress] [--config FILE] [--lookups N]
```

| Option | Effect |
| --- | --- |
| `--only FOLDER ...` | plan only these folders from the config |
| `--progress` | the generated script shows a curl progress bar for each file |
| `--config FILE` | another config file (default `config/transfer.toml`) |
| `--lookups N` | how many director lookups to run at once (default 8) |

What it does:

1. Finds the federation's director, and asks it whether the namespace
   requires a token. If it does, it loads the token (see [Tokens](#tokens)).
2. Checks that every configured folder exists. If any is missing, it stops
   without writing a script.
3. Lists every file with pelicanfs.
4. Asks the director for each file's origin URL
   (`/api/v1.0/director/origin/<path>`).
5. Writes `generated/download-<time>.sh` and
   `generated/download-<time>-files.csv` (folder, source URL, local path,
   size).

**Why `curl` from the origin.** The pelican client and the caches fail on
names containing `%` (e.g. `0%V Test 1`), and the origin serves them. URLs are
percent-encoded exactly once (`0%V Test 1` → `0%25V%20Test%201`). Local paths
keep the real names.

### 2. Download: `bash generated/download-<time>.sh`

Each file is one line, `fetch '<origin url>' '<local path>' <size>`. `fetch`:

- prints `[i/N] <path>`, plus a progress bar if the plan used `--progress`;
- downloads with `curl -f --retry 4`, which never saves an error page as data,
  and retries timeouts and 5xx errors with backoff but not 401, 403 or 404;
- writes to `<path>.part` and renames it into place only after its size
  matches the listing.

To switch the progress bar on or off in an existing script, edit its
`CURL_OUTPUT=(-#)` line (`(-sS)` is silent).

A failed file doesn't stop the run. The script prints `Done: X/N` at the end
and exits 1 if anything failed. Failed URLs are written to
`logs/download-<time>-run-<time>-failed.txt`.

### 3. Verify: `scripts/verify.py`

```bash
uv run scripts/verify.py [--script generated/download-<time>.sh] [--only FOLDER ...] [--checksums]
```

- **What it checks:** every planned file against the size from the listing.
  That catches missing files, truncated downloads, and error messages saved in
  place of data.
- **`--checksums`:** also compares each file's MD5 with the one the origin
  reports. This is slower: it reads every file and asks the origin once per
  file.
- **Which plan:** by default, the newest `generated/download-*.sh`.
- **If anything is wrong:** it writes `generated/verify-<time>-problems.csv`
  and `generated/retry-<time>.sh`, a download script for just those files, and
  exits 1. Run `bash generated/retry-<time>.sh`, then verify again.

### 4. Plan the upload: `scripts/upload.py`

```bash
uv run scripts/upload.py [--script generated/download-<time>.sh] [--only FOLDER ...] [--progress] [--config FILE]
```

It reads a download plan (by default, the newest) with its `-files.csv`, and:

1. Keeps the files that are present locally with the size the source listed.
   The rest are listed in `generated/upload-<time>-missing.txt`.
2. Asks the target federation's director which origin serves the target
   namespace, which token issuer it uses, and whether reading needs a token.
3. Checks the write token (`BEARER_TOKEN` in `.env`), and stops if:
   - it isn't from the target's issuer;
   - it has expired;
   - its write scope (`storage.create` or `storage.modify`) doesn't cover
     every target folder.
4. Lists the target folders and leaves out files that are already there:
   - with the same size: listed in `-already-there.txt`;
   - with a different size: listed in `-conflicts.txt`, and the planner exits
     1. `pelican object put` can't overwrite.
5. Writes `generated/upload-<time>.sh` (one `put` line per file) and its
   `-files.csv`.

### 5. Upload: `bash generated/upload-<time>.sh`

Each line is `put '<local path>' '<pelican url>' <size>`, with the URL encoded
once, like downloads. `put`:

- reloads the token from `.env` and hands it to `pelican` as a private
  temporary file (`pelican object put -t <file>`, deleted on exit);
- checks the origin first (`HEAD`). A file already there with the same size is
  skipped. A different size counts as a failure, because `put` can't
  overwrite;
- uploads with `pelican object put`;
- checks the origin again and fails the file unless the object exists under
  the same name with the same size. `pelican object put` has been seen to
  report success while dropping a file or cutting its name (`final?.txt` →
  `final`).

**Progress.** By default `pelican`'s output is captured, and only the last
lines of a failure are shown. With `--progress`, `pelican` writes to the
terminal instead, so you see its progress bar for each file. The bar only
appears on a terminal: piped through `tee`, `pelican` prints nothing. To switch
an existing script, edit its `PROGRESS=` line (`1` or `0`).

**Token problems.** The script needs the `pelican` CLI on `PATH`, and stops at
the start if the token is missing or expired. After a failed upload, it counts
an auth failure if:

- the captured output mentions 401/403 (without `--progress`; a rejected
  token gives `Error status code: 403 Forbidden`);
- or the token has expired;
- or, for targets that need a token to read (`Reads: token required`), the
  origin answers 401/403 to a `HEAD` request with the token. Public origins
  ignore the token on reads, so this check isn't used there.

After 3 auth failures in a row it stops with exit code 3. Refresh the token and
run the same script again: files already uploaded are skipped. With
`--progress` on a public target, a token that is still valid but rejected (for
example, wrong scope) isn't detected this way, so each file just fails. The
planner checks the scope beforehand.

It ends with `Done: X uploaded, Y already there, Z failed`.

### 6. Verify the upload: `scripts/verify.py --upload`

```bash
uv run scripts/verify.py --upload [--only FOLDER ...] [--checksums]
uv run scripts/verify.py --script generated/upload-<time>.sh
```

Checks every planned file on the target origin (`HEAD`): missing, wrong size,
or OK. With `--checksums`, it also compares the origin's MD5 with the local
file's. If anything is wrong, it writes a problems CSV and a
`retry-<time>.sh` of `put` lines for those files.

Don't check uploads with `pelican object ls`: it shows names containing `%`
under the folder's name.

### Tokens

The director says whether a namespace requires a token: `/ndp/public` doesn't,
`/ndp/private` does. The scripts follow that answer, so the same workflow
covers both.

Downloads and uploads use the same `BEARER_TOKEN` line in `.env`, so swap it
between steps: a read token for the source, a write token for the target.

- **Public namespaces:** no token is used for reading. Uploads always need one.
- **Private namespaces:** put a read token in `.env` (git-ignored; keep it
  `chmod 600`):

  ```
  BEARER_TOKEN=eyJ...
  ```

  Its scope must cover the folders, for example `storage.read:/feder`.

  - **`download.py`:** lists with the token and logs its expiry. It stops if
    the token is missing or already expired.
  - **The generated script** (its header says `# Token: required`):
    - Checks the token against the origin before the first file. On 401/403
      it stops.
    - Reloads `BEARER_TOKEN` from `.env` before every file, so you can paste a
      fresh token there while the script runs. Tokens usually last about an
      hour.
    - Passes the token to `curl` from a private temporary file
      (`curl -H @file`, deleted on exit). So the token never appears in the
      script, on the command line or in the output.
    - Stops with exit code 3 after 3 auth failures in a row. Refresh the token,
      then run `verify.py` to get a retry script for the rest.
  - **`verify.py --checksums`:** sends the same token. Retry scripts keep the
    token handling.

Printed tokens are masked in the output and logs.

### Generated files

`data/`, `generated/`, `logs/` and `.env` are git-ignored.

| File | Contents |
| --- | --- |
| `generated/download-<time>.sh` | one `fetch` line per file |
| `generated/download-<time>-files.csv` | folder, source URL, local path, size |
| `generated/verify-<time>-problems.csv` | files that failed `verify.py`, with expected and actual size |
| `generated/retry-<time>.sh` | download or upload lines for just those files |
| `generated/upload-<time>.sh`, `-files.csv` | one `put` line per file, and its listing |
| `generated/upload-<time>-missing.txt` | planned files that are missing locally or have the wrong size |
| `generated/upload-<time>-already-there.txt` | files already on the target with the same size (left out) |
| `generated/upload-<time>-conflicts.txt` | files on the target with a different size (left out; put can't overwrite) |
| `logs/download-plan-<time>.log`, `logs/upload-plan-<time>.log`, `logs/verify-<time>.log` | logs of the Python runs |
| `logs/<script>-run-<time>-failed.txt` | sources that failed while a generated script ran |
