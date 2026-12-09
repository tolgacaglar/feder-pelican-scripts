"""Shared helpers for the OSDF copy scripts (download.py / upload.py).

Both scripts only *plan* a transfer: they write a bash script under generated/
with one line per file, which you run yourself. Downloads use
`fetch '<origin https url>' '<local path>' <size>` (curl straight from the
origin the director names); uploads use `pelican object put '<local>' '<target>'`.

Listing the source uses pelicanfs, because `pelican object ls -r` (26.0.2) fails
on folders whose names contain spaces or '%'.
"""

import base64
import csv
import io
import json
import logging
import os
import re
import shlex
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlparse

from pelicanfs.core import PelicanFileSystem

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "transfer.toml"
DATA_DIR = REPO_ROOT / "data"
LOG_DIR = REPO_ROOT / "logs"
GENERATED_DIR = REPO_ROOT / "generated"

log = logging.getLogger("osdf-copy")


# --------------------------------------------------------------------------- config

@dataclass(frozen=True)
class Endpoint:
    federation: str  # e.g. pelican://osg-htc.org
    namespace: str   # e.g. /ndp/private/feder

    def path(self, folder: str = "", rel: str = "") -> str:
        """Namespace path: /<namespace>/<folder>/<rel>."""
        parts = [self.namespace.strip("/"), folder.strip("/"), rel.strip("/")]
        return "/" + "/".join(p for p in parts if p)

    def local_dir(self, folder: str = "") -> Path:
        """Local staging directory mirroring the namespace: data/<namespace>/<folder>."""
        return DATA_DIR.joinpath(*PurePosixPath(self.path(folder)).parts[1:])

    def url(self, folder: str = "", rel: str = "") -> str:
        """Full pelican:// URL, for messages (not escaped)."""
        return self.federation + self.path(folder, rel)


@dataclass(frozen=True)
class Config:
    source: Endpoint
    target: Endpoint
    folders: list[str]


def _endpoint(raw: dict, name: str) -> Endpoint:
    fed = str(raw.get("federation", "")).strip().rstrip("/")
    ns = str(raw.get("namespace", "")).strip()
    if not fed or not ns or "<" in fed or "<" in ns:
        sys.exit(f"config: [{name}] federation/namespace not filled in")
    if "://" not in fed:
        fed = "pelican://" + fed
    return Endpoint(fed, "/" + ns.strip("/"))


def load_config(path: Path, need: tuple[str, ...]) -> Config:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    folders = [str(f).strip().strip("/") for f in raw.get("folders", [])]
    folders = [f for f in folders if f]
    if not folders:
        sys.exit(f"config: no folders listed in {path}")
    if any(".." in Path(f).parts for f in folders):
        sys.exit("config: folder names must not contain '..'")
    ends = {}
    for name in ("source", "target"):
        ends[name] = _endpoint(raw.get(name, {}), name) if name in need else Endpoint("", "")
    return Config(ends["source"], ends["target"], folders)


def select_folders(available: list[str], only: list[str] | None, where: str = "config") -> list[str]:
    if not only:
        return available
    wanted = [o.strip("/") for o in only]
    unknown = [w for w in wanted if w not in available]
    if unknown:
        sys.exit(f"--only: not in {where}: {', '.join(unknown)}")
    return wanted


# --------------------------------------------------------------------------- listing (pelicanfs)

def make_fs(endpoint: Endpoint, token: str | None = None) -> PelicanFileSystem:
    """pelicanfs filesystem. With `token` it sends that bearer token; without, it
    finds one itself if a namespace needs it (via `pelican token fetch`)."""
    if token:
        return PelicanFileSystem(endpoint.federation, headers={"Authorization": f"Bearer {token}"})
    return PelicanFileSystem(endpoint.federation)


# --------------------------------------------------------------------------- token (.env)

ENV_FILE = REPO_ROOT / ".env"
TOKEN_VAR = "BEARER_TOKEN"


def load_token() -> str | None:
    """The bearer token: TOKEN_VAR from .env, else from the environment. Never log it."""
    token = ""
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text().splitlines():
            m = re.match(rf"\s*(?:export\s+)?{TOKEN_VAR}\s*=\s*(.*)", line)
            if m:
                token = m.group(1).strip().strip("'\"").strip()
    return token or os.environ.get(TOKEN_VAR, "").strip() or None


