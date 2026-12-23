"""
Tries Start, Break, More time, Stop and Undo on the running server with
made-up tasks and calendar events, then removes them. Your own tasks aren't
touched: if one is running or on a break, this stops before doing anything.

  python cloud/check_timer.py

It replaces the widget's last Undo.
"""

import json
import sys
import urllib.request
from datetime import datetime, timedelta

from check_done import API, RUN, check, make_task, ours, post
import check_done

import frontmatter

from calendar_writer import create_calendar_event, delete_calendar_event
from quick_done import _get_event, _live_tasks


def widget() -> dict:
    with urllib.request.urlopen(API + "/widget", timeout=60) as response:
        return json.load(response)


def meta(task_id: str) -> dict:
    found = _live_tasks(task_id)
    return frontmatter.load(found[0]).metadata if len(found) == 1 else {}


def main() -> None:
    before = widget()
    if (before["now"] or {}).get("started") or before["break"]:
        print("You have a task running or on a break. Finish or stop it first, then run this again.")
        sys.exit(1)

    events = set()
    try:
        status, _ = post(f"/tasks/check_{RUN}_missing/start")
        check("An ID that doesn't exist is refused", status == 404, status)

        # A is booked for tomorrow at 3am, B is not booked
        later = (datetime.now() + timedelta(days=1)).replace(hour=3, minute=0, second=0, microsecond=0)
        booked = create_calendar_event(
            f"Done check {RUN} A", later.isoformat(), (later + timedelta(minutes=45)).isoformat()
        )
        events.add(booked)
        a, _, path_a = make_task(
            "A",
            status="scheduled",
            calendar_event_id=booked,
            scheduled_date=later.strftime("%Y-%m-%d"),
            scheduled_time="03:00 AM",
            scheduled_duration="45min",
            duration_estimated="45min",
        )
        b, _, path_b = make_task("B", duration_estimated="20min")
        original_b = path_b.read_bytes()

        status, answer = post(f"/tasks/{a}/start")
        now = widget()["now"] or {}
        check("Start puts the task on Now", status == 200 and now.get("id") == a and now.get("started"), answer)
        event = _get_event(booked)
        check(
            "Its booked event moved to now",
            bool(event) and event["start"]["dateTime"][:10] == datetime.now().strftime("%Y-%m-%d")
            and meta(a).get("calendar_event_id") == booked,
            answer,
        )
        status, again = post(f"/tasks/{a}/start")
        check("A second tap changes nothing", again.get("status") == "already_started", again)

        status, answer = post(f"/tasks/{a}/more?minutes=15")
        check("15 more adds 15 minutes", meta(a).get("scheduled_duration") == "60min", answer)
        check("The estimate is unchanged", meta(a).get("duration_estimated") == "45min", meta(a))

        running_a = path_a.read_bytes()
        status, switched = post(f"/tasks/{b}/start")
        events.add(meta(b).get("calendar_event_id"))
        check(
            "Starting another task pauses the first",
            meta(a).get("status") == "in-progress" and (widget()["now"] or {}).get("id") == b,
            switched,
        )
        status, undone = post(f"/undo-done/{switched.get('undo_id')}")
        events.add(meta(a).get("calendar_event_id"))
        same_but_event = frontmatter.loads(running_a.decode()).metadata
        same_but_event["calendar_event_id"] = meta(a).get("calendar_event_id")
        check(
            "Undo brings both tasks back",
            status == 200 and path_b.read_bytes() == original_b and meta(a) == same_but_event,
            undone,
        )
        check("Undo brings the first event back", bool(_get_event(meta(a).get("calendar_event_id") or "none")), undone)

        status, answer = post(f"/tasks/{a}/break?left=10")
        pause = widget()["break"] or {}
        check("Break is shown, with the time left", pause.get("task_id") == a and pause.get("minutes_left") == 10, pause)
        status, answer = post(f"/tasks/{a}/stop")
        stopped = [t for t in widget()["anytime"] if t["id"] == a]
        listed = len(widget()["anytime"]) >= 25  # a full list can leave it out
        check(
            "Stop for today ends the break and sets the task aside",
            widget()["break"] is None and (listed or bool(stopped and stopped[0].get("stopped"))),
            answer,
        )
        check("The estimate is still unchanged", meta(a).get("duration_estimated") == "45min", meta(a))
    finally:
        for path in ours():
            events.add(frontmatter.load(path).metadata.get("calendar_event_id"))
            path.unlink()
        for event_id in events - {None}:
            if _get_event(event_id):
                delete_calendar_event(event_id)

    failed = check_done.failed
    print("\nAll good." if not failed else f"\n{failed} failed. Send Claude this output.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
