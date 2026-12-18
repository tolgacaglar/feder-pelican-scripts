# Moving FEDER data out of OSDF: download challenges

*Report written 2026-12-08 22:36 PST*

## 1. Context

The goal is to copy the FEDER folders from one OSDF origin to another, using
local storage as a staging area. This report covers the download half: from the
source origin to local disk.

| Copy    | Source                                                   | Plan made               | Files | Size    |
| ------- | -------------------------------------------------------- | ----------------------- | ----- | ------- |
| Public  | `pelican://osg-htc.org/ndp/public/feder`               | 2026-12-08 21:34:00 PST | 404   | 4.9 GB  |
| Private | `pelican://osg-htc.org/ndp/private/feder` (18 folders) | 2026-12-08 22:00:57 PST | 141   | 24.8 GB |

The private namespace holds large single objects. `access_testing` alone is
23.8 GB, including one 17.9 GB SQLite file.

The approaches I tried, in order:

1. The `pelican` command-line tool, with recursive get
2. pelicanfs, the Python filesystem for Pelican
3. Generated bash scripts calling `pelican object get` once per file
4. Generated bash scripts calling `curl` once per file, straight against the
   origin (final)

## 2. Challenge: special characters in object names

**Symptom.** 384 files in `bctf` have a literal `%` in their path, for
example:

```
bctf/Task2_HFLEdata/Rifled Tube - AM/2023-10-11 4MPa Unheated/0%V Test 1/Export/LUNA_AMrifled_4MPa0%V1_Test01_…_ch1_full.tsv
```

Many paths also contain spaces. None of the `%` files would download.

**What I tried:**

| Attempt                                                         | Result                                                                                                                                              |
| --------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| Raw `%` in the URL                                            | The client rejects it: "invalid URL escape"                                                                                                         |
| `%` encoded once (`%25`)                                    | The client's pre-download check fails: "Error code 2000: no object server could confirm whether … is a collection; refusing to download"           |
| `%` encoded twice (`%2525`)                                 | Passes that check, but the caches then look for a literal `%25` ("no such file"). Some caches return HTTP 500 "Malformed input to a URL function" |
| `pelican object get` pinned to one cache (`-c`)             | Same Error code 2000: the check runs before any cache is contacted                                                                                  |
| `curl` to each cache (SDSC, UCSD-T2, LIGO), path encoded once | HTTP 500 "Unable to open … input/output error", unchanged over several minutes of retries                                                          |
| Spaces written as `\ `                                        | The backslash became part of the path                                                                                                               |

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

**Follow-up.** Report the cache-to-origin bug for `%` names to the OSDF/Pelican
operators, with the error messages above.

**Other special characters: a round-trip test.** The FEDER data only has `%`
and spaces, but other characters that mean something in a URL could cause
similar trouble. I made four test files, uploaded them with
`pelican object put -r`, listed them with `pelican object ls`, and downloaded
them again with `pelican object get -r`:

| File uploaded                                     | After `put -r` (from `ls`)                             | After `get -r`        |
| ------------------------------------------------- | ---------------------------------------------------------- | ----------------------- |
| `100%AB.csv` (`%` followed by two hex digits) | listed as `100%AB.csv`                                   | not downloaded          |
| `50%25.txt` (name literally contains `%25`)   | **not written**, though `put -r` reported no error | —                      |
| `run#3.csv` (`#`)                             | listed as `run%233.csv`                                  | not downloaded          |
| `final?.txt` (`?`)                            | listed as **`final`**: the name was cut at `?`   | downloaded as `final` |

`get -r` failed after downloading only `final`.

What this shows:

- **Upload can lose or rename files without an error.** `put -r` succeeded
  while one file was never written and another was stored under a shorter
  name. A successful upload therefore has to be checked against the local file
  list afterwards.
- **`?` is treated as the start of a query string**, so everything after it is
  dropped from the name.
- **`#` comes back as `%23`.** `pelican object ls` returns names URL-encoded
  (see section 3), so from the listing alone I can't tell whether the object
  is stored as `run#3.csv` or literally as `run%233.csv`.
