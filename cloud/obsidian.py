"""
Keep the cloud vault in step with Obsidian Sync.

Run this once on the server, after the real vault has been moved there:

  python /app/cloud/obsidian.py         set it up
  python /app/cloud/obsidian.py off     turn it off again

Setup first only downloads, and checks that this changes nothing. Uploading is
switched on only after both sides are known to match.

Notes (.md) are synced. The app's .json files (brackets, logs) are not: only
the server writes those, so a copy elsewhere could only get in the way.
"""

import hashlib
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

DATA = Path(os.environ.get("DATA_DIR", "/data"))
VAULT = Path(os.environ.get("SMARTSCHEDULER_VAULT", str(DATA / "vault")))
HOME = DATA / "obsidian"  # the tool keeps its sign-in and settings here
SWITCH = HOME / "on"
MOVED = DATA / "moved.txt"  # written by move.py
OB = os.environ.get(
    "OB_COMMAND",
    "/usr/local/bin/node /opt/obsidian/node_modules/obsidian-headless/cli.js",
).split()


def environment(base=None) -> dict:
    return {**(base or os.environ), "XDG_CONFIG_HOME": str(HOME)}


def is_on() -> bool:
    return SWITCH.exists()


def start(env: dict) -> subprocess.Popen:
    return subprocess.Popen(
        [*OB, "sync", "--continuous", "--path", str(VAULT)], env=environment(env)
    )


def ob(*args) -> None:
    result = subprocess.run([*OB, *args], env=environment())
    if result.returncode != 0:
        sys.exit(f"Stopped: 'ob {args[0]}' did not work. Uploading is still off.")


def notes() -> dict:
    return {
        p.relative_to(VAULT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in VAULT.rglob("*.md")
        if ".obsidian" not in p.parts and ".trash" not in p.parts
    }


def setup() -> None:
    if not MOVED.exists():
        sys.exit("The real vault isn't here yet. Do the move first, or sample tasks would go into Obsidian.")
    if is_on():
        sys.exit("Obsidian sync is already on.")
    HOME.mkdir(mode=0o700, exist_ok=True)

    print("\n1. Sign in to Obsidian (your Obsidian account, not Google)\n")
    ob("login")
    print("\n2. Your synced vaults\n")
    ob("sync-list-remote")
    name = input("\nType the name of the SmartScheduler vault exactly as shown: ").strip()
    if not name:
        sys.exit("No name given. Nothing changed.")

    backup = DATA / f"vault-before-obsidian-{datetime.now():%Y-%m-%d-%H%M%S}"
    shutil.copytree(VAULT, backup)
    before = notes()

    print("\n3. Connecting (it may ask for your vault's encryption password)\n")
    ob("sync-setup", "--vault", name, "--path", str(VAULT), "--device-name", "scheduler-cloud")
    ob("sync-config", "--path", str(VAULT), "--mode", "pull-only")
    ob("sync", "--path", str(VAULT))

    after = notes()
    changed = sorted(
        [f"added    {n}" for n in after.keys() - before.keys()]
        + [f"removed  {n}" for n in before.keys() - after.keys()]
        + [f"changed  {n}" for n in after.keys() & before.keys() if after[n] != before[n]]
    )
    if changed:
        # Put everything back and leave uploading off
        broken = VAULT.with_name(f"{VAULT.name}-obsidian-differs-{datetime.now():%H%M%S}")
        VAULT.rename(broken)
        backup.rename(VAULT)
        subprocess.run([*OB, "sync-unlink", "--path", str(VAULT)], env=environment())
        print(f"\nObsidian's copy differs in {len(changed)} notes:")
        print("\n".join(changed[:30]))
        sys.exit("\nYour vault was put back as it was, and nothing was uploaded.")

    ob("sync-config", "--path", str(VAULT), "--mode", "bidirectional")
    SWITCH.touch()
    print(f"\nAll {len(after)} notes match. Obsidian sync is on and starts within a few seconds.")


if __name__ == "__main__":
    if sys.argv[1:] == ["off"]:
        SWITCH.unlink(missing_ok=True)
        print("Off. Restart the machine to stop it now.")
    elif not sys.argv[1:]:
        setup()
    else:
        sys.exit(__doc__)
