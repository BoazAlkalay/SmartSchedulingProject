"""
Tries Done and Undo on the running server with two made-up tasks and one
made-up calendar event, then removes them. Your own tasks aren't touched.

  python cloud/check_done.py
"""

import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
GOOGLE = Path(os.environ.get("DATA_DIR", "/data")) / "google"
if GOOGLE.is_dir():
    os.chdir(GOOGLE)  # calendar_auth.py looks for its files here

import frontmatter  # noqa: E402

from calendar_writer import create_calendar_event, delete_calendar_event  # noqa: E402
from config import DONE, INBOX, TASKS  # noqa: E402
from quick_done import _get_event, _live_tasks  # noqa: E402

API = os.environ.get("CHECK_API", "http://127.0.0.1:8000")
RUN = uuid.uuid4().hex[:6]
failed = 0


def post(path: str, body: dict = None):
    request = urllib.request.Request(
        API + path,
        data=json.dumps(body or {}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def check(what: str, ok: bool, detail="") -> None:
    global failed
    failed += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {what}" + ("" if ok else f"   {detail}"))


def make_task(name: str, **extra) -> tuple:
    task_id = f"check_{RUN}_{name}"
    title = f"Done check {RUN} {name}"
    path = TASKS / f"done_check_{RUN}_{name}.md"
    meta = {"id": task_id, "title": title, "status": "unscheduled", **extra}
    path.write_text(frontmatter.dumps(frontmatter.Post("Made by check_done.py", **meta)), encoding="utf-8")
    return task_id, title, path


def ours() -> list:
    """Every task file this run made, wherever it is now."""
    files = []
    for folder in (TASKS, INBOX, DONE):
        files += folder.rglob(f"done_check_{RUN}_*.md")
    return files


def main() -> None:
    events = set()
    try:
        status, _ = post(f"/tasks/check_{RUN}_missing/done")
        check("An ID that doesn't exist is refused", status == 404, status)
        status, _ = post("/complete-task", {"task_title": f"Done check {RUN} missing"})
        check("The app's own Done refuses a missing task too", status == 404, status)

        # A one-off task with a calendar event, two days from now at 3am
        start = (datetime.now() + timedelta(days=2)).replace(hour=3, minute=0, second=0, microsecond=0)
        end = start + timedelta(minutes=30)
        event_id = create_calendar_event(f"Done check {RUN}", start.isoformat(), end.isoformat())
        events.add(event_id)
        task_id, _, path = make_task(
            "one-off",
            status="scheduled",
            calendar_event_id=event_id,
            scheduled_date=start.strftime("%Y-%m-%d"),
            scheduled_time="03:00 AM",
        )
        status, answer = post(f"/tasks/{task_id}/done")
        check("Done finishes the task", status == 200 and not path.exists(), answer)
        check("Done clears its future calendar event", _get_event(event_id) is None)
        status, again = post(f"/tasks/{task_id}/done")
        check("A second tap changes nothing", again.get("status") == "already_done", again)
        status, undone = post(f"/undo-done/{answer.get('undo_id')}")
        back = _live_tasks(task_id)
        check("Undo brings the task back", status == 200 and len(back) == 1, undone)
        new_id = frontmatter.load(back[0]).metadata.get("calendar_event_id") if back else None
        events.add(new_id)
        event = _get_event(new_id) if new_id else None
        check(
            "Undo brings the calendar event back",
            bool(event) and event["start"]["dateTime"].startswith(start.isoformat()),
            undone,
        )

        # A daily task
        task_id, title, path = make_task("daily", recurrence="every day")
        before = path.read_bytes()
        status, answer = post(f"/tasks/{task_id}/done")
        repeats = [frontmatter.load(p).metadata for p in ours() if "daily" in p.name]
        check(
            "Done makes the next repeat",
            len(repeats) == 1 and repeats[0]["id"] != task_id,
            answer,
        )
        status, undone = post(f"/undo-done/{answer.get('undo_id')}")
        left = [p for p in ours() if "daily" in p.name]
        check(
            "Undo removes the repeat and restores the task exactly",
            status == 200 and left == [path] and path.read_bytes() == before,
            undone,
        )
    finally:
        for path in ours():
            path.unlink()
        for event_id in events - {None}:
            if _get_event(event_id):
                delete_calendar_event(event_id)

    print("\nAll good." if not failed else f"\n{failed} failed. Send Claude this output.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
