"""
Done and Undo by ID, for the iPhone widget.

Unlike complete_task(), nothing here guesses: an ID that doesn't exist is an
error. Everything a Done changes is written down first, so undo() can put it
back. Only the last action can be undone, for an hour. No LLM calls.
undo() also reverses Start, Break, Stop and More time (quick_start.py).
"""

import copy
import hashlib
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import frontmatter

from config import INBOX, TASKS, VAULT_PATH
from reschedule import (
    TaskNotFound,
    finish_lock,
    finish_task_file,
    remove_log_entry,
)

RECORD = VAULT_PATH / "system" / "last_done.json"
UNDO_FOR = timedelta(hours=1)


class CannotUndo(Exception):
    """Too late, or something newer has been done since."""


def _live_tasks(task_id: str) -> list:
    """Open task files with this ID. A file that can't be read is skipped."""
    found = []
    for path in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
        try:
            if frontmatter.load(path).metadata.get("id") == task_id:
                found.append(path)
        except Exception as e:
            print(f"Skipped unreadable task file {path.name}: {e}")
    return found


def _read_record() -> dict:
    try:
        return json.loads(RECORD.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_record(record: dict) -> None:
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    tmp = RECORD.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2), encoding="utf-8")
    tmp.replace(RECORD)


def _new_record(kind: str, title: str) -> dict:
    now = datetime.now()
    return {
        "undo_id": uuid.uuid4().hex,
        "kind": kind,
        "title": title,
        "until": (now + UNDO_FOR).isoformat(timespec="seconds"),
        "undone": False,
    }


def _answer(status: str, message: str, record: dict = None) -> dict:
    can_undo = bool(record) and not record["undone"]
    return {
        "status": status,
        "message": message,
        "undo_id": record["undo_id"] if can_undo else None,
        "undo_until": record["until"] if can_undo else None,
    }


