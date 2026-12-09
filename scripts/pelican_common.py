"""Shared helpers for the OSDF copy scripts (download.py / upload.py).

Transfers use pelicanfs (an fsspec filesystem for Pelican federations), one file
at a time per worker, so every file is tracked individually:

  * live tqdm progress bars (overall per folder + one per file in flight)
  * a log line per finished file, plus a periodic summary line per folder
  * a CSV manifest per run (logs/<script>-<timestamp>-manifest.csv)

Authentication: with --use-token the BEARER_TOKEN from .env / the environment is
sent as an Authorization header. Without it pelicanfs discovers a token itself,
which may end in an interactive browser (OIDC device) login.
"""

import argparse
import csv
import io
import logging
import os
import re
import shutil
import sys
import threading
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from fsspec.callbacks import Callback
from pelicanfs.core import PelicanFileSystem
from tqdm import tqdm

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "transfer.toml"
DATA_DIR = REPO_ROOT / "data"
LOG_DIR = REPO_ROOT / "logs"

log = logging.getLogger("osdf-copy")


# --------------------------------------------------------------------------- config

@dataclass(frozen=True)
class Endpoint:
    federation: str  # e.g. pelican://osg-htc.org
    namespace: str   # e.g. /ndp/private/feder

    def path(self, folder: str = "", rel: str = "") -> str:
        """Namespace path, as pelicanfs takes it: /<namespace>/<folder>/<rel>."""
        parts = [self.namespace.strip("/"), folder.strip("/"), rel.strip("/")]
        return "/" + "/".join(p for p in parts if p)

    def local_dir(self, folder: str = "") -> Path:
        """Local staging directory mirroring the namespace: data/<namespace>/<folder>."""
        return DATA_DIR.joinpath(*PurePosixPath(self.path(folder)).parts[1:])

    def url(self, folder: str = "", rel: str = "") -> str:
        """Full pelican:// URL, for messages."""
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


# --------------------------------------------------------------------------- token / fs

def read_token() -> str:
    token = os.environ.get("BEARER_TOKEN", "").strip()
    env_file = REPO_ROOT / ".env"
    if not token and env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):]
            key, sep, val = line.partition("=")
            if sep and key.strip() == "BEARER_TOKEN":
                token = val.strip().strip("'\"")
    token = token.removeprefix("Bearer ").strip()
    if not token:
        sys.exit("--use-token given but BEARER_TOKEN is not set (put it in .env or the environment)")
    return token


def make_fs(endpoint: Endpoint, token: str | None) -> PelicanFileSystem:
    kwargs = {"headers": {"Authorization": f"Bearer {token}"}} if token else {}
    return PelicanFileSystem(endpoint.federation, **kwargs)


# --------------------------------------------------------------------------- listings

def remote_files(fs: PelicanFileSystem, path: str) -> dict[str, int]:
    """{relative path: size} of every file under a remote collection.

    Raises FileNotFoundError if the collection doesn't exist.
    """
    base = path.rstrip("/") + "/"
    found = fs.find(path, detail=True)
    return {name[len(base):]: int(info.get("size") or 0)
            for name, info in found.items()
            if info.get("type") != "directory" and name.startswith(base)}


def local_files(path: Path) -> dict[str, int]:
    """{relative posix path: size} of every file under a local directory."""
    out = {}
    for root, _dirs, names in os.walk(path):
        for name in names:
            p = Path(root, name)
            out[p.relative_to(path).as_posix()] = p.stat().st_size
    return out


def remote_subfolders(fs: PelicanFileSystem, path: str) -> set[str]:
    """Names of the sub-collections directly under a remote collection (pelicanfs)."""
    return {PurePosixPath(e["name"].rstrip("/")).name
            for e in fs.ls(path, detail=True) if e.get("type") == "directory"}


# --------------------------------------------------------------------------- pelican CLI

