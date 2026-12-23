"""
Nightly backup of the vault to a private GitHub repo.

  python cloud/backup.py setup   connect it (once)
  python cloud/backup.py now     back up right now

start.py runs it every night at 3:30 Eastern. Each night is a commit, so older
versions of any note can be found again. Google sign-ins are never included.

It uses a key that is made on the server, never leaves it, and can only open
that one repo.
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DATA = Path(os.environ.get("DATA_DIR", "/data"))
VAULT = Path(os.environ.get("SMARTSCHEDULER_VAULT", str(DATA / "vault")))
HOME = DATA / "backup"
KEY = HOME / "key"
SETTINGS = HOME / "settings.json"  # which repo
STATUS = HOME / "status.json"  # last try, last success
GIT_DIR = HOME / "vault.git"  # kept outside the vault, so Obsidian never sees it
WARN_AFTER = timedelta(days=3)

# Published by GitHub. Pinned, so the vault can't be sent to an impostor.
GITHUB_HOST = (
    "github.com ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


def eastern_now() -> datetime:
    # Looked up only when used: Windows may lack time zone data, and the
    # desktop imports this file too (server.py)
    return datetime.now(ZoneInfo("America/New_York"))


def read(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def due() -> bool:
    """True once a day after 3:30am, and hourly after a failure."""
    if not SETTINGS.exists():
        return False
    now = eastern_now()
    status = read(STATUS)
    good = status.get("success")
    tried = status.get("tried")
    if good and datetime.fromisoformat(good) >= last_330(now):
        return False
    return not tried or now - datetime.fromisoformat(tried) >= timedelta(hours=1)


def last_330(now: datetime) -> datetime:
    today = now.replace(hour=3, minute=30, second=0, microsecond=0)
    return today if now >= today else today - timedelta(days=1)


def warning() -> str:
    """A plain message if backups have quietly stopped working, else ''."""
    if not SETTINGS.exists():
        return ""
    good = read(STATUS).get("success")
    if not good:
        return ""
    last = datetime.fromisoformat(good)
    if eastern_now() - last < WARN_AFTER:
        return ""
    return f"The nightly backup hasn't worked since {last:%B} {last.day}."


def refuse_if_public(repo: str) -> None:
    """Anyone can open a public repo's page; a private one answers 404."""
    request = urllib.request.Request(
        f"https://github.com/{repo}", method="HEAD", headers={"User-Agent": "smartscheduler"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20):
            raise RuntimeError(f"{repo} is PUBLIC. Not sending your notes there.")
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise RuntimeError(f"Could not check that {repo} is private (GitHub said {err.code})")


def git(*args) -> str:
    hosts = HOME / "known_hosts"
    hosts.write_text(GITHUB_HOST + "\n")
    env = {
        **os.environ,
        "GIT_DIR": str(GIT_DIR),
        "GIT_WORK_TREE": str(VAULT),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": (
            f"ssh -i {KEY} -o IdentitiesOnly=yes -o BatchMode=yes "
            f"-o StrictHostKeyChecking=yes -o UserKnownHostsFile={hosts} -o ConnectTimeout=20"
        ),
    }
    result = subprocess.run(
        ["git", *args], env=env, capture_output=True, text=True, timeout=600
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {result.stderr.strip()[-300:]}")
    return result.stdout


def backup() -> None:
    repo = read(SETTINGS)["repo"]
    now = eastern_now()
    write(STATUS, {**read(STATUS), "tried": now.isoformat()})
    if not (VAULT / "tasks").is_dir():
        raise RuntimeError(f"No tasks folder in {VAULT}")
    refuse_if_public(repo)
    if not GIT_DIR.exists():
        git("init", "-q", "-b", "main")
        git("config", "core.autocrlf", "false")
        git("config", "user.name", "SmartScheduler backup")
        git("config", "user.email", "backup@localhost")
        (GIT_DIR / "info").mkdir(exist_ok=True)
        (GIT_DIR / "info" / "exclude").write_text(
            ".trash/\ntoken_*\ncredentials.json*\n"
        )
    git("add", "-A")
    if git("status", "--porcelain"):
        git("commit", "-q", "-m", f"Backup {now:%Y-%m-%d %H:%M}")
    # Pushed even with nothing new: that proves the backup still works
    remote = os.environ.get("BACKUP_REMOTE", f"git@github.com:{repo}.git")
    git("push", "-q", remote, "main:main")
    write(STATUS, {**read(STATUS), "success": now.isoformat()})
    count = len(git("ls-files", "-z").split("\0")) - 1
    print(f"Backup done: {count} files to {repo}")


def setup() -> None:
    if not (DATA / "moved.txt").exists():
        sys.exit("The real vault isn't on this server, so there is nothing to back up.")
    HOME.mkdir(mode=0o700, exist_ok=True)
    repo = input("Private repo, as owner/name: ").strip().removesuffix(".git")
    repo = repo.removeprefix("https://github.com/").strip("/")
    if repo.count("/") != 1:
        sys.exit("That should look like BoazAlkalay/smartscheduler-vault-backup")
    try:
        refuse_if_public(repo)
    except RuntimeError as err:
        sys.exit(str(err))
    if not KEY.exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "smartscheduler-backup", "-f", str(KEY)],
            check=True,
        )
    print(f"\nAdd this key at https://github.com/{repo}/settings/keys")
    print("Tick 'Allow write access'. It is a public key, so it's safe to copy:\n")
    print(KEY.with_suffix(".pub").read_text())
    input("Press Enter when it's added: ")
    write(SETTINGS, {"repo": repo})
    try:
        backup()
    except Exception as err:
        SETTINGS.unlink()
        sys.exit(f"\nThe first backup did not work, so it is still off.\n{err}")
    print("Nightly backup is on.")


if __name__ == "__main__":
    if sys.argv[1:] == ["setup"]:
        setup()
    elif sys.argv[1:] == ["now"]:
        try:
            backup()
        except Exception as err:
            sys.exit(f"Backup failed: {err}")
    else:
        sys.exit(__doc__)
