"""
Start, Break, Stop for today and More time by task ID, for the iPhone widget.

Built like quick_done.py: an ID that doesn't exist is an error, everything is
written down before it changes so Undo can put it back, and there are no LLM
calls. Undo itself is in quick_done.py.

A task is running when it has a started_at that matches its scheduled time. It
then stays on Now until Done, Break or Stop, or until the day ends. If the app
reschedules it, the two no longer match, so the timer simply ends.
"""

import json
from datetime import datetime, timedelta

import frontmatter

from config import INBOX, TASKS, VAULT_PATH
from quick_done import (
    _answer,
    _fingerprint,
    _get_event,
    _live_tasks,
    _new_record,
    _read_record,
    _write_record,
)
from reschedule import TaskNotFound, finish_lock
from split_task import minutes_to_duration_str, parse_duration_to_minutes
from task_entry import compute_scheduled_end, compute_scheduled_start

TIMER = VAULT_PATH / "system" / "timer.json"  # the break, and the last "more time"
DEFAULT_MINUTES = 30  # for a task with no estimate
BREAK_MINUTES = 15
LEAST_LEFT = 5
GRACE = timedelta(minutes=30)  # as truncate_calendar_event(): later than this, "now" says nothing
REPEAT = timedelta(seconds=3)  # a double tap on "more time"
NO_CALENDAR = "The calendar couldn't be reached, so it wasn't updated."


# --- Reading ---


def started_at(meta: dict, now: datetime = None):
    """When this running task was started, or None if it isn't running."""
    now = now or datetime.now()
    start = compute_scheduled_start(meta)
    if start is None or str(meta.get("started_at") or "")[:16] != start.strftime("%Y-%m-%dT%H:%M"):
        return None
    # Until the day ends, or until its time is up if it runs past midnight
    if start.date() == now.date() or now < datetime.fromisoformat(compute_scheduled_end(meta)):
        return start
    return None


def in_its_slot(meta: dict, now: datetime = None) -> bool:
    """Booked for right now, though nobody pressed Start."""
    now = now or datetime.now()
    start = compute_scheduled_start(meta)
    return bool(start) and start <= now < datetime.fromisoformat(compute_scheduled_end(meta))


def minutes_left(meta: dict) -> int:
    """Time left on a paused task, else its estimate. 0 if neither is known."""
    left = 0
    if meta.get("status") == "in-progress" or meta.get("minutes_worked"):
        left = parse_duration_to_minutes(str(meta.get("remaining") or ""))
    return left or parse_duration_to_minutes(str(meta.get("duration_estimated") or ""))


def _stopped_at(meta: dict, now: datetime) -> datetime:
    """When work stopped: now, unless the time was up long ago."""
    end = datetime.fromisoformat(compute_scheduled_end(meta))
    return now.replace(second=0, microsecond=0) if now <= end + GRACE else end