def _fingerprint(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# --- Calendar ---


def _get_event(event_id: str):
    """The event, or None if it is gone. Raises if Google can't be reached."""
    from calendar_writer import get_personal_service
    from googleapiclient.errors import HttpError

    try:
        event = (
            get_personal_service()
            .events()
            .get(calendarId="primary", eventId=event_id)
            .execute()
        )
    except HttpError as e:
        if e.resp.status in (404, 410):
            return None
        raise
    return None if event.get("status") == "cancelled" else event


def _restore_event(before: dict) -> str:
    """Put an event back as it was. Returns its ID (new if it was deleted)."""
    from calendar_writer import get_personal_service

    events = get_personal_service().events()
    current = _get_event(before["id"])
    if current is None:
        keep = ("summary", "description", "location", "colorId", "start", "end", "reminders")
        body = {k: before[k] for k in keep if k in before}
        return events.insert(calendarId="primary", body=body).execute()["id"]
    # Done only ever changes the end. If the start is different, the event has
    # been moved by hand since, so leave it alone.
    if current.get("start") == before.get("start") and current.get("end") != before.get("end"):
        events.patch(
            calendarId="primary", eventId=before["id"], body={"end": before["end"]}
        ).execute()
    return before["id"]


# --- Done ---


def finish_task(task_id: str) -> dict:
    """Finish the task with exactly this ID. A second tap is harmless."""
    with finish_lock:
        found = _live_tasks(task_id)
        if not found:
            return _already_done(task_id)
        if len(found) > 1:
            names = ", ".join(p.name for p in found)
            raise ValueError(f"Two tasks share the ID {task_id}: {names}. Nothing was changed.")

        path = found[0]
        original = path.read_bytes().decode("utf-8")
        meta = copy.deepcopy(frontmatter.load(path).metadata)
        title = str(meta.get("title") or path.stem)

        # Without a copy of the event it couldn't be put back, so if Google
        # can't be reached the calendar is left as it is.
        event, calendar_ok = None, True
        if meta.get("calendar_event_id"):
            try:
                event = _get_event(meta["calendar_event_id"])
            except Exception as e:
                calendar_ok = False
                print(f"Calendar not reachable, leaving the event alone: {e}")

        record = _new_record("task", title)
        record.update(
            task_id=task_id,
            path=path.relative_to(VAULT_PATH).as_posix(),
            original=original,
            event=event,
        )
        touched = {}
        try:
            finish_task_file(
                path,
                task_title=title,
                keep_done_copy=True,
                adjust_calendar=calendar_ok and event is not None,
                touched=touched,
            )
        except Exception:
            # Halfway is the worst place to stop: put it all back, then say so
            _put_back(record, _describe(touched))
            raise
        record.update(_describe(touched))
        _write_record(record)

        message = f"Done: {title}"
        if not calendar_ok:
            message += ". The calendar couldn't be reached, so its event is unchanged."
        return _answer("done", message, record)


def _describe(touched: dict) -> dict:
    """What finish_task_file() made, in a form that can be saved as JSON."""
    made = {}
    for name in ("done_copy", "next_repeat", "checkin"):
        path = touched.get(name)
        if path and Path(path).exists():
            made[name] = {
                "path": Path(path).relative_to(VAULT_PATH).as_posix(),
                "sha256": _fingerprint(path),
            }
    if touched.get("log_entry"):
        made["log_entry"] = json.loads(json.dumps(touched["log_entry"], default=str))
    return made


def _already_done(task_id: str) -> dict:
    record = _read_record()
    if record.get("task_id") == task_id and not record["undone"]:
        return _answer("already_done", f"Already done: {record['title']}", record)
    try:
        log = json.loads((VAULT_PATH / "system" / "completed_log.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log = []
    for entry in reversed(log):
        if entry.get("id") == task_id:
            return _answer("already_done", f"Already done: {entry.get('title', '')}")
    raise TaskNotFound(f"No task has the ID {task_id}. Nothing was changed.")


def finish_habit(habit_id: str, date_str: str = None) -> dict:
    """Set a habit to done. Unlike the toggle, a second tap changes nothing."""
    from habit_manager import get_habits, set_habit

    if date_str:
        datetime.strptime(date_str, "%Y-%m-%d")
    date_str = date_str or datetime.now().strftime("%Y-%m-%d")
    with finish_lock:
        habit = next((h for h in get_habits() if h.get("id") == habit_id), None)
        if habit is None:
            raise TaskNotFound(f"No habit has the ID {habit_id}. Nothing was changed.")
        title = str(habit.get("title") or habit_id)
        if set_habit(habit_id, True, date_str):  # it was done already
            last = _read_record()
            same = last.get("habit_id") == habit_id and last.get("date") == date_str
            return _answer("already_done", f"Already done: {title}", last if same else None)
        record = _new_record("habit", title)
        record.update(habit_id=habit_id, date=date_str)
        _write_record(record)
        return _answer("done", f"Done: {title}", record)


# --- Undo ---


def undo(undo_id: str) -> dict:
    """Reverse the last action. undo_id must be the one that it returned."""
    with finish_lock:
        record = _read_record()
        if not record or record["undo_id"] != undo_id:
            raise CannotUndo("Only the last thing you did can be undone.")
        if record["undone"]:
            return _answer("undone", f"Already undone: {record['title']}")
        if datetime.now() > datetime.fromisoformat(record["until"]):
            raise CannotUndo("That was more than an hour ago, so it can't be undone here.")

        notes = []
        if record["kind"] == "habit":
            from habit_manager import set_habit

            set_habit(record["habit_id"], False, record["date"])
        elif record["kind"] == "timer":
            from quick_start import put_back

            notes = put_back(record)
        else:
            try:
                notes = _put_back(record, record)
            except Exception:
                _write_record(record)  # so a second try picks up from here
                raise
        record["undone"] = True
        _write_record(record)
        return _answer("undone", " ".join([f"Undone: {record['title']}."] + notes))


def _put_back(record: dict, made: dict) -> list:
    """Restore a finished task. Returns notes on anything left as it was."""
    notes = []
    original = record["original"]

    event = record.get("event")
    if event:
        try:
            event_id = _restore_event(event)
            if event_id != event["id"]:
                post = frontmatter.loads(original)
                post.metadata["calendar_event_id"] = event_id
                original = frontmatter.dumps(post)
                record["original"], event["id"] = original, event_id
        except Exception as e:
            print(f"Could not restore calendar event: {e}")
            notes.append("Its calendar event couldn't be restored, so check your calendar.")

    # The next repeat usually has the same file name, so clear it away first
    if "next_repeat" in made and not _remove_if_unchanged(made["next_repeat"]):
        notes.append("You had already changed the next repeat, so both are in your list.")

    if not _live_tasks(record["task_id"]):
        path = first = VAULT_PATH / record["path"]
        path.parent.mkdir(parents=True, exist_ok=True)
        counter = 2
        while path.exists():
            path = first.with_name(f"{first.stem}_{counter}.md")
            counter += 1
        path.write_bytes(original.encode("utf-8"))

    if "done_copy" in made and not _remove_if_unchanged(made["done_copy"]):
        notes.append("The finished copy had been edited, so it stays in done/.")
    if "checkin" in made:
        _remove_if_unchanged(made["checkin"])
    if "log_entry" in made:
        remove_log_entry(made["log_entry"])
    return notes


def _remove_if_unchanged(file: dict) -> bool:
    """Delete a file we made, unless it was edited. False if it was kept."""
    path = VAULT_PATH / file["path"]
    if not path.exists():
        return True
    if _fingerprint(path) != file["sha256"]:
        return False
    path.unlink()
    return True