def cli_url(endpoint: Endpoint, folder: str = "", rel: str = "") -> str:
    """pelican:// URL for `pelican object get`.

    The CLI parses its argument as a URL, so characters with URL meaning are
    escaped: '%' -> %25 (a raw '%' is an "invalid URL escape"), '#' -> %23 and
    '?' -> %3F. Spaces stay as real spaces, which the CLI accepts.
    """
    path = endpoint.path(folder, rel)
    for ch, enc in (("%", "%25"), ("#", "%23"), ("?", "%3F")):
        path = path.replace(ch, enc)
    return endpoint.federation + path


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
            sys.exit("Pre-check failed: could not list the source; nothing was downloaded.")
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


# --------------------------------------------------------------------------- tracking

def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def human_secs(s: float) -> str:
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m{s % 60:02d}s"


class Manifest:
    """CSV with one row per file, appended (and flushed) as each file finishes."""

    FIELDS = ["folder", "file", "source", "destination", "expected_size", "actual_size",
              "status", "attempts", "started", "finished", "seconds", "error"]

    def __init__(self, path: Path):
        self.path = path
        self._fh = open(path, "w", newline="")
        self._w = csv.DictWriter(self._fh, fieldnames=self.FIELDS)
        self._w.writeheader()
        self._lock = threading.Lock()

    def row(self, **kw) -> None:
        with self._lock:
            self._w.writerow({k: kw.get(k, "") for k in self.FIELDS})
            self._fh.flush()

    def close(self) -> None:
        self._fh.close()


@dataclass
class Item:
    rel: str   # path relative to the folder
    src: str   # remote namespace path or local path
    dst: str   # local path or remote namespace path
    size: int  # expected size in bytes


