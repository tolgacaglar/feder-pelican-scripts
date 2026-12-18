# Copying FEDER data from the NDP origin to the FEDER origin

*Report first written 2026-12-08 22:36 PST (download); updated 2026-12-17 16:32 PST (upload)*

## 1. Context

The goal is to copy the FEDER folders from the NDP origin to the FEDER origin,
using local storage as a staging area: first download from the source, then
upload to the target.

| Step | Copy | From | To | Plan made | Files | Size |
| --- | --- | --- | --- | --- | --- | --- |
| Download | Public | `pelican://osg-htc.org/ndp/public/feder` | `data/` | 2026-12-08 21:34:00 PST | 404 | 4.9 GB |
| Download | Private | `pelican://osg-htc.org/ndp/private/feder` (18 folders) | `data/` | 2026-12-08 22:00:57 PST | 141 | 24.8 GB |
| Upload | Public | `data/` | `pelican://osg-htc.org/feder/public` | 2026-12-17 15:23:35 PST | 388 | 4.9 GB |
| Upload | Private | `data/` | `pelican://osg-htc.org/feder/private` (18 folders) | 2026-12-17 15:39:06 PST | 141 | 24.8 GB |

The public upload has 388 files rather than 404. Fifteen `FIRST.md` files were
already on the target with the same size, and one file was already there with
a different size (see section 5).

The private namespace holds large single objects. `access_testing` alone is
23.8 GB, including one 17.9 GB SQLite file.

The approaches I tried for downloading, in order:

1. The `pelican` command-line tool, with recursive get
2. pelicanfs, the Python filesystem for Pelican
3. Generated bash scripts calling `pelican object get` once per file
4. Generated bash scripts calling `curl` once per file, straight against the
   origin (final)

For uploading, I used generated bash scripts calling `pelican object put` once
per file. Each file is checked on the target origin before and after the upload.

## 2. Challenge: special characters in object names

**Symptom.** 384 files in `bctf` have a literal `%` in their path, for
example:

```
bctf/Task2_HFLEdata/Rifled Tube - AM/2023-10-11 4MPa Unheated/0%V Test 1/Export/LUNA_AMrifled_4MPa0%V1_Test01_…_ch1_full.tsv
```

Many paths also contain spaces. None of the `%` files would download.

**What I tried:**

| Attempt | Result |
| --- | --- |
| Raw `%` in the URL | The client rejects it: "invalid URL escape" |
| `%` encoded once (`%25`) | The client's pre-download check fails: "Error code 2000: no object server could confirm whether … is a collection; refusing to download" |
| `%` encoded twice (`%2525`) | Passes that check, but the caches then look for a literal `%25` ("no such file"). Some caches return HTTP 500 "Malformed input to a URL function" |
| `pelican object get` pinned to one cache (`-c`) | Same Error code 2000: the check runs before any cache is contacted |
| `curl` to each cache (SDSC, UCSD-T2, LIGO), path encoded once | HTTP 500 "Unable to open … input/output error", unchanged over several minutes of retries |
| Spaces written as `\ ` | The backslash became part of the path |

**Cause.** In every error message the server shows the name decoded correctly
(`0%V Test 1`). So the encoding was right, and the failure is on the server
side: in the client's pre-download check, and in the step where a cache fetches
the object from the origin. It isn't something the client can work around by
encoding differently.

**Fix.** I ask the director where each file lives, using its origin endpoint
(`https://osdf-director.osg-htc.org/api/v1.0/director/origin/<path>`), which
answers with a redirect to the origin URL. I then download from that URL with
`curl`, with the path percent-encoded exactly once
(`0%V Test 1` → `0%25V%20Test%201`). Encoding happens in one place in the code,
so no path is ever encoded twice.

**Evidence.** The test file (44.9 MB) downloaded from the origin in 1.7 s, with
HTTP 200 and exactly the listed size. All 404 public files, the 384 `%` files
included, were later verified by size.

**Trade-off.** Downloads skip the caching layer and read everything from the
origin.

**Uploading works; downloading doesn't.** `pelican object put`, given the
target URL encoded once (`…/0%25V%20Test%201/…`), stores `%` names correctly.
All 384 `%` files in `bctf` were uploaded this way to `/feder/public`, and each
was confirmed on the FEDER origin by size and checksum. Reading the same kind of
name back with `pelican object get` fails on the FEDER origin too, with the same
Error code 2000. So the bug is in the client's reading path, not in how the
objects are stored. Uploads can keep using `pelican`, while everything that
reads (downloads, and the checks during upload) goes to the origin over HTTPS.

