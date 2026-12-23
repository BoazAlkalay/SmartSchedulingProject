"""
Everything the iPhone widget shows, in one answer (GET /widget).

Only reads task files: no Google and no LLM, so it is quick. Nothing is called
overdue, on purpose: a task left from an earlier day is just "any time".
"""

from datetime import datetime

import frontmatter

from config import INBOX, TASKS
from reschedule import finish_lock, is_blocked, is_muted

MOST = 25  # of each list; the widget turns pages, but not forever
PRIORITY = {"high": 0, "medium": 1, "low": 2}


def _day(value) -> str:
    """'2026-12-23' from a date, a longer text, None or 'None'."""
    text = str(value or "")[:10]
    return text if text[:1].isdigit() else ""


def _text(value, most: int = 160) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= most else text[: most - 1] + "…"


def _open_tasks() -> list:
    tasks = []
    for path in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
        try:
            meta = frontmatter.load(path).metadata
        except Exception as e:
            print(f"Skipped unreadable task file {path.name}: {e}")
            continue
        # The same test as /tasks/current: folder notes have no status
        if meta.get("title") and meta.get("status") and meta["status"] != "done":
            tasks.append(meta)
    return tasks


def widget_data() -> dict:
    from split_task import parse_duration_to_minutes
    from task_entry import compute_scheduled_end, compute_scheduled_start

    now = datetime.now()
    today = now.strftime("%Y-%m-%d")

    with finish_lock:  # not while a task is halfway through being finished
        tasks = _open_tasks()
        if any(not t.get("id") for t in tasks):  # new note made in Obsidian
            from backfill_task_ids import backfill_task_ids

            backfill_task_ids()
            tasks = _open_tasks()

    running, timed, planned, anytime = [], [], [], []
    for meta in tasks:
        if not meta.get("id"):
            continue
        start = compute_scheduled_start(meta)
        end_text = compute_scheduled_end(meta)
        end = datetime.fromisoformat(end_text) if end_text else None
        try:
            minutes = parse_duration_to_minutes(str(meta.get("duration_estimated") or ""))
        except Exception:
            minutes = 0
        due = _day(meta.get("deadline"))
        item = {
            "id": str(meta["id"]),
            "title": _text(meta["title"]),
            "start": start.strftime("%Y-%m-%dT%H:%M") if start else None,
            "end": end_text,
            "minutes": minutes or None,
            "due": due if due >= today else None,
        }
        if start and end and start <= now < end:
            running.append({**item, "note": _text(meta.get("continuation_note"), 120) or None})
        elif start and start > now:
            if item["start"][:10] == today:
                timed.append(item)
        else:
            if is_muted(meta, now) or is_blocked(meta):
                continue
            item["start"] = item["end"] = None  # its time is over: any time now
            first = _day(meta.get("planned_date")) or _day(meta.get("planned_window_start"))
            if meta["status"] == "in-progress" or first == today or (start and start.strftime("%Y-%m-%d") == today):
                planned.append(item)
            elif first <= today:  # "" (no date) sorts before every date
                rank = PRIORITY.get(str(meta.get("priority") or "medium").lower(), 1)
                anytime.append((item["due"] or "9999", rank, item["title"].lower(), item))

    running.sort(key=lambda t: t["start"], reverse=True)  # the latest start wins
    timed.sort(key=lambda t: t["start"])
    planned.sort(key=lambda t: t["title"].lower())
    anytime.sort(key=lambda t: t[:3])

    return {
        "date": today,
        "now": running[0] if running else None,
        "next": timed[0] if timed else None,
        "today": (running + timed + planned)[:MOST],
        "anytime": [t[3] for t in anytime][:MOST],
        **_habits(today),
    }


def _habits(today: str) -> dict:
    from habit_manager import get_current_period, get_habits, get_today_status

    done = get_today_status(today)
    order = {"morning": 0, "afternoon": 1, "evening": 2}
    habits = [
        {
            "id": str(h["id"]),
            "title": _text(h.get("title")),
            "period": h.get("period"),
            "done": bool(done.get(h["id"], False)),
        }
        for h in get_habits()
        if h.get("id") and h.get("title")
    ]
    habits.sort(key=lambda h: (order.get(h["period"], 3), h["title"].lower()))
    return {"habits": habits[:MOST], "habit_period": get_current_period()}
