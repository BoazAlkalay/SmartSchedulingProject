"""
What runs on the cloud server. Fly starts this one script, and it starts:

  tailscaled   the private network connection
  port 8000    the API (server.py)
  port 5174    the finished web app (serve_web.py)
  Obsidian     keeps the vault in step with Obsidian Sync, once it has been
               set up with cloud/obsidian.py
  backup       every night at 3:30 Eastern, once set up with cloud/backup.py

Both ports listen on 127.0.0.1 only, so nothing outside this machine can reach
them directly. Tailscale runs in "userspace" mode: it accepts connections from
your own devices and passes them on to 127.0.0.1.

If one of the first three stops, this script stops too and Fly restarts the
machine. If only Obsidian stops, the app carries on and Obsidian is retried.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import backup
import obsidian

APP = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DATA_DIR", "/data"))
VAULT = Path(os.environ["SMARTSCHEDULER_VAULT"])
GOOGLE = DATA / "google"  # credentials.json and token_*.json
TAILSCALE = DATA / "tailscale"
SOCKET = "/tmp/tailscaled.sock"


def prepare_folders() -> None:
    if not DATA.is_dir():
        sys.exit(f"{DATA} is missing: the disk is not attached")
    GOOGLE.mkdir(mode=0o700, exist_ok=True)
    TAILSCALE.mkdir(mode=0o700, exist_ok=True)
    # First start only: made-up tasks. Never touches a vault that exists.
    if not VAULT.exists():
        # An empty or sample vault here could make Obsidian sync delete the
        # real notes everywhere, so never invent one after the move.
        if obsidian.MOVED.exists():
            sys.exit(f"The real vault should be in {VAULT} but is missing. Not starting.")
        print("No vault yet, starting with the sample one")
        shutil.copytree(APP / "cloud" / "sample-vault", VAULT)
        for name in ("tasks", "inbox", "done", "checkins", "habits", "system"):
            (VAULT / name).mkdir(exist_ok=True)


def tailscale_state() -> str:
    """Tailscale's own word for where it is, e.g. NeedsLogin or Running."""
    result = subprocess.run(
        ["tailscale", f"--socket={SOCKET}", "status", "--json"],
        capture_output=True, text=True,
    )
    try:
        return json.loads(result.stdout).get("BackendState", "")
    except json.JSONDecodeError:
        return ""


def connect_tailscale() -> None:
    """
    Join the tailnet. The key is only used when this machine isn't signed in
    yet: a one-off key can't be used twice, so sending it again on every
    restart could fail.
    """
    state = ""
    for _ in range(30):
        state = tailscale_state()
        if state not in ("", "NoState", "Starting"):
            break
        time.sleep(1)
    print(f"Tailscale state: {state or 'no answer'}")

    command = [
        "tailscale", f"--socket={SOCKET}", "up", "--timeout=60s",
        f"--hostname={os.environ.get('TAILSCALE_NAME', 'scheduler-cloud')}",
    ]
    key_file = Path("/tmp/tailscale-key")
    if state == "NeedsLogin":
        key = os.environ.get("TAILSCALE_AUTHKEY", "").strip()
        if not key:
            sys.exit("Tailscale needs a key. Set TAILSCALE_AUTHKEY.")
        # Passed through a file, so the key never shows in the process list
        key_file.touch(mode=0o600)
        key_file.write_text(key)
        command.append(f"--auth-key=file:{key_file}")
    try:
        if subprocess.run(command).returncode != 0:
            sys.exit("Tailscale could not connect. The key may be used or expired.")
    finally:
        key_file.unlink(missing_ok=True)
    print("Tailscale connected")


def main() -> None:
    prepare_folders()

    processes = {}
    processes_extra = []  # Obsidian, which may come and go
    # The apps have no use for the Tailscale key
    app_env = {k: v for k, v in os.environ.items() if k != "TAILSCALE_AUTHKEY"}

    def stop(*_):
        everything = [*processes.values(), *processes_extra]
        for p in everything:
            p.terminate()
        for p in everything:
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()

    def on_signal(*_):
        stop()
        sys.exit(0)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    try:
        processes["tailscaled"] = subprocess.Popen(
            [
                "tailscaled", "--tun=userspace-networking",
                f"--state={TAILSCALE / 'tailscaled.state'}",
                f"--statedir={TAILSCALE}", f"--socket={SOCKET}",
            ],
            env=app_env,
        )
        connect_tailscale()

        def serve(name: str, module: str, port: int) -> None:
            processes[name] = subprocess.Popen(
                [
                    sys.executable, "-m", "uvicorn", module,
                    f"--app-dir={APP}", "--host=127.0.0.1", f"--port={port}",
                ],
                cwd=GOOGLE,  # calendar_auth.py looks for its files here
                env=app_env,
            )

        serve("api", "server:app", 8000)
        serve("web", "serve_web:app", 5174)

        obsidian_process = None
        obsidian_retry_at = 0.0
        backup_process = None

        while True:
            # Not a reason to restart the app: just try again in a minute
            if obsidian_process and obsidian_process.poll() is not None:
                print(f"Obsidian sync stopped (code {obsidian_process.returncode}), retrying in 60s")
                processes_extra.clear()
                obsidian_process = None
                obsidian_retry_at = time.monotonic() + 60
            if (
                obsidian_process is None
                and obsidian.is_on()
                and time.monotonic() >= obsidian_retry_at
            ):
                obsidian_process = obsidian.start(app_env)
                processes_extra.append(obsidian_process)
                print("Obsidian sync started")

            if (backup_process is None or backup_process.poll() is not None) and backup.due():
                backup_process = subprocess.Popen(
                    [sys.executable, str(APP / "cloud" / "backup.py"), "now"], env=app_env
                )

            for name, p in processes.items():
                if p.poll() is not None:
                    print(f"{name} stopped (code {p.returncode}), restarting the machine")
                    stop()
                    sys.exit(1)
            time.sleep(2)
    except SystemExit:
        stop()
        raise


if __name__ == "__main__":
    main()