**Other special characters: a round-trip test.** The FEDER data only has `%`
and spaces, but other characters that mean something in a URL could cause
similar trouble. I made four test files, uploaded them with
`pelican object put -r`, listed them with `pelican object ls`, and downloaded
them again with `pelican object get -r`:

| File uploaded | After `put -r` (from `ls`) | After `get -r` |
| --- | --- | --- |
| `100%AB.csv` (`%` followed by two hex digits) | listed as `100%AB.csv` | not downloaded |
| `50%25.txt` (name literally contains `%25`) | **not written**, though `put -r` reported no error | — |
| `run#3.csv` (`#`) | listed as `run%233.csv` | not downloaded |
| `final?.txt` (`?`) | listed as **`final`**: the name was cut at `?` | downloaded as `final` |

`get -r` failed after downloading only `final`.

What this shows:

- **An upload can report success while losing or renaming a file.** So every
  uploaded file has to be checked on the target, which the upload scripts do
  (section 5).
- **`?` is treated as the start of a query string**, so everything after it is
  dropped from the name.
- **`#` comes back as `%23`.** `pelican object ls` returns names URL-encoded
  (see section 3), so from the listing alone I can't tell whether the object
  is stored as `run#3.csv` or literally as `run%233.csv`.
- **A recursive download stops at the first bad name**, so one problem file
  blocks every file after it.

None of these characters occur in the FEDER data. The scripts encode each name
once themselves, transfer files one at a time, and check every file on the
origin.

## 3. Challenge: unreliable listing and transfer tools

**Recursive listing with the CLI.** `pelican object ls -r` returns 404 on
folders whose names contain spaces or `%`. It also returns names already
URL-encoded (`%20`), so encoding them again for a download would double-encode
them. I moved listing to pelicanfs, which returns plain names.

**A pelicanfs dependency break.** pelicanfs 1.5.0 breaks with `aiowebdav2` 1.x,
which removed a function it uses, so I pinned `aiowebdav2<1.0`.

**Downloads failing for specific files.** With pelicanfs, the same files failed
on every run, for example 33 files in `fei_pisces`. The same files downloaded
fine with the `pelican` CLI. So I use pelicanfs only to find out *what* to
download, and do the download with another tool.

**Why I tried direct reads, and then individual caches.** OSDF can serve a file
in two ways: through a cache (the default), or straight from the origin (a
"direct read", `?directread`). The errors pointed at the caches. The pelicanfs
failures came back as cache errors ("Unable to read …; permission denied"), and
the `%` failures came back as HTTP 500 from specific cache hosts. So the
obvious test was whether the problem was in the caches or in the files
themselves, which meant trying the same file without a cache.