class FolderTracker:
    """Progress for one folder: overall tqdm bar, counters and periodic summary lines."""

    def __init__(self, folder: str, total_bytes: int, total_files: int, interval: float):
        self.folder, self.total_bytes, self.total_files = folder, total_bytes, total_files
        self.done_bytes = 0
        self.done_files = 0
        self.failed_files = 0
        self.lock = threading.Lock()
        self.t0 = time.monotonic()
        self.bar = tqdm(total=total_bytes, unit="B", unit_scale=True, unit_divisor=1000,
                        desc=folder, position=0, dynamic_ncols=True, disable=None)
        self._stop = threading.Event()
        self._thread = None
        if interval > 0:
            self._thread = threading.Thread(target=self._periodic, args=(interval,), daemon=True)
            self._thread.start()

    def add_bytes(self, n: int) -> None:
        with self.lock:
            self.done_bytes += n
        self.bar.update(n)

    def file_done(self, ok: bool) -> None:
        with self.lock:
            if ok:
                self.done_files += 1
            else:
                self.failed_files += 1
        self.bar.set_postfix_str(f"{self.done_files}/{self.total_files} files"
                                 + (f", {self.failed_files} failed" if self.failed_files else ""))

    def summary(self) -> str:
        with self.lock:
            b, f, x = self.done_bytes, self.done_files, self.failed_files
        elapsed = max(time.monotonic() - self.t0, 1e-6)
        rate = b / elapsed
        pct = 100 * b / self.total_bytes if self.total_bytes else 100.0
        msg = (f"{human_bytes(b)} / {human_bytes(self.total_bytes)} ({pct:.0f}%), "
               f"{f}/{self.total_files} files, {human_bytes(rate)}/s")
        if x:
            msg += f", {x} failed"
        if rate > 0 and self.total_bytes > b:
            msg += f", ETA {human_secs((self.total_bytes - b) / rate)}"
        return msg

    def _periodic(self, interval: float) -> None:
        while not self._stop.wait(interval):
            log.info("%s: %s", self.folder, self.summary())

    def close(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()
        self.bar.close()


class _FileCallback(Callback):
    """fsspec callback: feeds byte progress into a per-file bar and the folder tracker."""

    def __init__(self, tracker: FolderTracker, label: str, size: int):
        super().__init__(size=size)
        self.tracker = tracker
        self.sent = 0  # bytes reported to the tracker for this attempt
        self.bar = tqdm(total=size, unit="B", unit_scale=True, unit_divisor=1000,
                        desc=label[-40:], leave=False, dynamic_ncols=True, disable=None)

    def call(self, *args, **kwargs):
        delta = (self.value or 0) - self.sent
        if delta:
            self.sent += delta
            self.bar.update(delta)
            self.tracker.add_bytes(delta)

    def rollback(self) -> None:
        """Undo this attempt's bytes (before a retry or on failure)."""
        if self.sent:
            self.tracker.add_bytes(-self.sent)
            self.bar.reset()
        self.sent = 0
        self.value = 0

    def close(self) -> None:
        self.bar.close()


def transfer_items(folder: str, items: list[Item], transfer: Callable[[Item, Callback], None],
                   check_size: Callable[[Item], int] | None, manifest: Manifest, *,
                   jobs: int, retries: int, interval: float) -> list[str]:
    """Copy every item with retries, tracking each file. Returns problem strings.

    `transfer(item, callback)` copies one file; `check_size(item)` returns the size
    found at the destination afterwards (None disables the size check).
    """
    total = sum(i.size for i in items)
    log.info("%s: %d file(s), %s to transfer", folder, len(items), human_bytes(total))
    tracker = FolderTracker(folder, total, len(items), interval)

    def one(item: Item) -> str | None:
        started = datetime.now()
        t0 = time.monotonic()
        err = ""
        actual: int | str = ""
        attempts = 0
        cb = _FileCallback(tracker, item.rel, item.size)
        try:
            for attempts in range(1, retries + 2):
                try:
                    transfer(item, cb)
                    if check_size:
                        actual = check_size(item)
                        if actual != item.size:
                            raise RuntimeError(f"size mismatch: expected {item.size}, got {actual}")
                    # Account for any bytes the transfer didn't report through the callback.
                    if cb.sent != item.size:
                        tracker.add_bytes(item.size - cb.sent)
                        cb.sent = item.size
                    err = ""
                    break
                except Exception as exc:  # noqa: BLE001 - retry, then record the failure
                    cb.rollback()
                    err = f"{type(exc).__name__}: {exc}"
                    if attempts <= retries:
                        log.warning("%s/%s: attempt %d failed (%s); retrying",
                                    folder, item.rel, attempts, err)
                        time.sleep(min(5 * attempts, 30))
        finally:
            cb.close()
        secs = time.monotonic() - t0
        ok = not err
        tracker.file_done(ok)
        manifest.row(folder=folder, file=item.rel, source=item.src, destination=item.dst,
                     expected_size=item.size, actual_size=actual,
                     status="ok" if ok else "failed", attempts=attempts,
                     started=started.isoformat(timespec="seconds"),
                     finished=datetime.now().isoformat(timespec="seconds"),
                     seconds=f"{secs:.1f}", error=err)
        if ok:
            log.info("OK   %s/%s  %s in %.1fs (%s/s)", folder, item.rel, human_bytes(item.size),
                     secs, human_bytes(item.size / max(secs, 1e-6)))
            return None
        log.error("FAIL %s/%s  %s", folder, item.rel, err)
        return f"{folder}/{item.rel}: {err}"

    problems: list[str] = []
    try:
        if items:
            # First file on its own: if a token has to be obtained (possibly via a
            # browser login) it happens once, not in every worker at the same time.
            if (p := one(items[0])):
                problems.append(p)
            with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
                for fut in as_completed([pool.submit(one, it) for it in items[1:]]):
                    if (p := fut.result()):
                        problems.append(p)
    finally:
        tracker.close()
    log.info("%s: finished: %s", folder, tracker.summary())
    return problems


def log_dry_run(folder: str, items: list[Item], manifest: Manifest) -> None:
    for it in items:
        log.info("would copy %s -> %s (%s)", it.src, it.dst, human_bytes(it.size))
        manifest.row(folder=folder, file=it.rel, source=it.src, destination=it.dst,
                     expected_size=it.size, status="dry-run")
    log.info("%s: would copy %d file(s), %s", folder, len(items),
             human_bytes(sum(i.size for i in items)))


def rmtree_if_exists(path: Path) -> None:
    if path.exists():
        log.info("removing existing %s (re-download)", path)
        shutil.rmtree(path)


# --------------------------------------------------------------------------- output / logging

_JWT = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")


class _RedactingStdout(io.TextIOBase):
    """Wraps stdout so bearer tokens (JWTs) are never echoed to the terminal.

    pelicanfs echoes the output of its OIDC login helper, and its own token filter can
    miss a token split across reads. Text is held until a newline (or a flush with no
    possible token in it) and JWTs are replaced before reaching the real stdout.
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


class _TqdmHandler(logging.StreamHandler):
    """Console log handler that prints above the progress bars instead of through them."""

    def emit(self, record):
        try:
            tqdm.write(self.format(record), file=sys.stderr)
        except Exception:  # noqa: BLE001
            self.handleError(record)


def setup_logging(name: str, manifest: bool = True) -> tuple[Path, Manifest | None]:
    """Log to the terminal and logs/<name>-<timestamp>.log; optionally open a manifest CSV."""
    if not isinstance(sys.stdout, _RedactingStdout):
        sys.stdout = _RedactingStdout(sys.stdout)
    LOG_DIR.mkdir(exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    logfile = LOG_DIR / f"{name}-{stamp}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(logfile)
    sh = _TqdmHandler()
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
    return logfile, (Manifest(LOG_DIR / f"{name}-{stamp}-manifest.csv") if manifest else None)


# --------------------------------------------------------------------------- cli / summary

def base_parser(description: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                    help=f"config file (default: {DEFAULT_CONFIG.relative_to(REPO_ROOT)})")
    ap.add_argument("--use-token", action="store_true",
                    help="authenticate with BEARER_TOKEN from .env or the environment "
                         "(default: no token; pelicanfs may ask for a browser login)")
    ap.add_argument("--only", nargs="+", metavar="FOLDER",
                    help="process only these folders from the config")
    ap.add_argument("--dry-run", action="store_true",
                    help="list what would be copied; nothing is transferred or deleted")
    ap.add_argument("--jobs", type=int, default=4,
                    help="files transferred in parallel (default: 4)")
    ap.add_argument("--retries", type=int, default=2,
                    help="extra attempts per file after a failure (default: 2)")
    ap.add_argument("--no-size-check", action="store_true",
                    help="skip comparing each file's size at the destination")
    ap.add_argument("--progress-interval", type=float, default=30, metavar="SECONDS",
                    help="seconds between progress summary lines; 0 disables (default: 30)")
    return ap


def select_folders(cfg: Config, only: list[str] | None) -> list[str]:
    if not only:
        return cfg.folders
    wanted = [o.strip("/") for o in only]
    unknown = [w for w in wanted if w not in cfg.folders]
    if unknown:
        sys.exit(f"--only: not in config: {', '.join(unknown)}")
    return wanted


def summarize(results: dict[str, list[str]], logfile: Path, manifest: Manifest,
              dry_run: bool = False) -> int:
    manifest.close()
    failed = {f: p for f, p in results.items() if p}
    log.info("=" * 60)
    if dry_run:
        log.warning("DRY RUN: nothing was transferred or deleted")
    log.info("Done: %d folder(s) ok, %d with problems", len(results) - len(failed), len(failed))
    for folder, problems in failed.items():
        log.error("[%s] %d problem(s)", folder, len(problems))
        for p in problems[:20]:
            log.error("    %s", p)
        if len(problems) > 20:
            log.error("    ... %d more (see manifest)", len(problems) - 20)
    log.info("Log:      %s", logfile)
    log.info("Manifest: %s", manifest.path)
    return 1 if failed else 0
