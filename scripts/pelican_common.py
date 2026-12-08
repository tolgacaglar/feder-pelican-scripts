"""Shared helpers for the OSDF copy scripts (download.py / upload.py).

Transfers are done with the `pelican` command-line client. The bearer token is
read from BEARER_TOKEN (environment or the repo's .env) and handed to pelican
through a private temporary token file, since `pelican -t` expects a file.
"""

import argparse
import contextlib
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "config" / "transfer.toml"
DATA_DIR = REPO_ROOT / "data"
LOG_DIR = REPO_ROOT / "logs"

log = logging.getLogger("osdf-copy")


# --------------------------------------------------------------------------- config

@dataclass(frozen=True)
class Endpoint:
    federation: str
    namespace: str

    def url(self, folder: str, rel: str = "") -> str:
        parts = [self.namespace.strip("/"), folder.strip("/")]
        if rel:
            parts.append(rel.strip("/"))
        return f"{self.federation}/" + "/".join(parts)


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


# --------------------------------------------------------------------------- token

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
        sys.exit("BEARER_TOKEN not set (put it in .env or the environment)")
    return token


@contextlib.contextmanager
def token_file(token: str):
    """Write the token to a 0600 temp file for `pelican -t`, delete it afterwards."""
    fd, path = tempfile.mkstemp(prefix="pelican-token-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(token + "\n")
        yield path
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)


# --------------------------------------------------------------------------- pelican

def pelican_bin() -> str:
    exe = shutil.which("pelican")
    if not exe:
        sys.exit("`pelican` CLI not found on PATH")
    return exe


def run_pelican(args: list[str], progress: "Progress | None" = None) -> bool:
    """Run a pelican command, streaming its output into the log. True on success.

    If a Progress is given it reports periodically while the command runs.
    """
    cmd = [pelican_bin(), *args]
    log.info("$ %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    assert proc.stdout is not None
    if progress:
        progress.start()
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line:
                log.info("  pelican: %s", line)
        rc = proc.wait()
    finally:
        if progress:
            progress.stop()
    if rc != 0:
        log.error("pelican exited with code %d", rc)
    return rc == 0


def remote_stat(url: str, tokfile: str, checksum: bool) -> dict:
    args = [pelican_bin(), "object", "stat", "--json", "-t", tokfile]
    if checksum:
        args += ["--checksums", "md5"]
    res = subprocess.run([*args, url], capture_output=True, text=True)
    if res.returncode != 0:
        msg = (res.stderr or res.stdout).strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f"exit code {res.returncode}")
    # The JSON object is the last non-empty line; log lines may precede it.
    lines = [l for l in res.stdout.splitlines() if l.strip().startswith("{")]
    if not lines:
        raise RuntimeError(f"unexpected stat output: {res.stdout.strip()!r}")
    return json.loads(lines[-1])


def remote_collections(url: str, tokfile: str) -> set[str]:
    """Names of the sub-folders (one level) directly under a remote collection.

    Raises RuntimeError if the collection can't be listed.
    """
    res = subprocess.run([pelican_bin(), "object", "ls", "-C", "--json", "-t", tokfile, url],
                         capture_output=True, text=True)
    lines = [l for l in res.stdout.splitlines() if l.strip().startswith("[")]
    if res.returncode != 0 or not lines:
        msg = (res.stderr or res.stdout).strip().splitlines()
        raise RuntimeError(msg[-1] if msg else f"exit code {res.returncode}")
    return {PurePosixPath(str(n)).name for n in json.loads(lines[-1])}


def check_folders_exist(endpoint: "Endpoint", folders: list[str], tokfile: str) -> None:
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
        url = endpoint.url(parent) if parent else f"{endpoint.federation}{endpoint.namespace}"
        try:
            available = remote_collections(url, tokfile)
        except RuntimeError as exc:
            log.error("Cannot list %s: %s", url, exc)
            sys.exit("Pre-check failed: could not list the source; nothing was downloaded.")
        log.info("Pre-check: %s has %d folder(s)", url, len(available))
        for name in names:
            if name not in available:
                full = f"{parent}/{name}" if parent else name
                missing.append(full)
                close = sorted(a for a in available if a.lower() == name.lower())
                hint = f" (did you mean {close[0]!r}?)" if close else ""
                log.error("Not found in source: %s%s", full, hint)
        if any(n not in available for n in names):
            log.error("Available under %s: %s", url, ", ".join(sorted(available)) or "(none)")

    if missing:
        log.error("Pre-check failed: %d folder(s) in the config are not in the source: %s",
                  len(missing), ", ".join(missing))
        sys.exit(2)
    log.info("Pre-check passed: all %d folder(s) exist in the source", len(folders))


def remote_totals(url: str, tokfile: str) -> tuple[int, int] | None:
    """(total bytes, file count) of a remote collection, or None if it can't be listed."""
    res = subprocess.run([pelican_bin(), "object", "ls", "-r", "-O", "-l", "--json",
                          "-t", tokfile, url], capture_output=True, text=True)
    if res.returncode != 0:
        return None
    lines = [l for l in res.stdout.splitlines() if l.strip().startswith("[")]
    if not lines:
        return None
    try:
        entries = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None
    files = [e for e in entries if not e.get("IsCollection")]
    return sum(int(e.get("Size") or 0) for e in files), len(files)


def local_totals(path: Path) -> tuple[int, int]:
    """(total bytes, file count) under a local directory; missing dir counts as empty."""
    total = count = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.stat(os.path.join(root, name)).st_size
                count += 1
    return total, count


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