def token_expiry(token: str) -> datetime | None:
    """The `exp` claim of a JWT as local time, or None if it can't be read."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return datetime.fromtimestamp(int(claims["exp"]))
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def remote_files(fs: PelicanFileSystem, path: str) -> dict[str, int]:
    """{relative path: size} of every file under a remote collection.

    Raises FileNotFoundError if the collection doesn't exist.
    """
    base = path.rstrip("/") + "/"
    found = fs.find(path, detail=True)
    return {name[len(base):]: int(info.get("size") or 0)
            for name, info in found.items()
            if info.get("type") != "directory" and name.startswith(base)}


def remote_subfolders(fs: PelicanFileSystem, path: str) -> set[str]:
    """Names of the sub-collections directly under a remote collection."""
    return {PurePosixPath(e["name"].rstrip("/")).name
            for e in fs.ls(path, detail=True) if e.get("type") == "directory"}


def check_folders_exist(fs: PelicanFileSystem, endpoint: Endpoint, folders: list[str]) -> None:
    """Stop the run unless every folder exists as a collection on `endpoint`.

    Lists each parent collection once (the namespace itself for top-level names)
    and compares names exactly (case-sensitive). Exits with status 2 on any miss.
    """
    by_parent: dict[str, list[str]] = {}
    for f in folders:
        parent, _, name = f.rpartition("/")
        by_parent.setdefault(parent, []).append(name)

    missing: list[str] = []
    for parent, names in sorted(by_parent.items()):
        url = endpoint.url(parent)
        try:
            available = remote_subfolders(fs, endpoint.path(parent))
        except FileNotFoundError:
            available = set()
        except Exception as exc:  # noqa: BLE001
            log.error("Cannot list %s: %s: %s", url, type(exc).__name__, exc)
            sys.exit("Pre-check failed: could not list the source; no script was written.")
        log.info("Pre-check: %s has %d folder(s)", url, len(available))
        bad = [n for n in names if n not in available]
        for name in bad:
            full = f"{parent}/{name}" if parent else name
            missing.append(full)
            close = sorted(a for a in available if a.lower() == name.lower())
            hint = f" (did you mean {close[0]!r}?)" if close else ""
            log.error("Not found in source: %s%s", full, hint)
        if bad:
            log.error("Available under %s: %s", url, ", ".join(sorted(available)) or "(none)")

    if missing:
        log.error("Pre-check failed: %d folder(s) in the config are not in the source: %s",
                  len(missing), ", ".join(missing))
        sys.exit(2)
    log.info("Pre-check passed: all %d folder(s) exist in the source", len(folders))


# --------------------------------------------------------------------------- pelican CLI scripts

def encode_path(path: str) -> str:
    """Percent-encode a raw namespace path exactly once, keeping '/'.

    The only place paths are URL-encoded: '0%V Test 1' -> '0%25V%20Test%201'.
    Local paths are never encoded.
    """
    return quote(path, safe="/")


def cli_url(endpoint: Endpoint, folder: str = "", rel: str = "") -> str:
    """pelican:// URL for `pelican object get|put`."""
    return endpoint.federation + encode_path(endpoint.path(folder, rel))


# --------------------------------------------------------------------------- origin lookup (director)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None  # surface the 307 instead of following it


_opener = urllib.request.build_opener(_NoRedirect)


def _http(req: urllib.request.Request, timeout: float = 30) -> tuple[int, dict[str, str], bytes]:
    # Some federation servers refuse Python's default User-Agent with 403.
    req.add_header("User-Agent", "osdf-copy-scripts/1.0")
    try:
        with _opener.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


def director_url(endpoint: Endpoint) -> str:
    """The federation's director, from <federation host>/.well-known/pelican-configuration."""
    host = urlparse(endpoint.federation).netloc
    status, _, body = _http(urllib.request.Request(f"https://{host}/.well-known/pelican-configuration"))
    if status != 200:
        raise RuntimeError(f"federation discovery at {host} returned HTTP {status}")
    return json.loads(body)["director_endpoint"].rstrip("/")


@dataclass(frozen=True)
class Origin:
    url: str             # HTTPS URL of the object at its origin
    require_token: bool  # the namespace needs a bearer token to read


def origin_url(director: str, raw_path: str, attempts: int = 3) -> Origin:
    """Where the origin serves `raw_path` (an unencoded namespace path).

    Asks the director's origin endpoint and returns its redirect target without
    following it, plus whether the namespace requires a token (from the
    X-Pelican-Namespace header). The director needs no token for this.
    Retries transient failures; raises RuntimeError otherwise.
    """
    url = f"{director}/api/v1.0/director/origin{encode_path(raw_path)}"
    last = ""
    for attempt in range(attempts):
        try:
            status, headers, _ = _http(urllib.request.Request(url))
        except OSError as exc:
            status, headers, last = 0, {}, f"{type(exc).__name__}: {exc}"
        lower = {k.lower(): v for k, v in headers.items()}
        location = lower.get("location", "")
        if status in (302, 307) and location.startswith("https://"):
            ns = lower.get("x-pelican-namespace", "")
            return Origin(location, "require-token=true" in ns.replace(" ", "").lower())
        if status:
            last = f"HTTP {status}"
        if status and status < 500:
            break
        time.sleep(2 ** attempt)
    raise RuntimeError(f"director has no origin for {raw_path} ({last})")