- **A recursive download stops at the first bad name**, so one problem file
  blocks every file after it.

None of these characters occur in the FEDER data, but they need checking
before any other dataset is copied this way. The download pipeline avoids the
problem because it encodes each name once and fetches files one at a time from
the origin, rather than using `get -r`.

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

| Namespace        | Origin                                              | `require-token` |
| ---------------- | --------------------------------------------------- | ----------------- |
| `/ndp/public`  | `mo-ndp-origin.nationalresearchplatform.org:1095` | `false`         |
| `/ndp/private` | `mo-ndp-origin.nationalresearchplatform.org:8445` | `true`          |

The planner reads this answer. For the public namespace it uses no token at
all. For the private one it requires the token. One workflow covers both.

**Where the token comes from.** The token sits in `.env` as `BEARER_TOKEN`
(git-ignored, mode 600). Its scope is relative to the namespace: for example
`storage.read:/feder` under `/ndp/private`. Earlier, pelicanfs fetched a token
on its own through a browser login (`pelican token fetch`) when none was given.
Now it receives the token from `.env` explicitly.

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

## 5. Challenge: knowing a download is actually correct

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

**Limitation.** The listing provides sizes but no checksums, so this copy was
verified by file size only.

## 6. Challenge: tracking progress and failures

- **Plan, then run.** Python only generates a plain bash script, with one line
  per file. I can read it before running it, rerun it, or edit it.
- **Folder check.** The planner stops before writing anything if a configured
  folder doesn't exist. Names are matched case-sensitively, with a "did you
  mean" hint.
- **Tracking.** Each file prints `[i/N] <path>`, with an optional progress bar
  per file (`--progress`). Failed files go to a list in `logs/`, and every
  planning and verify run writes a log.

## 7. Final pipeline

```
config → download.py (plan) → bash download-<time>.sh → verify.py → [bash retry-<time>.sh]
```

### Step 0: setup (once)

```bash
uv sync                      # Python environment (pelicanfs, aiowebdav2<1.0)
```

- Fill in `config/transfer.toml`: the source federation and namespace
  (`/ndp/public/feder` or `/ndp/private/feder`) and the folder list.
- For the private namespace, put `BEARER_TOKEN=…` in `.env`.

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
   `generated/download-<time>-files.csv`, with folder, source, local path and size.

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

### Step 3: verify (`scripts/verify.py`)

```bash
uv run scripts/verify.py
```

- Checks every planned file against its listed size.
- On problems, writes `generated/verify-<time>-problems.csv` and
  `generated/retry-<time>.sh`, and exits 1.
- To fix them, run `bash generated/retry-<time>.sh`, then verify again.

### Results

| Copy    | Plan made               | Files | Size    | Verified (size)                                |
| ------- | ----------------------- | ----- | ------- | ---------------------------------------------- |
| Public  | 2026-12-08 21:34:00 PST | 404   | 4.9 GB  | 404/404 at 21:39:55 PST                        |
| Private | 2026-12-08 22:00:57 PST | 141   | 24.8 GB | 141/141 present with correct size at 22:36 PST |

## 8. Open issues

**Upload (not started).** The second half of the copy, from local disk to the
target origin, has its own problems to work through. These include:

- The target namespace isn't set yet.
- The upload needs its own token, with write scope, which is likely from a
  different issuer than the source's read token.
- Special characters break uploads. In the round-trip test (section 2),
  `pelican object put -r` reported success but didn't write `50%25.txt`, and
  stored `final?.txt` as `final`. The 384 `%` files in `bctf` are therefore at
  risk on upload, and the direct-to-origin workaround used for downloads isn't
  automatically available for writes. Every upload must be checked against
  the local file list afterwards.
- Folders on the target may need to exist before files can be written into
  them.

**Download:**

- The cache-to-origin bug for `%` names still has to be reported upstream.
- Downloads depend on the origin's availability, because the caches are
  bypassed.
