"""
What runs on the cloud server. Fly starts this one script, and it starts:

  tailscaled   the private network connection
  port 8000    the API (server.py)
  port 5174    the finished web app (serve_web.py)
  Obsidian     keeps the vault in step with Obsidian Sync, once it has been
               set up with cloud/obsidian.py
  backup       every night at 3:30 Eastern, once set up with cloud/backup.py
  port 9000    the widget's connector (connector.py), once its three
               CONNECTOR_ secrets are set. The only public part.

Ports 8000 and 5174 listen on 127.0.0.1 only, so nothing outside this machine can reach
them directly. Tailscale runs in "userspace" mode: it accepts connections from
your own devices and passes them on to 127.0.0.1.

If one of the first three stops, this script stops too and Fly restarts the
machine. If only Obsidian or the connector stops, the app carries on and that
part is retried.
"""

import json
import os
import pwd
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
CONNECTOR = DATA / "connector"  # who has signed in, encrypted
CONNECTOR_SECRETS = ("CONNECTOR_EMAIL", "CONNECTOR_GOOGLE_ID", "CONNECTOR_GOOGLE_SECRET")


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


def start_connector() -> subprocess.Popen:
    """
    The connector faces the internet, so it gets as little as possible: its
    own user, no keys but its own, and no way into the other folders.
    """
    user = pwd.getpwnam("connector")
    for folder in DATA.iterdir():
        if folder.is_dir() and not folder.is_symlink() and folder != CONNECTOR:
            folder.chmod(0o700)
    CONNECTOR.mkdir(mode=0o700, exist_ok=True)
    os.chown(CONNECTOR, user.pw_uid, user.pw_gid)
    env = {k: os.environ[k] for k in (*CONNECTOR_SECRETS, "FLY_APP_NAME")}
    env.update(
        PATH="/usr/bin:/bin",
        HOME=str(CONNECTOR),
        FASTMCP_HOME=str(CONNECTOR),
        PYTHONUNBUFFERED="1",
    )
    process = subprocess.Popen(
        [
            "/opt/connector/bin/python", "-m", "uvicorn", "connector:app",
            f"--app-dir={APP / 'cloud'}", "--host=0.0.0.0", "--port=9000",
            "--no-access-log", "--no-server-header", "--limit-concurrency=40",
        ],
        cwd=CONNECTOR, env=env,
        user=user.pw_uid, group=user.pw_gid, extra_groups=[], umask=0o077,
    )
    # If memory ever runs out, Linux should stop this and not the app
    try:
        Path(f"/proc/{process.pid}/oom_score_adj").write_text("800")
    except OSError:
        pass
    return process


def main() -> None:
    prepare_folders()

    processes = {}
    extras = {}  # Obsidian and the connector, which may come and go
    # The apps have no use for these keys
    hidden = {"TAILSCALE_AUTHKEY", *CONNECTOR_SECRETS}
    app_env = {k: v for k, v in os.environ.items() if k not in hidden}

    def stop(*_):
        everything = [*processes.values(), *extras.values()]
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
        connector_wanted = all(os.environ.get(k, "").strip() for k in CONNECTOR_SECRETS)
        connector_retry_at = 0.0
        if not connector_wanted:
            print("Connector is off (its three CONNECTOR_ secrets aren't all set)")

        while True:
            connector = extras.get("connector")
            if connector and connector.poll() is not None:
                print(f"Connector stopped (code {connector.returncode}), retrying in 60s")
                extras.pop("connector")
                connector_retry_at = time.monotonic() + 60
            if (
                connector_wanted
                and "connector" not in extras
                and time.monotonic() >= connector_retry_at
            ):
                try:
                    extras["connector"] = start_connector()
                    print("Connector started")
                except Exception as e:  # never a reason to stop the app
                    print(f"Connector could not start, retrying in 60s: {e}")
                    connector_retry_at = time.monotonic() + 60

            # Not a reason to restart the app: just try again in a minute
            if obsidian_process and obsidian_process.poll() is not None:
                print(f"Obsidian sync stopped (code {obsidian_process.returncode}), retrying in 60s")
                extras.pop("obsidian")
                obsidian_process = None
                obsidian_retry_at = time.monotonic() + 60
            if (
                obsidian_process is None
                and obsidian.is_on()
                and time.monotonic() >= obsidian_retry_at
            ):
                obsidian_process = obsidian.start(app_env)
                extras["obsidian"] = obsidian_process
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
