"""Safely snapshot TFT Academy and send it to the private NUC ingest command."""

from __future__ import annotations

from contextlib import closing

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Sequence


APP_DIR = "TFTAcademy"
SOURCE_NAME = "tft-events.db"
REMOTE_COMMAND = "tactician-ingest-tft-academy"


def default_source(environ: dict[str, str] | os._Environ[str] = os.environ) -> Path:
    roaming = environ.get("APPDATA")
    if not roaming:
        raise RuntimeError("APPDATA is unavailable; pass --source explicitly")
    return Path(roaming) / APP_DIR / SOURCE_NAME


def default_state(environ: dict[str, str] | os._Environ[str] = os.environ) -> Path:
    base = environ.get("LOCALAPPDATA") or environ.get("APPDATA")
    if not base:
        raise RuntimeError("LOCALAPPDATA is unavailable; pass --state-file explicitly")
    return Path(base) / "Tactician" / "tft-academy-sync-state.json"


def create_snapshot(source: Path, destination: Path) -> str:
    """Use SQLite's online backup API so committed WAL pages are included."""
    if not source.is_file():
        raise FileNotFoundError("TFT Academy database was not found")
    source_uri = f"{source.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True, timeout=30)) as source_db:
        with closing(sqlite3.connect(destination)) as snapshot_db, snapshot_db:
            source_db.backup(snapshot_db)
            result = snapshot_db.execute("PRAGMA quick_check").fetchone()
            if not result or result[0] != "ok":
                raise sqlite3.DatabaseError("snapshot integrity check failed")
    digest = hashlib.sha256(destination.read_bytes()).hexdigest()
    return digest


def _load_digest(state_file: Path) -> str | None:
    try:
        value = json.loads(state_file.read_text(encoding="utf-8"))
        digest = value.get("last_successful_sha256")
        return digest if isinstance(digest, str) else None
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def _save_digest(state_file: Path, digest: str) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = state_file.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"last_successful_sha256": digest}) + "\n", encoding="utf-8"
    )
    os.replace(temporary, state_file)


def transfer_snapshot(
    snapshot: Path,
    digest: str,
    ssh_target: str,
    retries: int,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    command: Sequence[str] = (
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
        ssh_target, REMOTE_COMMAND, digest,
    )
    for attempt in range(1, retries + 1):
        with snapshot.open("rb") as payload:
            completed = runner(
                command, stdin=payload, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=False, check=False,
            )
        if completed.returncode == 0:
            return
        if attempt < retries:
            sleep(min(30, 2 ** (attempt - 1)))
    raise RuntimeError(f"private transfer failed after {retries} attempts")


def sync(
    source: Path,
    state_file: Path,
    ssh_target: str,
    retries: int = 3,
    dry_run: bool = False,
    status: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    output: Callable[[str], None] = print,
) -> str:
    with tempfile.TemporaryDirectory(prefix="tactician-sync-") as directory:
        snapshot = Path(directory) / SOURCE_NAME
        digest = create_snapshot(source, snapshot)
        previous = _load_digest(state_file)
        if digest == previous:
            output("status=no-change; no personal data transferred")
            return "no-change"
        if status or dry_run:
            mode = "status" if status else "dry-run"
            output(f"status={mode}; pending snapshot; no personal data transferred")
            return "pending"
        transfer_snapshot(snapshot, digest, ssh_target, retries, runner=runner)
        _save_digest(state_file, digest)
        output("status=synchronized; production ingest completed")
        return "synchronized"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, help="override the APPDATA-discovered source")
    parser.add_argument("--state-file", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--ssh-target", default=os.environ.get("TACTICIAN_SYNC_SSH_TARGET"))
    parser.add_argument("--retries", type=int, default=3)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--status", action="store_true")
    args = parser.parse_args()
    if args.retries < 1:
        parser.error("--retries must be at least 1")
    if not args.ssh_target and not (args.dry_run or args.status):
        parser.error("--ssh-target or TACTICIAN_SYNC_SSH_TARGET is required")
    try:
        sync(
            args.source or default_source(), args.state_file or default_state(),
            args.ssh_target or "unused", args.retries, args.dry_run, args.status,
        )
    except (OSError, RuntimeError, sqlite3.Error) as error:
        # Intentionally omit local paths, SSH destinations, command output, and DB data.
        print(f"status=error; {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