def _session(meta: dict, now: datetime) -> int:
    start = compute_scheduled_start(meta)
    return max(0, int((_stopped_at(meta, now) - start).total_seconds() // 60))


def time_worked(meta: dict) -> int:
    """Minutes over every session, the running one included. 0 if never started."""
    now = datetime.now()
    before = int(meta.get("minutes_worked") or 0)
    return before + (_session(meta, now) if started_at(meta, now) else 0)


def _read_timer() -> dict:
    try:
        timer = json.loads(TIMER.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return timer if isinstance(timer, dict) else {}


def _write_timer(timer: dict) -> None:
    TIMER.parent.mkdir(parents=True, exist_ok=True)
    tmp = TIMER.with_suffix(".tmp")
    tmp.write_text(json.dumps(timer, indent=2), encoding="utf-8")
    tmp.replace(TIMER)


def current_break(tasks: list, now: datetime = None):
    """Today's break, if its task is still open and paused. Else None."""
    now = now or datetime.now()
    found = _read_timer().get("break")
    if not found:
        return None
    until = datetime.fromisoformat(found["until"])
    if now >= until and until.date() != now.date():
        return None
    for meta in tasks:
        if meta.get("id") == found["task_id"] and meta.get("status") == "in-progress":
            return {
                "task_id": found["task_id"],
                "title": str(meta.get("title") or ""),
                "until": until.strftime("%Y-%m-%dT%H:%M"),
                "minutes_left": minutes_left(meta) or None,
            }
    return None


# --- Changing, so that it can be put back ---


def _one(task_id: str):
    found = _live_tasks(task_id)
    if not found:
        raise TaskNotFound(f"No open task has the ID {task_id}. Nothing was changed.")
    if len(found) > 1:
        names = ", ".join(p.name for p in found)
        raise ValueError(f"Two tasks share the ID {task_id}: {names}. Nothing was changed.")
    return found[0]


def _title(meta: dict, path) -> str:
    return str(meta.get("title") or path.stem)


def _whole(value, least: int, most: int, what: str) -> int:
    if not least <= value <= most:
        raise ValueError(f"{what} must be {least} to {most} minutes. Nothing was changed.")
    return int(value)


def _clock(when: datetime) -> str:
    return when.strftime("%I:%M %p").lstrip("0")


class _Change:
    """One action. If it fails partway, everything goes back as it was."""

    def __init__(self, title: str):
        self.record = _new_record("timer", title)
        self.record.update(files=[], events=[], timer=_read_timer())
        self.notes = []
        self.calendar_ok = True

    def __enter__(self):
        return self

    def __exit__(self, kind, error, trace):
        if kind is None:
            _write_record(self.record)
        else:
            put_back(self.record)
        return False

    def save(self, path, updates: dict) -> None:
        entry = {
            "id": frontmatter.load(path).metadata.get("id"),
            "path": path.relative_to(VAULT_PATH).as_posix(),
            "original": path.read_bytes().decode("utf-8"),
        }
        self.record["files"].append(entry)
        post = frontmatter.load(path)
        post.metadata.update(updates)
        path.write_bytes(frontmatter.dumps(post).encode("utf-8"))
        entry["sha256"] = _fingerprint(path)

    def save_timer(self, **changes) -> None:
        _write_timer({**_read_timer(), **changes})

    def _calendar(self, work):
        """Run a calendar step. After one failure, leave the calendar alone."""
        if not self.calendar_ok:
            return None
        try:
            return work()
        except Exception as e:
            print(f"Calendar not reachable, leaving it alone: {e}")
            self.calendar_ok = False
            self.notes.append(NO_CALENDAR)
            return None

    def move_event(self, event_id, start: datetime, end: datetime) -> bool:
        """Give the task's own event these times. False if there is none to move."""

        def work():
            before = _get_event(event_id)
            if before is None:
                return False
            entry = {"before": before, "start": start.isoformat(), "end": end.isoformat()}
            self.record["events"].append(entry)
            _patch_times(event_id, _when(start), _when(end))
            return True

        return bool(event_id) and bool(self._calendar(work))

    def end_event(self, event_id, start: datetime, end: datetime) -> bool:
        """The event ends when the work did. One with no length is deleted."""
        from calendar_writer import get_personal_service

        def work():
            before = _get_event(event_id)
            if before is None:
                return True
            if end > start:
                entry = {"before": before, "start": None, "end": end.isoformat()}
                self.record["events"].append(entry)
                _patch_times(event_id, None, _when(end))
            else:
                self.record["events"].append({"before": before, "start": None, "end": None})
                get_personal_service().events().delete(
                    calendarId="primary", eventId=event_id
                ).execute()
            return True

        return not event_id or bool(self._calendar(work))

    def new_event(self, meta: dict, title: str, start: datetime, end: datetime):
        from calendar_writer import create_calendar_event

        def work():
            event_id = create_calendar_event(
                title=title,
                start_iso=start.isoformat(),
                end_iso=end.isoformat(),
                description="Started from SmartScheduler",
                energy=str(meta.get("energy_required") or ""),
            )
            self.record["events"].append({"made": event_id})
            return event_id

        return self._calendar(work)

    def note_overlap(self, start: datetime, end: datetime, ours: set) -> None:
        """Say what else is booked in this time. Nothing is moved."""
        from calendar_reader import get_todays_events, parse_event_time

        if not self.calendar_ok:
            return
        try:
            for event in get_todays_events():
                if event["all_day"] or event["title"] in ours:
                    continue
                other = parse_event_time(event["start"]).replace(tzinfo=None)
                other_end = parse_event_time(event["end"]).replace(tzinfo=None)
                if other < end and other_end > start:
                    self.notes.append(f"{event['title']} is booked at {_clock(other)}.")
                    return
        except Exception as e:  # only a courtesy, so never a reason to fail
            print(f"Could not check for overlaps: {e}")

    def answer(self, status: str, message: str) -> dict:
        return _answer(status, " ".join([message] + self.notes), self.record)


def _when(moment: datetime) -> dict:
    # date: None, in case the event was made all-day by hand
    return {"dateTime": moment.isoformat(), "timeZone": "America/New_York", "date": None}


def _patch_times(event_id: str, start, end) -> None:
    from calendar_writer import get_personal_service

    body = {"end": end} if start is None else {"start": start, "end": end}
    get_personal_service().events().patch(
        calendarId="primary", eventId=event_id, body=body
    ).execute()


def _pause(change: _Change, path, meta: dict, now: datetime, left: int = None) -> int:
    """Save the place on a running task. Returns the minutes left."""
    start = compute_scheduled_start(meta)
    stopped = _stopped_at(meta, now)
    worked = _session(meta, now)
    if left is None:
        booked = parse_duration_to_minutes(str(meta.get("scheduled_duration") or "")) or 60
        left = max(LEAST_LEFT, max(booked, minutes_left(meta)) - worked)
    ended = change.end_event(meta.get("calendar_event_id"), start, stopped)
    change.save(
        path,
        {
            "status": "in-progress",
            "remaining": minutes_to_duration_str(left),
            "scheduled_duration": f"{max(1, worked)}min",
            "minutes_worked": int(meta.get("minutes_worked") or 0) + worked,
            "started_at": None,
            # Kept if it couldn't be changed, so the event isn't orphaned
            "calendar_event_id": None if ended else meta.get("calendar_event_id"),
        },
    )
    return left


# --- The four actions ---


def start_task(task_id: str, minutes: int = None) -> dict:
    """
    Start this task now. Whatever is running is paused in the same step.
    The estimate is never changed, only the booked length.
    """
    with finish_lock:
        path = _one(task_id)
        meta = frontmatter.load(path).metadata
        title = _title(meta, path)
        now = datetime.now()
        if started_at(meta, now):
            last = _read_record()
            same = last.get("started") == task_id
            return _answer("already_started", f"Already started: {title}", last if same else None)

        if minutes is None:
            start = compute_scheduled_start(meta)
            if start and datetime.fromisoformat(compute_scheduled_end(meta)) > now:
                minutes = parse_duration_to_minutes(str(meta.get("scheduled_duration") or ""))
            minutes = minutes or minutes_left(meta) or DEFAULT_MINUTES
        minutes = _whole(minutes, 1, 720, "A task")

        start = now.replace(second=0, microsecond=0)
        end = start + timedelta(minutes=minutes)
        with _Change(title) as change:
            change.record["started"] = task_id
            ours = {title}
            for other in _all_running(now):
                other_meta = frontmatter.load(other).metadata
                left = _pause(change, other, other_meta, now)
                ours.add(_title(other_meta, other))
                change.notes.append(
                    f"Saved {_title(other_meta, other)}, {minutes_to_duration_str(left)} left."
                )

            # A booked event moves here. One from an earlier session is history,
            # so it stays where it is and this session gets its own.
            booked = meta.get("status") == "scheduled" and not meta.get("started_at")
            event_id = meta.get("calendar_event_id") if booked else None
            if not change.move_event(event_id, start, end) and change.calendar_ok:
                event_id = change.new_event(meta, title, start, end)
            change.save(
                path,
                {
                    "status": "scheduled",
                    "scheduled_date": start.strftime("%Y-%m-%d"),
                    "scheduled_time": start.strftime("%I:%M %p"),
                    "scheduled_duration": f"{minutes}min",
                    "started_at": start.strftime("%Y-%m-%dT%H:%M"),
                    "stopped_on": None,
                    "calendar_event_id": event_id,
                },
            )
            change.save_timer(**{"break": None})
            change.note_overlap(start, end, ours)
        return change.answer("started", f"Started: {title}, until {_clock(end)}.")


def _all_running(now: datetime) -> list:
    found = []
    for path in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
        try:
            if started_at(frontmatter.load(path).metadata, now):
                found.append(path)
        except Exception as e:
            print(f"Skipped unreadable task file {path.name}: {e}")
    return found


def take_break(task_id: str, left: int = None, minutes: int = None) -> dict:
    """
    Pause this task and start a break. During the break, calling it again with
    `left` corrects the time left; the break itself doesn't get longer.
    """
    if left is not None:
        left = _whole(left, 1, 720, "Time left")
    minutes = _whole(minutes or BREAK_MINUTES, 1, 240, "A break")
    with finish_lock:
        path = _one(task_id)
        meta = frontmatter.load(path).metadata
        title = _title(meta, path)
        now = datetime.now()

        if current_break([meta], now):
            last = _read_record()
            mine = last.get("paused") == task_id and not last["undone"]
            if left is not None and left != minutes_left(meta):
                _correct_left(path, left, last if mine else None)
            return _answer("on_break", f"On a break from {title}", last if mine else None)

        if not started_at(meta, now) and not in_its_slot(meta, now):
            raise ValueError(f"{title} isn't running. Nothing was changed.")
        until = now.replace(second=0, microsecond=0) + timedelta(minutes=minutes)
        with _Change(title) as change:
            change.record["paused"] = task_id
            left = _pause(change, path, meta, now, left)
            change.save_timer(
                **{"break": {"task_id": task_id, "until": until.strftime("%Y-%m-%dT%H:%M")}}
            )
        return change.answer(
            "on_break",
            f"Break until {_clock(until)}. Saved {title}, {minutes_to_duration_str(left)} left.",
        )


def _correct_left(path, left: int, record) -> None:
    """Change only the time left. Undo still goes back to before the break."""
    ours = None
    if record:
        relative = path.relative_to(VAULT_PATH).as_posix()
        ours = next((f for f in record["files"] if f["path"] == relative), None)
        if ours and ours["sha256"] != _fingerprint(path):
            ours = None  # edited by hand since, so Undo must go on noticing that
    post = frontmatter.load(path)
    post.metadata["remaining"] = minutes_to_duration_str(left)
    path.write_bytes(frontmatter.dumps(post).encode("utf-8"))
    if ours:
        ours["sha256"] = _fingerprint(path)
        _write_record(record)


def stop_task(task_id: str) -> dict:
    """Stop for today: the place is saved, and the task isn't suggested again today."""
    with finish_lock:
        path = _one(task_id)
        meta = frontmatter.load(path).metadata
        title = _title(meta, path)
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        running = started_at(meta, now) or in_its_slot(meta, now)

        if not running and not current_break([meta], now):
            if str(meta.get("stopped_on") or "")[:10] == today:
                last = _read_record()
                same = last.get("stopped") == task_id
                return _answer("already_stopped", f"Already stopped: {title}", last if same else None)
            raise ValueError(f"{title} isn't running. Nothing was changed.")

        with _Change(title) as change:
            change.record["stopped"] = task_id
            left = _pause(change, path, meta, now) if running else minutes_left(meta)
            change.save(path, {"stopped_on": today})
            change.save_timer(**{"break": None})
        words = f", {minutes_to_duration_str(left)} left" if left else ""
        return change.answer("stopped", f"Stopped for today: {title}{words}.")


def add_time(task_id: str, minutes: int) -> dict:
    """More time for the running task, or a longer break if it is on one."""
    minutes = _whole(minutes, 1, 240, "More time")
    with finish_lock:
        path = _one(task_id)
        meta = frontmatter.load(path).metadata
        title = _title(meta, path)
        now = datetime.now()
        this_minute = now.replace(second=0, microsecond=0)

        more = _read_timer().get("more") or {}
        if more.get("task_id") == task_id and now - datetime.fromisoformat(more["at"]) < REPEAT:
            last = _read_record()
            same = last.get("extended") == task_id
            return _answer("already_added", "That was just added.", last if same else None)
        stamp = {"task_id": task_id, "at": now.isoformat()}

        pause = current_break([meta], now)
        if pause:
            until = max(datetime.fromisoformat(pause["until"]), this_minute)
            until += timedelta(minutes=minutes)
            with _Change(title) as change:
                change.record["extended"] = task_id
                saved = {"task_id": task_id, "until": until.strftime("%Y-%m-%dT%H:%M")}
                change.save_timer(**{"break": saved, "more": stamp})
            return change.answer("on_break", f"Break until {_clock(until)}.")

        if not started_at(meta, now) and not in_its_slot(meta, now):
            raise ValueError(f"{title} isn't running. Nothing was changed.")
        start = compute_scheduled_start(meta)
        # If the time is already up, the extra minutes count from now
        end = max(datetime.fromisoformat(compute_scheduled_end(meta)), this_minute)
        end += timedelta(minutes=minutes)
        with _Change(title) as change:
            change.record["extended"] = task_id
            change.move_event(meta.get("calendar_event_id"), start, end)
            length = int((end - start).total_seconds() // 60)
            change.save(path, {"scheduled_duration": f"{length}min"})
            change.save_timer(more=stamp)
        return change.answer("extended", f"{title}, until {_clock(end)}.")


# --- Undo ---


def put_back(record: dict) -> list:
    """Reverse one action. Returns notes on anything left as it was."""
    notes = []
    new_ids = {}

    while record["events"]:
        try:
            _put_event_back(record["events"][-1], new_ids)
        except Exception as e:
            print(f"Could not restore a calendar event: {e}")
            note = "Its calendar event couldn't be restored, so check your calendar."
            if note not in notes:
                notes.append(note)
        record["events"].pop()

    # The newest first: a file can have been saved twice in one action
    for entry in reversed(record["files"]):
        path = VAULT_PATH / entry["path"]
        if not path.exists():
            found = _live_tasks(entry["id"]) if entry["id"] else []
            if len(found) != 1:
                notes.append("One task was finished or removed since, so it was left alone.")
                continue
            path = found[0]
        if "sha256" in entry and _fingerprint(path) != entry["sha256"]:
            notes.append(f"{path.stem} was edited since, so it was left alone.")
            continue
        path.write_bytes(entry["original"].encode("utf-8"))

    for old, new in new_ids.items():
        for entry in record["files"]:
            for path in _live_tasks(entry["id"]):
                post = frontmatter.load(path)
                if post.metadata.get("calendar_event_id") == old:
                    post.metadata["calendar_event_id"] = new
                    path.write_bytes(frontmatter.dumps(post).encode("utf-8"))

    _write_timer(record["timer"])
    return notes


def _put_event_back(entry: dict, new_ids: dict) -> None:
    from calendar_writer import get_personal_service

    events = get_personal_service().events()
    if "made" in entry:
        if _get_event(entry["made"]):
            events.delete(calendarId="primary", eventId=entry["made"]).execute()
        return
    before = entry["before"]
    now = _get_event(before["id"])
    if now is None:
        keep = ("summary", "description", "location", "colorId", "start", "end", "reminders")
        body = {k: before[k] for k in keep if k in before}
        new_ids[before["id"]] = events.insert(calendarId="primary", body=body).execute()["id"]
        return
    # Moved by hand since? Then leave it
    for side in ("start", "end"):
        if entry[side] and _local(now[side]) != datetime.fromisoformat(entry[side]):
            return
    times = {s: {"dateTime": None, "date": None, **before[s]} for s in ("start", "end")}
    _patch_times(before["id"], times["start"], times["end"])


def _local(side: dict):
    text = side.get("dateTime")
    return datetime.fromisoformat(text).replace(tzinfo=None) if text else None
