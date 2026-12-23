"""
Move the vault and Google sign-in between the desktop and the cloud server.

  python cloud/move.py pack     bundle them into one file
  python cloud/move.py unpack   check that file, then swap it in

Works in both directions. Unpacking never deletes a vault: the old one is
renamed and kept next to the new one.

The bundle holds your Google sign-ins. Keep it out of the project folder and
delete it when the move is done.
"""

import hashlib
import io
import json
import os
import socket
import sys
import tarfile
from datetime import datetime
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))

DATA = Path(os.environ.get("DATA_DIR", "/data"))
ON_CLOUD = os.name != "nt" and DATA.is_dir()
if ON_CLOUD:
    os.environ.setdefault("SMARTSCHEDULER_VAULT", str(DATA / "vault"))

from config import VAULT_PATH  # noqa: E402

GOOGLE_DIR = DATA / "google" if ON_CLOUD else APP
GOOGLE_FILES = ("credentials.json", "token_personal.json", "token_school.json")
BUNDLE = (DATA if ON_CLOUD else Path.home()) / "smartscheduler-move.tgz"
MARKER = DATA / "moved.txt"  # cloud only: real tasks live here now


def server_is_running() -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", 8000)) == 0


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def describe(names) -> str:
    vault = [n for n in names if n.startswith("vault/")]
    tasks = [n for n in vault if n.startswith("vault/tasks/") and n.endswith(".md")]
    google = [n for n in names if n.startswith("google/")]
    return f"{len(vault)} vault files ({len(tasks)} open tasks), {len(google)} Google files"


def pack() -> None:
    if not ON_CLOUD and server_is_running():
        sys.exit("The server is still running. Stop python server.py, then try again.")
    if not (VAULT_PATH / "tasks").is_dir():
        sys.exit(f"No tasks folder in {VAULT_PATH}")
    for name in GOOGLE_FILES[:2]:
        if not (GOOGLE_DIR / name).is_file():
            sys.exit(f"Missing {name} in {GOOGLE_DIR}")

    files = {
        "vault/" + p.relative_to(VAULT_PATH).as_posix(): p
        for p in sorted(VAULT_PATH.rglob("*")) if p.is_file()
    }
    files.update({
        "google/" + n: GOOGLE_DIR / n
        for n in GOOGLE_FILES if (GOOGLE_DIR / n).is_file()
    })

    def add(tar, name, data):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        info.mode = 0o600
        tar.addfile(info, io.BytesIO(data))

    sums = {}
    with tarfile.open(BUNDLE, "w:gz") as tar:
        for name, path in files.items():
            data = path.read_bytes()
            sums[name] = digest(data)
            add(tar, name, data)
        add(tar, "manifest.json", json.dumps(sums).encode())
    print(f"Packed {describe(sums)}")
    print(f"File: {BUNDLE}")


def unpack(replace: bool) -> None:
    if not BUNDLE.is_file():
        sys.exit(f"No bundle at {BUNDLE}")
    if ON_CLOUD and MARKER.exists() and not replace:
        sys.exit(
            f"Real tasks were already moved here ({MARKER.read_text().strip()}). "
            "Nothing changed. Add --replace to swap them anyway."
        )
    if ON_CLOUD and (DATA / "obsidian" / "on").exists():
        sys.exit(
            "Obsidian sync is on, and swapping the vault under it could delete "
            "notes. Run cloud/obsidian.py off and restart the machine first."
        )
    if not ON_CLOUD and server_is_running():
        sys.exit("The server is still running. Stop python server.py, then try again.")

    stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    incoming = VAULT_PATH.with_name(f"{VAULT_PATH.name}-incoming-{stamp}")
    google = {}
    with tarfile.open(BUNDLE, "r:gz") as tar:
        sums = json.load(tar.extractfile("manifest.json"))
        seen = set()
        for member in tar:
            if member.name == "manifest.json":
                continue
            data = tar.extractfile(member).read()
            if ".." in member.name.split("/") or sums.get(member.name) != digest(data):
                sys.exit(f"Bad file in the bundle: {member.name}. Nothing changed.")
            seen.add(member.name)
            kind, _, rest = member.name.partition("/")
            if kind == "google":
                google[rest] = data
            else:
                target = incoming / rest
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
    if seen != set(sums):
        sys.exit(f"{len(set(sums) - seen)} files are missing. Nothing changed.")
    for folder in ("tasks", "inbox", "done", "checkins", "habits", "system"):
        (incoming / folder).mkdir(exist_ok=True)

    # Everything arrived and matches. Only now touch what is in use.
    if VAULT_PATH.exists():
        kept = VAULT_PATH.with_name(f"{VAULT_PATH.name}-before-{stamp}")
        VAULT_PATH.rename(kept)
        print(f"Kept the old vault as {kept}")
    incoming.rename(VAULT_PATH)
    GOOGLE_DIR.mkdir(exist_ok=True)
    for name, data in google.items():
        path = GOOGLE_DIR / name
        path.touch(mode=0o600)
        path.write_bytes(data)
    if ON_CLOUD:
        MARKER.write_text(stamp)
    BUNDLE.unlink()
    print(f"Unpacked {describe(sums)}, all checked")


if __name__ == "__main__":
    if sys.argv[1:] == ["pack"]:
        pack()
    elif sys.argv[1:2] == ["unpack"] and set(sys.argv[2:]) <= {"--replace"}:
        unpack("--replace" in sys.argv)
    else:
        sys.exit(__doc__)