- **Direct reads.** I tried them first, as the official way to bypass caches.
  The director refuses them for this namespace ("no origins found that support
  the 'get' request type with query directread"), and DiMES returned HTTP 403
  Forbidden. So I dropped direct reads and went back to the default.
- **Individual caches.** For the `%` files I tested each cache the director
  offers (SDSC, UCSD-T2, LIGO) one at a time. All of them failed, which ruled
  out a single broken cache.
- **The origin.** Finally I asked the director for the origin URL instead of a
  cache, and downloaded from it with plain HTTPS. That worked. It showed that
  the files are fine and the caching path is the problem, and it became the
  final method.

## 4. Challenge: authentication with tokens

**Which namespaces need a token.** When the director answers a lookup, it says
whether the namespace requires a token (`require-token` in its
`X-Pelican-Namespace` header):

| Namespace | Origin | `require-token` |
| --- | --- | --- |
| `/ndp/public` | `mo-ndp-origin.nationalresearchplatform.org:1095` | `false` |
| `/ndp/private` | `mo-ndp-origin.nationalresearchplatform.org:8445` | `true` |

The planner reads this answer. For the public namespace it uses no token at
all. For the private one it requires the token. One workflow covers both.

**Where the token comes from.** The token sits in `.env` as `BEARER_TOKEN`
(git-ignored, mode 600). Its scope is relative to the namespace: for example
`storage.read:/feder` under `/ndp/private`. Earlier, pelicanfs fetched a token
on its own through a browser login (`pelican token fetch`) when none was given.
Now it receives the token from `.env` explicitly.

For each step, the appropriate token is saved in `.env` as `BEARER_TOKEN`: a
read token for the source when downloading, and a write token for the target
when uploading.

**Short-lived tokens versus large transfers.** The token lasts about an hour.
The private copy is 24.8 GB and can take much longer. The generated script
handles this as follows:

- Before the first file, it checks the token against the origin and prints the
  expiry. It stops right away on HTTP 401/403, or if no token is set.
- Before every file, it reloads the token from `.env`, so I can paste a fresh
  token there while the script runs.
- After 3 auth failures in a row, it stops (exit code 3) instead of failing
  every remaining file.
- The verify step then writes a retry script for whatever is left.

**Redacting tokens from output.**

- Any token printed by the tools is masked in the output and logs.
- The generated scripts never contain the token. It is read from `.env` at run
  time and passed to `curl` through a private temporary header file
  (`curl -H @file`), which is deleted when the script exits. So the token never
  appears on a command line either.
- I checked every generated script, CSV and log for the token, and it wasn't in
  any of them.

## 5. Challenge: knowing a transfer is actually correct

### Downloads

**Symptom.** A failing cache can answer with an error message where the data
should be, for example a 196-byte "Unable to open …". A naive download would
save that as the file.

**A simple rule doesn't work.** "Anything under 1 KB is an error" would wrongly
reject 33 real files, including a 40-byte one.

**Fix:**

- `curl -f` never saves an error response.
- Each file is downloaded to `<name>.part` and renamed only after its size
  matches the listing.
- `verify.py` checks every local file against the listed size, and labels each
  problem as missing, truncated, wrong size, or "error message instead of
  data".

**Limitation.** The listing provides sizes but no checksums, so the downloads
were verified by file size only.

### Uploads

**Symptoms.**

- An upload can report success while losing or renaming a file (section 2).
- `pelican object put` never overwrites. Uploading a file that already exists
  fails with "Error code 5012: remote object already exists".

**Fix:**

- Before writing the script, the planner lists the target folders. Files
  already there with the same size are left out. Files there with a different
  size are reported as conflicts and also left out.
- For every file, the script asks the origin (`HEAD`) before uploading. If the
  file is already there with the same size, it's skipped, so a rerun after an
  interruption only uploads what's missing.
- After `pelican object put`, it asks the origin again. The file counts as
  uploaded only if it exists under exactly the same name with the same size.
- `verify.py --upload` checks every planned file on the target origin, and with
  `--checksums` compares the origin's MD5 with the local file's.

**Result.** Both uploads passed `verify.py --upload --checksums`: 388/388
public files and 141/141 private files. One public file was left out as a
conflict: `access_testing/example.txt` is 24 bytes on the target and 446 bytes
locally. It was left as it is.

## 6. Challenge: tracking progress and failures

- **Plan, then run.** Python only generates a plain bash script, with one line
  per file. I can read it before running it, rerun it, or edit it.
- **Folder check.** The download planner stops before writing anything if a
  configured folder doesn't exist. Names are matched case-sensitively, with a
  "did you mean" hint.
- **Tracking.** Each file prints `[i/N] <path>`. Failed files go to a list in
  `logs/`, and every planning and verify run writes a log.
- **Progress bars.** For downloads, `--progress` makes `curl` draw a bar per
  file. For uploads, `pelican` draws its own bar, but only when it writes
  straight to a terminal: piped through `tee`, it printed nothing at all. So
  with `--progress` the upload script lets `pelican` write to the terminal
  instead of capturing its output.

## 7. Final pipeline

```
config → download.py → bash download-<time>.sh → verify.py
       → upload.py   → bash upload-<time>.sh   → verify.py --upload
       (→ bash retry-<time>.sh after either verify, if needed)
```

### Step 0: setup (once)

```bash
uv sync                      # Python environment (pelicanfs, aiowebdav2<1.0)
```

- Fill in `config/transfer.toml`: the source federation and namespace
  (`/ndp/public/feder` or `/ndp/private/feder`), the folder list, and the
  target (`/feder/public` or `/feder/private`).
- Save the appropriate token in `.env` as `BEARER_TOKEN` before each step.
- The upload script needs the `pelican` CLI on `PATH`.

### Step 1: plan the download (`scripts/download.py`)

```bash
uv run scripts/download.py [--only FOLDER ...] [--progress]
```

1. Asks the federation for its director
   (`osg-htc.org/.well-known/pelican-configuration`).
2. Asks the director whether the namespace requires a token. If it does, loads
   it from `.env`, logs its expiry, and stops if it is missing or expired.
3. Checks that every configured folder exists, and stops if any is missing.
4. Lists every file with pelicanfs.
5. Looks up each file's origin URL with the director, 8 lookups at a time.
6. Writes `generated/download-<time>.sh`, with one
   `fetch '<origin url>' '<local path>' <size>` line per file, and
   `generated/download-<time>-files.csv`, with folder, source, local path and
   size.

Local paths mirror the namespace:
`/ndp/private/feder/bctf/…` → `data/ndp/private/feder/bctf/…`.

### Step 2: download (generated bash script)

```bash
bash generated/download-<time>.sh
```

- For private plans, it first checks the token.
- Then it fetches each file with
  `curl -f --retry 4` (retries timeouts and server errors with backoff, but not
  401, 403 or 404).
- Each file is downloaded to `.part`, checked against its size, and then
  renamed into place.
- A failed file doesn't stop the run. It prints `Done: X/N` at the end, and
  failures go to `logs/download-<time>-run-<time>-failed.txt`.

### Step 3: verify the download (`scripts/verify.py`)

```bash
uv run scripts/verify.py
```

- Checks every planned file against its listed size.
- On problems, writes `generated/verify-<time>-problems.csv` and
  `generated/retry-<time>.sh`, and exits 1.
- To fix them, run `bash generated/retry-<time>.sh`, then verify again.

### Step 4: plan the upload (`scripts/upload.py`)

```bash
uv run scripts/upload.py --script generated/download-<time>.sh [--only FOLDER ...] [--progress]
```

1. Reads the download plan and keeps the files present locally with the listed
   size.
2. Asks the target's director which origin serves the target namespace, which
   token issuer it uses, and whether reading needs a token.
3. Checks the write token in `.env`: the right issuer, not expired, and write
   scope covering every target folder.
4. Lists the target and leaves out files already there (`-already-there.txt`)
   and conflicts (`-conflicts.txt`).
5. Writes `generated/upload-<time>.sh`, with one
   `put '<local path>' '<pelican url>' <size>` line per file.

### Step 5: upload (generated bash script)

```bash
bash generated/upload-<time>.sh
```

- Checks the token at the start.
- For each file: asks the origin first (skip if already there), uploads with
  `pelican object put`, then asks the origin again and fails the file unless it
  is there under the same name with the same size.
- After 3 auth failures in a row, it stops (exit code 3). Rerunning skips the
  files already uploaded.
- It ends with `Done: X uploaded, Y already there, Z failed`.

### Step 6: verify the upload (`scripts/verify.py --upload`)

```bash
uv run scripts/verify.py --upload --checksums
```

- Checks every planned file on the target origin, by size and MD5.
- On problems, writes a problems CSV and a retry script of `put` lines.

### Results

| Step | Copy | Script run | Plan made | Files | Size | Verified |
| --- | --- | --- | --- | --- | --- | --- |
| Download | Public | `generated/download-20261208-213400.sh` | 2026-12-08 21:34:00 PST | 404 | 4.9 GB | 404/404 by size, 21:39:55 PST |
| Download | Private | `generated/download-20261208-220057.sh` | 2026-12-08 22:00:57 PST | 141 | 24.8 GB | 141/141 present with correct size, 22:36 PST |
| Upload | Public (`/feder/public`) | `generated/upload-20261217-152335.sh` | 2026-12-17 15:23:35 PST | 388 | 4.9 GB | 388/388 by size and checksum, 15:36:18 PST |
| Upload | Private (`/feder/private`) | `generated/upload-20261217-153906.sh` | 2026-12-17 15:39:06 PST | 141 | 24.8 GB | 141/141 by size and checksum, 16:11:49 PST |

Each script has a matching `-files.csv` next to it, listing every file it
transfers. The public upload also wrote `upload-20261217-152335-already-there.txt`
(the 15 files already on the target) and `upload-20261217-152335-conflicts.txt`
(`example.txt`). The `generated/` folder is gitignored, so these files are not
available in the repo.

Of the 404 public files, 15 were already on the target and 1 was left out as a
conflict (`access_testing/example.txt`, section 5). Everything else, including
all 384 `%` files, was uploaded and verified.