def origin_md5(url: str, token: str | None = None) -> str | None:
    """The origin's MD5 of an object, base64 as in its `Digest: md5=...` header, or None."""
    req = urllib.request.Request(url, method="HEAD", headers={"Want-Digest": "md5"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        status, headers, _ = _http(req, timeout=300)  # the origin may hash a big file first
    except OSError:
        return None
    if status != 200:
        return None
    for part in {k.lower(): v for k, v in headers.items()}.get("digest", "").split(","):
        algo, _, value = part.strip().partition("=")
        if algo.lower() == "md5" and value:
            return value
    return None


# One transfer: (source, target, size in bytes). A plan is [(folder, [Transfer, ...]), ...].
Transfer = tuple[str, str, int]
Plan = list[tuple[str, list[Transfer]]]

# Commands a generated script can use, one line per file:
#   fetch <https url> <local path> <size>    download with curl (defined in the script)
#   pelican object get <pelican url> <local path>
#   pelican object put <local path> <pelican url>
FETCH = "fetch"
PELICAN_GET = "pelican object get"
PELICAN_PUT = "pelican object put"
DOWNLOAD_COMMANDS = (FETCH, PELICAN_GET)

_SECTION = re.compile(r"^# --- (.+): \d+ file\(s\), ")

_FETCH_FUNCTION = r'''
# fetch <url> <local path> <expected size>: download with curl into <path>.part,
# check the size, then rename into place. curl -f never saves an error page;
# --retry retries timeouts and HTTP 408/429/5xx with backoff (not 401/403/404).
# With TOKEN=1 the token is reloaded from .env before every file and sent from
# a private temp file (-H @file); 3 auth failures in a row stop the script.
fetch() {
  local url=$1 dst=$2 size=$3 got code auth=()
  i=$((i + 1))
  echo "[$i/$N] $dst"
  mkdir -p "$(dirname "$dst")" || return 1
  if [ "$TOKEN" = 1 ]; then load_token || exit 3; auth=(-H "@$AUTH_HEADER"); fi
  if ! code=$(curl -f "${CURL_OUTPUT[@]}" --retry 4 --retry-connrefused --connect-timeout 30 \
      ${auth[@]+"${auth[@]}"} -w '%{http_code}' -o "$dst.part" "$url"); then
    rm -f "$dst.part"
    if [ "$TOKEN" = 1 ] && { [ "$code" = 401 ] || [ "$code" = 403 ]; }; then
      AUTH_FAILS=$((AUTH_FAILS + 1))
      if [ "$AUTH_FAILS" -ge 3 ]; then
        echo "Stopping: $AUTH_FAILS auth failures in a row (HTTP $code). The token may have" >&2
        echo "expired (expiry: $(token_expiry)). Put a fresh $TOKEN_VAR in .env, then run" >&2
        echo "scripts/verify.py to get a retry script for the remaining files." >&2
        exit 3
      fi
    fi
    return 1
  fi
  AUTH_FAILS=0
  got=$(wc -c < "$dst.part" | tr -d ' ')
  if [ "$got" != "$size" ]; then
    echo "size mismatch: got $got bytes, expected $size" >&2
    rm -f "$dst.part"; return 1
  fi
  mv -f "$dst.part" "$dst"
}
'''

# Token handling for scripts that need one. The token is read from .env (or the
# environment) and written only to a mktemp file (mode 600, removed on exit) that
# curl reads as a header: it never appears in the script, argv or the output.
_TOKEN_FUNCTIONS = r'''
TOKEN_VAR=BEARER_TOKEN
AUTH_HEADER=$(mktemp "${TMPDIR:-/tmp}/osdf-auth.XXXXXX") || exit 1
trap 'rm -f "$AUTH_HEADER"' EXIT
load_token() {
  local tok=""
  if [ -f .env ]; then
    tok=$(sed -n -E "s/^[[:space:]]*(export[[:space:]]+)?$TOKEN_VAR[[:space:]]*=[[:space:]]*//p" .env \
      | tail -n 1 | tr -d "\"' \r")
  fi
  [ -n "$tok" ] || tok=${BEARER_TOKEN:-}
  if [ -z "$tok" ]; then echo "No token: set $TOKEN_VAR in .env" >&2; return 1; fi
  printf 'Authorization: Bearer %s\n' "$tok" > "$AUTH_HEADER"
}
token_expiry() {  # the token's exp claim as local time; never prints the token
  sed -n 's/^Authorization: Bearer //p' "$AUTH_HEADER" | python3 -c 'import sys, json, base64, datetime
p = sys.stdin.read().strip().split(".")[1]; p += "=" * (-len(p) % 4)
print(datetime.datetime.fromtimestamp(json.loads(base64.urlsafe_b64decode(p))["exp"]).strftime("%Y-%m-%d %H:%M"))' \
    2>/dev/null || echo unknown
}
'''

# Run once before the first file: stop early if the token is missing or rejected.
_TOKEN_PREFLIGHT = r'''
load_token || exit 1
echo "Token expires: $(token_expiry)"
code=$(curl -sS -o /dev/null -I -H "@$AUTH_HEADER" -w '%{http_code}' "$FIRST_URL")
case "$code" in
  200) echo "Token accepted by the origin." ;;
  401|403) echo "Token rejected by the origin (HTTP $code): check $TOKEN_VAR in .env (expiry, scope)." >&2
           exit 1 ;;
  *) echo "Token check returned HTTP $code; continuing." >&2 ;;
esac
'''


def write_transfer_script(path: Path, command: str, header: list[str], plan: Plan,
                          generator: str, token: bool = False, progress: bool = False) -> None:
    """Write a bash script with one `<command> '<src>' '<dst>'` line per file.

    `command` is FETCH, PELICAN_GET or PELICAN_PUT. With `progress` (FETCH only)
    curl draws a progress bar per file instead of running silently: the script's
    CURL_OUTPUT line, which you can also edit by hand. With `token` (FETCH only) the
    script sends BEARER_TOKEN from .env and checks it before the first file; the
    header then has a `# Token:` line. Sections start with a
    `# --- <folder>: N file(s), size` comment (read back by read_transfer_script).
    A failed file doesn't stop the run; its source is appended to
    logs/<script name>-run-<time>-failed.txt. Also writes <script>-files.csv
    with folder, source, target and size.
    """
    n = sum(len(files) for _, files in plan)
    total = sum(size for _, files in plan for _, _, size in files)
    q = shlex.quote
    lines = [
        "#!/usr/bin/env bash",
        f"# Generated by scripts/{generator} at {datetime.now().isoformat(timespec='seconds')}",
        *[f"# {h}" for h in header],
        *([f"# Token:   required ({TOKEN_VAR} from .env, read before every file)"] if token else []),
        f"# Folders: {', '.join(folder for folder, _ in plan)}",
        f"# Files:   {n} ({human_bytes(total)})",
        "#",
        f"# One `{command} <source> <target>` per file. Local paths are relative to",
        "# the repo root (the script cd's there first). A failed file doesn't stop",
        "# the run: its source is appended to the failed list in logs/.",
        "",
        "set -u",
        'cd "$(dirname "${BASH_SOURCE[0]}")/.." || exit 1',
        "mkdir -p logs",
        f'FAILED_LIST="logs/{path.stem}-run-$(date +%Y%m%d-%H%M%S)-failed.txt"',
        ': > "$FAILED_LIST"',
        "failed() { echo \"FAILED: $1\" >&2; printf '%s\\n' \"$1\" >> \"$FAILED_LIST\"; }",
    ]
    if command == FETCH:
        lines += [
            f"N={n}; i=0", f"TOKEN={int(token)}; AUTH_FAILS=0",
            "# curl output per file: (-#) progress bar, (-sS) silent except errors.",
            f"CURL_OUTPUT=({'-#' if progress else '-sS'})",
            *_FETCH_FUNCTION.strip("\n").splitlines(),
        ]
        first = next((src for _, files in plan for src, _, _ in files), None)
        if token:
            lines += _TOKEN_FUNCTIONS.strip("\n").splitlines()
            if first:
                lines += ["", f"FIRST_URL={q(first)}", *_TOKEN_PREFLIGHT.strip("\n").splitlines()]
    lines.append("")
    for folder, files in plan:
        size = sum(s for _, _, s in files)
        summary = f"{folder}: {len(files)} file(s), {human_bytes(size)}"
        lines.append(f"# --- {summary}")
        lines.append(f"echo {q('=== ' + summary)}")
        for src, dst, nbytes in files:
            extra = f" {nbytes}" if command == FETCH else ""
            lines.append(f"{command} {q(src)} {q(dst)}{extra} || failed {q(src)}")
        lines.append("")
    lines += [
        'n_failed=$(wc -l < "$FAILED_LIST" | tr -d " ")',
        f'echo "Done: $(({n} - n_failed))/{n} file(s) transferred, $n_failed failed."',
        'if [ "$n_failed" -gt 0 ]; then echo "Failed sources: $FAILED_LIST"; exit 1; fi',
        'rm -f "$FAILED_LIST"',
        "",
    ]
    path.write_text("\n".join(lines))
    path.chmod(0o755)

    with open(path.with_name(path.stem + "-files.csv"), "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["folder", "source", "target", "size"])
        for folder, files in plan:
            w.writerows([folder, src, dst, size] for src, dst, size in files)


def read_files_csv(path: Path) -> Plan:
    """Read a <script>-files.csv back into a Plan (folders in file order)."""
    plan: dict[str, list[Transfer]] = {}
    with open(path, newline="") as fh:
        for row in csv.DictReader(fh):
            plan.setdefault(row["folder"], []).append((row["source"], row["target"], int(row["size"])))
    return list(plan.items())


def read_transfer_script(path: Path, commands: tuple[str, ...]
                         ) -> tuple[dict[str, str], list[tuple[str, list[tuple[str, str]]]]]:
    """Parse a script written by write_transfer_script.

    Reads the lines that start with one of `commands`. Returns (header fields
    such as {"Source": ...}, [(folder, [(src, dst), ...]), ...]).
    """
    header: dict[str, str] = {}
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if (m := _SECTION.match(line)):
            sections.append((m.group(1), []))
        elif line.startswith("# ") and ":" in line and not sections:
            key, _, val = line[2:].partition(":")
            header.setdefault(key.strip(), val.strip())
        elif (cmd := next((c for c in commands if line.startswith(c + " ")), None)):
            parts = shlex.split(line[len(cmd):])
            # <command> <src> <dst> [size] || failed <src>
            if len(parts) < 2 or not sections:
                sys.exit(f"{path}:{lineno}: unexpected line: {line[:120]}")
            sections[-1][1].append((parts[0], parts[1]))
    return header, sections


# --------------------------------------------------------------------------- output / logging

def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


_JWT = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")


class _RedactingStdout(io.TextIOBase):
    """Wraps stdout so bearer tokens (JWTs) are never echoed to the terminal.

    pelicanfs echoes the output of `pelican token fetch` when it finds a token, and
    its own token filter can miss a token split across reads. Text is held until a
    newline (or a flush with no possible token in it) and JWTs are replaced before
    reaching the real stdout.
    """

    class _Bytes:
        def __init__(self, outer):
            self.outer = outer

        def write(self, b: bytes) -> int:
            self.outer.write(b.decode("utf-8", errors="replace"))
            return len(b)

        def flush(self) -> None:
            self.outer.flush()

    def __init__(self, real):
        self.real = real
        self.buf = ""
        self.lock = threading.Lock()
        self.buffer = self._Bytes(self)

    def writable(self) -> bool:
        return True

    def write(self, s: str) -> int:
        with self.lock:
            self.buf += s
            if "\n" in self.buf:
                head, _, self.buf = self.buf.rpartition("\n")
                self.real.write(_JWT.sub("[TOKEN_REDACTED]", head + "\n"))
        return len(s)

    def flush(self) -> None:
        with self.lock:
            if self.buf and "eyJ" not in self.buf:
                self.real.write(self.buf)
                self.buf = ""
            self.real.flush()

    def isatty(self) -> bool:
        return self.real.isatty()

    def fileno(self) -> int:
        return self.real.fileno()


def setup_logging(name: str) -> Path:
    """Log to stderr and logs/<name>-<timestamp>.log; returns the log file path."""
    if not isinstance(sys.stdout, _RedactingStdout):
        sys.stdout = _RedactingStdout(sys.stdout)
    LOG_DIR.mkdir(exist_ok=True)
    logfile = LOG_DIR / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(logfile)
    sh = logging.StreamHandler(sys.stderr)
    for h in (fh, sh):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)
    log.propagate = False
    # pelicanfs/fsspec warnings go to the same places; their debug output can contain tokens.
    for lib in ("pelicanfs", "fsspec"):
        lg = logging.getLogger(lib)
        lg.setLevel(logging.WARNING)
        lg.addHandler(fh)
        lg.addHandler(sh)
        lg.propagate = False
    return logfile