class Progress:
    """Logs '<label>: done / total (pct), files, rate' every `interval` seconds.

    `measure` returns (bytes, files) transferred so far; `total` is the expected
    (bytes, files), or None if unknown.
    """

    def __init__(self, label: str, measure: Callable[[], tuple[int, int] | None],
                 total: tuple[int, int] | None, interval: float):
        self.label, self.measure, self.total, self.interval = label, measure, total, interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._t0 = 0.0
        self._baseline = 0

    def start(self) -> None:
        if self.interval <= 0:
            return
        self._t0 = time.monotonic()
        first = self.measure()
        self._baseline = first[0] if first else 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.report()
            except Exception as exc:  # noqa: BLE001 - progress must never break a transfer
                log.debug("progress check failed: %s", exc)

    def report(self) -> None:
        now = self.measure()
        if now is None:
            log.info("%s: progress unavailable", self.label)
            return
        done_b, done_f = now
        elapsed = max(time.monotonic() - self._t0, 1e-6)
        rate = max(done_b - self._baseline, 0) / elapsed
        if self.total:
            tot_b, tot_f = self.total
            pct = 100 * done_b / tot_b if tot_b else 100.0
            msg = (f"{human_bytes(done_b)} / {human_bytes(tot_b)} ({pct:.0f}%), "
                   f"{done_f}/{tot_f} files, {human_bytes(rate)}/s")
            if rate > 0 and tot_b > done_b:
                eta = int((tot_b - done_b) / rate)
                msg += f", ETA {eta // 3600}h{eta % 3600 // 60:02d}m{eta % 60:02d}s"
        else:
            msg = f"{human_bytes(done_b)}, {done_f} files, {human_bytes(rate)}/s"
        log.info("%s: %s", self.label, msg)


def local_md5(path: Path) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "md5").hexdigest()


def verify_folder(local_dir: Path, remote: Endpoint, folder: str, tokfile: str,
                  checksum: bool, workers: int) -> list[str]:
    """Compare every local file under local_dir with its remote counterpart.

    Always compares sizes; with checksum=True also compares md5.
    Returns a list of human-readable problems (empty means all good).
    """
    files = sorted(p for p in local_dir.rglob("*") if p.is_file())
    if not files:
        return [f"{folder}: no local files found under {local_dir}"]

    def check(p: Path) -> str | None:
        rel = p.relative_to(local_dir).as_posix()
        url = remote.url(folder, rel)
        try:
            info = remote_stat(url, tokfile, checksum)
        except Exception as exc:  # noqa: BLE001 - report and keep going
            return f"{folder}/{rel}: stat failed: {exc}"
        size = p.stat().st_size
        if info.get("Size") != size:
            return f"{folder}/{rel}: size mismatch local={size} remote={info.get('Size')}"
        if checksum:
            remote_md5 = (info.get("checksums") or {}).get("md5")
            if not remote_md5:
                return f"{folder}/{rel}: remote did not return an md5 checksum"
            if remote_md5 != local_md5(p):
                return f"{folder}/{rel}: md5 mismatch"
        return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        problems = [r for r in pool.map(check, files) if r]
    log.info("%s: verified %d file(s) (%s), %d problem(s)",
             folder, len(files), "size+md5" if checksum else "size", len(problems))
    return problems


# --------------------------------------------------------------------------- cli / logging

def base_parser(description: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description)
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                    help=f"config file (default: {DEFAULT_CONFIG.relative_to(REPO_ROOT)})")
    ap.add_argument("--only", nargs="+", metavar="FOLDER",
                    help="process only these folders from the config")
    ap.add_argument("--dry-run", action="store_true",
                    help="pass --dry-run to pelican; nothing is transferred or deleted")
    ap.add_argument("--verify", action="store_true",
                    help="also compare md5 checksums (slower; origins must support it)")
    ap.add_argument("--no-size-check", action="store_true",
                    help="skip the post-transfer size comparison")
    ap.add_argument("--progress-interval", type=float, default=30, metavar="SECONDS",
                    help="seconds between progress lines during a transfer; 0 disables (default: 30)")
    ap.add_argument("--workers", type=int, default=8,
                    help="parallel stat calls during verification (default: 8)")
    return ap


def select_folders(cfg: Config, only: list[str] | None) -> list[str]:
    if not only:
        return cfg.folders
    wanted = [o.strip("/") for o in only]
    unknown = [w for w in wanted if w not in cfg.folders]
    if unknown:
        sys.exit(f"--only: not in config: {', '.join(unknown)}")
    return wanted


def setup_logging(name: str) -> Path:
    LOG_DIR.mkdir(exist_ok=True)
    logfile = LOG_DIR / f"{name}-{datetime.now():%Y%m%d-%H%M%S}.log"
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(logfile)
    sh = logging.StreamHandler()
    for h in (fh, sh):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)
    return logfile


def summarize(results: dict[str, list[str]], logfile: Path, dry_run: bool = False) -> int:
    failed = {f: p for f, p in results.items() if p}
    log.info("=" * 60)
    if dry_run:
        log.warning("DRY RUN: nothing was transferred, deleted or verified")
    log.info("Done: %d folder(s) ok, %d with problems", len(results) - len(failed), len(failed))
    for folder, problems in failed.items():
        log.error("[%s]", folder)
        for p in problems:
            log.error("    %s", p)
    log.info("Log: %s", logfile)
    return 1 if failed else 0
