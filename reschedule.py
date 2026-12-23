import threading
import frontmatter
from pathlib import Path
from datetime import datetime, timedelta
from vault_reader import read_tasks
from llm import ask
from config import INBOX, TASKS, SCHEDULED, CHECKINS
from checkin import create_checkin

# Held while a task is being finished or put back, so a double tap (or the app
# and the widget at once) can't finish the same task twice.
finish_lock = threading.RLock()


class TaskNotFound(LookupError):
    """There is no open task by that name or ID."""


def update_task_file(filepath: Path, updates: dict) -> None:
    """
    Update specific frontmatter fields in an existing task file.
    """
    post = frontmatter.load(filepath)

    for key, value in updates.items():
        post.metadata[key] = value

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(frontmatter.dumps(post))

    print(f"Updated: {filepath.name}")


def find_task_file(task_title: str) -> Path | None:
    """
    Find a task file by title. Tries exact match first, then fuzzy.
    Returns the filepath if found, None otherwise.
    """
    all_files = list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md"))

    # Pass 1: exact match (case-insensitive)
    for filepath in all_files:
        post = frontmatter.load(filepath)
        title = post.metadata.get("title", "")
        if task_title.lower() == title.lower():
            return filepath

    # Pass 2: fuzzy match (substring either direction)
    for filepath in all_files:
        post = frontmatter.load(filepath)
        title = post.metadata.get("title", "")
        if not title:
            continue  # an empty title is "in" every other title
        if task_title.lower() in title.lower() or title.lower() in task_title.lower():
            return filepath

    return None


def find_task_by_exact_title(task_title: str) -> Path | None:
    """Find a task file by its exact title, ignoring capitals and outer spaces."""
    wanted = task_title.strip().lower()
    if not wanted:
        return None
    for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
        title = str(frontmatter.load(filepath).metadata.get("title") or "")
        if title.strip().lower() == wanted:
            return filepath
    return None


def find_task_by_id(task_id: str) -> Path | None:
    """
    Find a task file by its stable id field.
    Preferred over find_task_file (title-based) for anything built
    after the Stable Task ID system — falls back to None if not found,
    caller can fall back to title matching if needed for pre-migration code paths.
    """
    all_files = list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md"))

    for filepath in all_files:
        post = frontmatter.load(filepath)
        if post.metadata.get("id") == task_id:
            return filepath

    return None


def is_blocked(metadata: dict) -> bool:
    """
    Check whether a task's blocked_by dependencies are still incomplete.
    Returns True if ANY blocking task is not yet done.
    """
    blocked_by = metadata.get("blocked_by") or []
    if not blocked_by:
        return False

    for blocking_id in blocked_by:
        filepath = find_task_by_id(blocking_id)
        if not filepath:
            continue  # dangling reference — don't block on something that doesn't exist
        blocking_post = frontmatter.load(filepath)
        if blocking_post.metadata.get("status") != "done":
            return True

    return False


# Cut-offs for when a deadline counts as pressing. These mirror
# RECENTLY_DUE_DAYS / DUE_SOON_DAYS in web/src/components/TaskPool.jsx --
# change them together, or the pool and the scheduler will disagree about
# which muted tasks are hidden.
RECENTLY_DUE_DAYS = 5
DUE_SOON_DAYS = 7


def is_muted(metadata: dict, now: datetime = None) -> bool:
    """
    True if a task is muted AND nothing currently overrides the mute.

    "Mute for now" only ever hides a task that would otherwise sit in the
    pool's Overdue or Backlog sections. The mute is ignored (returns False)
    when the task is clearly live:
      - it is scheduled or in progress
      - it is planned for today or a later date
      - its deadline is pressing: up to RECENTLY_DUE_DAYS late, due today,
        or due within DUE_SOON_DAYS

    Used by Generate Schedule, What Now and the basket pool so a muted task
    is skipped server-side, not just hidden in the web app.
    """
    if not metadata.get("muted"):
        return False
    if metadata.get("status") in ("scheduled", "in-progress"):
        return False

    from date_parser import effective_now

    now = now or datetime.now()

    planned = str(metadata.get("planned_date") or "")
    if planned and planned != "None" and planned[:10] >= now.strftime("%Y-%m-%d"):
        return False

    deadline = str(metadata.get("deadline") or "")
    if deadline and deadline != "None":
        try:
            due = datetime.strptime(deadline[:10], "%Y-%m-%d").date()
        except ValueError:
            return True  # unreadable deadline -- treat as no deadline
        days = (due - effective_now(now).date()).days
        if -RECENTLY_DUE_DAYS <= days <= DUE_SOON_DAYS:
            return False

    return True


def _panic_snapshot_path():
    from config import VAULT_PATH

    return VAULT_PATH / "system" / "last_panic.json"


def _next_day_boundary(now: datetime) -> datetime:
    """The next 3am -- the app's day boundary (see effective_now)."""
    boundary = now.replace(hour=3, minute=0, second=0, microsecond=0)
    if boundary <= now:
        boundary += timedelta(days=1)
    return boundary


def _read_panic_snapshot():
    """The saved pre-panic snapshot, or None if missing, unreadable or expired."""
    import json

    path = _panic_snapshot_path()
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            snap = json.load(f)
        if datetime.fromisoformat(snap["expires"]) <= datetime.now():
            return None
        if not snap.get("tasks"):
            return None
        return snap
    except (ValueError, KeyError, OSError):
        return None


def _write_panic_snapshot(entries: list, now: datetime) -> None:
    """
    Save what a panic is about to reset so undo_panic() can put it back.
    Merges into a still-valid earlier snapshot, so pressing Panic twice
    doesn't make the first one un-undoable. Expires at the next 3am.
    """
    import json

    existing = _read_panic_snapshot()
    merged = list(existing["tasks"]) if existing else []
    seen = {e.get("id") or e.get("title") for e in merged}
    for entry in entries:
        key = entry.get("id") or entry.get("title")
        if key not in seen:
            merged.append(entry)
            seen.add(key)

    path = _panic_snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(
            {
                "created": now.isoformat(),
                "expires": _next_day_boundary(now).isoformat(),
                "tasks": merged,
            },
            f,
            indent=2,
        )


def panic_undo_status() -> dict:
    snap = _read_panic_snapshot()
    return {"available": bool(snap), "count": len(snap["tasks"]) if snap else 0}


def undo_panic() -> dict:
    """
    Put back what the last panic reset: re-book each task at its original
    date and time and restore its deferral count. Tasks that were
    rescheduled, completed or deleted since are skipped; any that fail to
    re-book stay in the snapshot so undo can be retried.
    """
    import json

    snap = _read_panic_snapshot()
    if not snap:
        return {"status": "none", "message": "Nothing to undo."}

    from calendar_writer import schedule_task
    from split_task import parse_duration_to_minutes

    restored = 0
    skipped = 0
    failed = []

    for entry in snap["tasks"]:
        filepath = (
            find_task_by_id(entry["id"])
            if entry.get("id")
            else find_task_file(entry.get("title", ""))
        )
        if not filepath:
            skipped += 1
            continue
        post = frontmatter.load(filepath)
        if post.metadata.get("status") != "unscheduled":
            skipped += 1  # already rescheduled, started or finished since
            continue

        minutes = parse_duration_to_minutes(entry.get("duration") or "") or 60
        title = post.metadata.get("title", entry.get("title", ""))
        try:
            result = schedule_task(
                task_title=title,
                duration_minutes=minutes,
                preferred_start=entry.get("scheduled_time"),
                preferred_date=entry.get("scheduled_date"),
            )
        except Exception as e:
            print(f"Undo panic: could not re-book '{title}': {e}")
            result = {}
        if str(result.get("status", "")).startswith("scheduled"):
            update_task_file(filepath, {"times_deferred": entry.get("times_deferred", 0)})
            restored += 1
        else:
            failed.append(entry)

    path = _panic_snapshot_path()
    if failed:
        snap["tasks"] = failed
        with open(path, "w", encoding="utf-8") as f:
            json.dump(snap, f, indent=2)
    else:
        path.unlink(missing_ok=True)

    create_checkin(
        doing="undid panic reset",
        energy="unknown",
        notes=f"restored {restored} task(s)",
    )

    parts = [f"Restored {restored} task(s)."]
    if skipped:
        parts.append(f"{skipped} skipped (already rescheduled or finished).")
    if failed:
        parts.append(f"{len(failed)} couldn't be re-booked; Undo is still available.")
    return {
        "status": "undone",
        "restored": restored,
        "skipped": skipped,
        "failed": len(failed),
        "message": " ".join(parts),
    }


def panic_button(reason: str = "") -> str:
    """
    Panic button - nothing gets done, redistribute without judgment.
    Marks all scheduled tasks as unscheduled and resets their schedules.
    Saves a snapshot first so the reset can be undone (see undo_panic).
    """
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    reset_count = 0

    all_files = list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md"))

    # First pass: find what this panic will reset and snapshot it BEFORE
    # touching anything, so even a failure part-way through leaves an undo.
    to_reset = []
    snapshot_entries = []
    for filepath in all_files:
        post = frontmatter.load(filepath)
        if post.metadata.get("status") != "scheduled":
            continue
        # make sure to only reset tasks scheduled today
        scheduled_date = post.metadata.get("scheduled_date", today_str)
        if scheduled_date != today_str:
            continue
        to_reset.append((filepath, post, scheduled_date))
        if post.metadata.get("scheduled_time"):
            snapshot_entries.append(
                {
                    "id": post.metadata.get("id"),
                    "title": post.metadata.get("title", ""),
                    "scheduled_time": post.metadata.get("scheduled_time"),
                    "scheduled_date": str(scheduled_date),
                    "duration": post.metadata.get("scheduled_duration")
                    or post.metadata.get("duration_estimated", ""),
                    "times_deferred": post.metadata.get("times_deferred", 0),
                }
            )
    if snapshot_entries:
        try:
            _write_panic_snapshot(snapshot_entries, now)
        except OSError as e:
            print(f"Warning: could not save panic undo snapshot: {e}")

    for filepath, post, _scheduled_date in to_reset:
        # Delete calendar event before clearing ID
        event_id = post.metadata.get("calendar_event_id")
        if event_id:
            from calendar_writer import delete_calendar_event

            delete_calendar_event(event_id)

        updates = {
            "status": "unscheduled",
            "scheduled_time": None,
            "scheduled_date": None,
            "calendar_event_id": None,
            "times_deferred": post.metadata.get("times_deferred", 0) + 1,
        }
        update_task_file(filepath, updates)
        reset_count += 1

    # Log a checkin
    create_checkin(
        doing="panic reset",
        energy="unknown",
        mood="resetting",
        notes=reason if reason else "day reset, no judgment",
    )

    message = f"Reset {reset_count} tasks. Fresh start, no judgment."
    print(message)
    return message


def stopping_now(
    task_title: str,
    progress: str,
    remaining: str,
    continuation_note: str = "",
    energy: str = "unknown",
) -> str:
    filepath = find_task_file(task_title)

    if filepath:
        post = frontmatter.load(filepath)

        event_id = post.metadata.get("calendar_event_id")
        truncate_succeeded = True
        if event_id:
            from calendar_writer import truncate_calendar_event

            truncate_succeeded = truncate_calendar_event(event_id)

        # Compute actual elapsed time to reflect the truncation in the file too
        scheduled_time = post.metadata.get("scheduled_time")
        scheduled_date = post.metadata.get(
            "scheduled_date", datetime.now().strftime("%Y-%m-%d")
        )
        elapsed_str = None
        if scheduled_time:
            try:
                try:
                    start = datetime.strptime(
                        f"{scheduled_date} {scheduled_time}", "%Y-%m-%d %I:%M %p"
                    )
                except ValueError:
                    start = datetime.strptime(
                        f"{scheduled_date} {scheduled_time}", "%Y-%m-%d %H:%M"
                    )
                elapsed_minutes = max(
                    1, round((datetime.now() - start).total_seconds() / 60)
                )
                elapsed_str = f"{elapsed_minutes}min"
            except Exception:
                pass

        updates = {
            "status": "in-progress",
            "progress": progress,
            "remaining": remaining,
            "continuation_note": continuation_note,
        }

        if elapsed_str:
            updates["scheduled_duration"] = elapsed_str

        if truncate_succeeded:
            updates["calendar_event_id"] = None
        else:
            print(
                f"Warning: could not truncate calendar event for '{task_title}' — "
                "keeping calendar_event_id so it isn't orphaned."
            )

        update_task_file(filepath, updates)
    else:
        print(f"Could not find task matching: {task_title}")
        print("Logging checkin anyway, so the note isn't lost.")

    create_checkin(
        doing=f"stopping on: {task_title}",
        energy=energy,
        notes=f"progress: {progress}, remaining: {remaining}. {continuation_note}",
    )

    if not filepath:
        raise TaskNotFound(
            f"No open task matches '{task_title}', so its progress wasn't saved. "
            "Your note is in check-ins."
        )

    message = f"Progress saved on '{task_title}'. {remaining} remaining. Continuation note logged."
    print(message)
    return message



def retry_later(
    task_title: str,
    retry_time: str,
    retry_note: str = "",
    energy: str = "unknown",
    auto_reschedule: bool = True,
) -> str:
    # parse_retry_time()'s own regex requires a digit (a time) to match at
    # all -- bare date phrases like "tomorrow" or "friday" have none, so it
    # fell through its "can't parse, pass through as-is" branch and the
    # literal word got saved into planned_date/retry_at, which the frontend
    # then can't render as a date at all ("Invalid Date"). Reuse the shared
    # deterministic date parser instead -- same one date_parser already
    # uses for deadlines and /parse-date -- which handles date-only and
    # date+time alike, and returns None (an explicit refusal) instead of
    # ever passing through unparseable text.
    from date_parser import parse_natural_date

    parsed = parse_natural_date(retry_time)
    if parsed is None:
        raise ValueError(
            f"Couldn't read \"{retry_time}\" as a date/time. Try: tomorrow, "
            f'tomorrow 9am, friday, friday 5pm, or 2026-10-20.'
        )

    has_time = "T" in parsed
    retry_date = parsed.split("T")[0]
    # Keep the rest of this function's existing "YYYY-MM-DD HH:MM" shape
    # when a time was given; date-only skips straight to just moving the
    # day (no time to auto-reschedule against).
    retry_time = parsed.replace("T", " ") if has_time else retry_date

    filepath = find_task_file(task_title)

    if filepath:
        post = frontmatter.load(filepath)

        # Delete calendar event if exists
        event_id = post.metadata.get("calendar_event_id")
        if event_id:
            from calendar_writer import delete_calendar_event

            delete_calendar_event(event_id)

        # Update task file to unscheduled
        updates = {
            "retry_at": retry_time,
            "retry_note": retry_note if retry_note else "retrying later",
            "times_deferred": post.metadata.get("times_deferred", 0) + 1,
            "status": "unscheduled",
            "scheduled_time": None,
            "scheduled_date": None,
            "calendar_event_id": None,
            "planned_date": retry_date,
        }
        update_task_file(filepath, updates)

        if not has_time:
            # Date only, e.g. "tomorrow" with no time -- nothing to
            # auto-reschedule against. Just move the day and stop; the
            # task stays unscheduled for that date like any other planned
            # task, to be scheduled normally later.
            message = f"'{task_title}' moved to {retry_date} (no specific time given, so it's unscheduled for that day)."
            print(message)
            create_checkin(
                doing=f"retry scheduled: {task_title}",
                energy=energy,
                notes=f"retry at {retry_date}. {retry_note}",
            )
            return message

        # Auto-reschedule with conflict detection
        if auto_reschedule and retry_time:
            try:
                from calendar_writer import schedule_task, check_slot_conflict
                from datetime import datetime, timedelta
                import re

                retry_dt = datetime.strptime(retry_time, "%Y-%m-%d %H:%M")
                retry_date_str = retry_dt.strftime("%Y-%m-%d")

                # Get task duration
                duration_str = post.metadata.get(
                    "scheduled_duration"
                ) or post.metadata.get("duration_estimated", "60min")
                total_minutes = 0
                hr_match = re.search(r"([\d.]+)\s*hr", str(duration_str))
                min_match = re.search(r"(\d+)\s*min", str(duration_str))
                if hr_match:
                    total_minutes += int(float(hr_match.group(1)) * 60)
                if min_match:
                    total_minutes += int(min_match.group(1))
                if total_minutes == 0:
                    total_minutes = 60

                # Check for conflict at requested time
                end_dt = retry_dt + timedelta(minutes=total_minutes)
                conflict = check_slot_conflict(retry_dt.isoformat(), end_dt.isoformat())

                if conflict["conflict"]:
                    # Find next available slot after retry time
                    print(
                        f"Conflict at {retry_dt.strftime('%I:%M %p')} with '{conflict['conflicting_event']}', finding next slot..."
                    )
                    scheduled_start = None
                    check_time = retry_dt
                    for _ in range(16):  # try up to 4 hours in 15 min increments
                        check_time = check_time + timedelta(minutes=15)
                        check_end = check_time + timedelta(minutes=total_minutes)
                        c = check_slot_conflict(
                            check_time.isoformat(), check_end.isoformat()
                        )
                        if not c["conflict"]:
                            scheduled_start = check_time
                            break

                    if scheduled_start:
                        result = schedule_task(
                            task_title=task_title,
                            duration_minutes=total_minutes,
                            preferred_start=scheduled_start.strftime("%H:%M"),
                            preferred_date=retry_date_str,
                        )
                        if result.get("status") == "scheduled":
                            message = f"'{task_title}' rescheduled to {result['start']} ({conflict['conflicting_event']} was at {retry_dt.strftime('%I:%M %p')})."
                            print(message)
                            create_checkin(
                                doing=f"retry scheduled: {task_title}",
                                energy=energy,
                                notes=f"retry at {retry_time}. {retry_note}",
                            )
                            return message
                else:
                    # No conflict — schedule at requested time
                    result = schedule_task(
                        task_title=task_title,
                        duration_minutes=total_minutes,
                        preferred_start=retry_dt.strftime("%H:%M"),
                        preferred_date=retry_date_str,
                    )
                    if result.get("status") == "scheduled":
                        message = f"'{task_title}' rescheduled to {result['start']}."
                        print(message)
                        create_checkin(
                            doing=f"retry scheduled: {task_title}",
                            energy=energy,
                            notes=f"retry at {retry_time}. {retry_note}",
                        )
                        return message

            except Exception as e:
                print(f"Auto-reschedule failed: {e}, falling back to unscheduled")

    else:
        print(f"Could not find task matching: {task_title}")

    # Fallback checkin if auto-reschedule failed or wasn't attempted
    create_checkin(
        doing=f"retry scheduled: {task_title}",
        energy=energy,
        notes=f"retry at {retry_time}. {retry_note}",
    )

    message = f"'{task_title}' set to retry at {retry_time}."
    print(message)
    return message


def plan_task(task_title: str, planned_date: str) -> str:
    """
    Assign a planned date to a task without scheduling a specific time.

    If the task currently has a planned window (planned_window_start/end --
    see plan_task_window below), pinning an explicit date that falls inside
    that window leaves the window in place as context ("planned for Thu,
    within the Wed-Fri window the task was given"). Pinning a date outside
    the window replaces it entirely -- an explicit day is a stronger,
    more specific signal than the window it may have come from, and a
    stale window left behind once it's been contradicted would just be
    confusing to display and to feed into Generate Schedule.
    """
    filepath = find_task_file(task_title)
    planned_date = planned_date.strip()

    if not filepath:
        return f"Could not find task: {task_title}"

    post = frontmatter.load(filepath)
    window_start = post.metadata.get("planned_window_start")
    window_end = post.metadata.get("planned_window_end")

    updates = {"planned_date": planned_date}
    if window_start and window_end and not (window_start <= planned_date <= window_end):
        updates["planned_window_start"] = None
        updates["planned_window_end"] = None
    update_task_file(filepath, updates)

    message = f"'{task_title}' planned for {planned_date}."
    print(message)
    return message


def plan_task_window(task_title: str, start_date: str, end_date: str) -> str:
    """
    Assign a flexible planned window to a task -- "sometime between these
    two dates" rather than a single pinned day. Clears any existing single
    planned_date (the window becomes the task's flexible state); Generate
    Schedule is responsible for actually placing it within [start, end]
    as a hard constraint (see generate_schedule.py).
    """
    filepath = find_task_file(task_title)
    if not filepath:
        return f"Could not find task: {task_title}"

    updates = {
        "planned_date": None,
        "planned_window_start": start_date,
        "planned_window_end": end_date,
    }
    update_task_file(filepath, updates)

    message = f"'{task_title}' planned sometime between {start_date} and {end_date}."
    print(message)
    return message


def extend_task(
    task_title: str, additional_minutes: int, energy: str = "unknown"
) -> str:
    """
    Extend a task that's currently in progress.
    Deletes the existing calendar event and creates a new one
    starting at the original scheduled time with extended duration.
    """
    from calendar_writer import delete_calendar_event, create_calendar_event
    from datetime import datetime, timedelta

    filepath = find_task_file(task_title)

    if not filepath:
        print(f"Could not find task matching: {task_title}")
        return f"Could not find task: {task_title}"

    post = frontmatter.load(filepath)

    # for a task to be extended it needs to be scheduled
    status = post.metadata.get("status", "")
    if status != "scheduled":
        return f"'{task_title}' is not currently scheduled. Schedule it first before extending."

    scheduled_time = post.metadata.get("scheduled_time")
    scheduled_date = post.metadata.get("scheduled_date")
    duration_estimated = post.metadata.get("duration_estimated", "")
    event_id = post.metadata.get("calendar_event_id")

    if not scheduled_time:
        return f"No scheduled time found for '{task_title}'. Cannot extend."

    # Use scheduled_date if available, otherwise today
    date_str = scheduled_date if scheduled_date else datetime.now().strftime("%Y-%m-%d")

    # Parse original start time
    try:
        try:
            original_start = datetime.strptime(
                f"{date_str} {scheduled_time}", "%Y-%m-%d %I:%M %p"
            )
        except ValueError:
            original_start = datetime.strptime(
                f"{date_str} {scheduled_time}", "%Y-%m-%d %H:%M"
            )
    except Exception:
        return f"Could not parse scheduled time '{scheduled_time}' for '{task_title}'."

    # Parse existing duration to calculate new end time
    # duration_estimated format: "1hr", "45min", "1.5hr", "2hr"
    existing_minutes = 0
    if duration_estimated:
        import re

        hr_match = re.search(r"([\d.]+)\s*hr", duration_estimated)
        min_match = re.search(r"(\d+)\s*min", duration_estimated)
        if hr_match:
            existing_minutes += int(float(hr_match.group(1)) * 60)
        if min_match:
            existing_minutes += int(min_match.group(1))

    total_minutes = existing_minutes + additional_minutes
    new_end = original_start + timedelta(minutes=total_minutes)

    # Delete old calendar event
    if event_id:
        delete_calendar_event(event_id)

    # Create new calendar event from original start to new end
    new_event_id = create_calendar_event(
        title=task_title,
        start_iso=original_start.isoformat(),
        end_iso=new_end.isoformat(),
        description="Extended by SmartScheduler",
    )

    # Update task file
    new_duration_str = (
        f"{total_minutes}min"
        if total_minutes < 60
        else f"{total_minutes // 60}hr {total_minutes % 60}min".strip()
    )
    updates = {
        "calendar_event_id": new_event_id,
        "duration_estimated": new_duration_str,
        "status": "scheduled",
    }
    update_task_file(filepath, updates)

    # Log checkin
    create_checkin(
        doing=f"extending: {task_title}",
        energy=energy,
        notes=f"added {additional_minutes} min, new total {new_duration_str}",
    )

    message = f"'{task_title}' extended by {additional_minutes} min. New end: {new_end.strftime('%I:%M %p')}."
    print(message)
    return message


def complete_task(
    task_title: str,
    actual_duration: str = "",
    energy: str = "unknown",
    notes: str = "",
    actual_completion_time: str = None,
) -> str:
    """
    Mark a task as complete, delete calendar event, log checkin.
    Moves to done/ folder, LLM decides keep/delete, spawns next instance if recurring.

    actual_completion_time: optional explicit ISO datetime (e.g. from the
    "Completed At/In" action) for exactly when the task actually finished.
    Takes priority over actual_duration for calendar adjustment when both
    are somehow present. actual_duration continues to also feed the
    existing duration_actual metadata / checkin note regardless.

    The title has to match exactly (capitals and spaces at the ends aside).
    A near match could finish the wrong task, so it raises TaskNotFound.
    """
    filepath = find_task_by_exact_title(task_title)
    if filepath is None:
        raise TaskNotFound(
            f"No open task is called '{task_title}', so nothing was marked done."
        )
    finish_task_file(
        filepath,
        task_title,
        actual_duration=actual_duration,
        energy=energy,
        notes=notes,
        actual_completion_time=actual_completion_time,
    )
    message = f"'{task_title}' marked as done. Well done."
    print(message)
    return message


def finish_task_file(
    filepath: Path,
    task_title: str,
    actual_duration: str = "",
    energy: str = "unknown",
    notes: str = "",
    actual_completion_time: str = None,
    keep_done_copy: bool = False,
    adjust_calendar: bool = True,
    touched: dict = None,
) -> None:
    """
    Finish the task in this file. See complete_task() for the first options.

    keep_done_copy: keep a one-off task's done/ copy without asking the LLM.
    adjust_calendar: False leaves the calendar event as it is.
    touched: a dict to fill with what this made, so it can be undone.
    """
    touched = {} if touched is None else touched
    with finish_lock:
        if not filepath.exists():
            raise TaskNotFound(f"'{task_title}' was already finished or moved.")
        post = frontmatter.load(filepath)

        # "Finished at 3:40pm" is just as good a record of how long it took
        # as typing the duration, so derive duration_actual from it. Without
        # this the completion log kept a blank duration whenever the person
        # gave a finish time instead of a length. Must run before the
        # scheduled_time is cleared below.
        if actual_completion_time and not actual_duration:
            from task_entry import compute_scheduled_start
            from split_task import minutes_to_duration_str

            scheduled_start = compute_scheduled_start(post.metadata)
            try:
                finished = datetime.fromisoformat(actual_completion_time)
            except (ValueError, TypeError):
                finished = None
            if scheduled_start and finished:
                minutes = int((finished - scheduled_start).total_seconds() // 60)
                if minutes > 0:
                    actual_duration = minutes_to_duration_str(minutes)

        # A task that was started has a real time to log, over all its
        # sessions. Not handed to the calendar step below, which would stretch
        # the last session's event to the total.
        logged_duration = actual_duration
        if not logged_duration:
            from quick_start import time_worked
            from split_task import minutes_to_duration_str

            worked = time_worked(post.metadata)
            logged_duration = minutes_to_duration_str(worked) if worked else ""

        # Adjust calendar event to reflect actual completion (preserves a
        # historical record), rather than deleting it outright — same
        # approach as Stopping Now. Doesn't block completion if this fails
        # — just logged, so a calendar hiccup never prevents the task
        # itself from being marked done.
        event_id = post.metadata.get("calendar_event_id")
        if event_id and adjust_calendar:
            from calendar_writer import truncate_calendar_event

            actual_end_dt = None
            actual_duration_minutes = None
            if actual_completion_time:
                try:
                    actual_end_dt = datetime.fromisoformat(actual_completion_time)
                except (ValueError, TypeError):
                    actual_end_dt = None
            elif actual_duration:
                from split_task import parse_duration_to_minutes

                actual_duration_minutes = parse_duration_to_minutes(actual_duration)

            truncate_succeeded = truncate_calendar_event(
                event_id,
                actual_end=actual_end_dt,
                actual_duration_minutes=actual_duration_minutes,
            )
            if not truncate_succeeded:
                print(
                    f"Warning: could not truncate/delete calendar event {event_id} "
                    f"for completed task '{task_title}' — may need manual cleanup in Google Calendar."
                )

        # Update completion fields
        post.metadata["status"] = "done"
        post.metadata["calendar_event_id"] = None
        post.metadata["scheduled_time"] = None
        post.metadata["progress"] = "100%"
        post.metadata["remaining"] = "0"
        post.metadata["completed"] = datetime.now().strftime("%Y-%m-%d")
        post.metadata["duration_actual"] = logged_duration

        # Move file to done/ folder FIRST so recurrence spawn has no collision
        from config import DONE

        DONE.mkdir(parents=True, exist_ok=True)
        done_path = DONE / filepath.name

        # Handle filename collision in done/
        counter = 2
        while done_path.exists():
            done_path = DONE / f"{filepath.stem}_{counter}.md"
            counter += 1

        # Write updated frontmatter to done/ location
        with open(done_path, "w", encoding="utf-8") as f:
            f.write(frontmatter.dumps(post))
        touched["done_copy"] = done_path

        # Delete original file
        filepath.unlink()
        print(f"Moved to done/: {done_path.name}")

        # THEN spawn recurrence — original file is gone, no collision
        recurrence = post.metadata.get("recurrence")
        if recurrence:
            touched["next_repeat"] = _spawn_next_recurrence(post, filepath)

        # Recurring tasks skip the LLM keep/delete judgment entirely and are
        # deleted from done/ by default — the meaningful historical data
        # (actual vs estimated duration, energy, tags, completion date) is
        # already captured structurally in completed_log.json via
        # log_completed_task() below, so keeping a full markdown file for
        # every single recurrence forever is redundant clutter, not a
        # safeguard. Set preserve_completions: true on a specific task to
        # opt it out and always keep its done/ copies instead (deterministic,
        # no LLM call — an explicit override shouldn't be left to judgment).
        # Non-recurring tasks are unaffected either way.
        preserve = post.metadata.get("preserve_completions", False)
        if preserve:
            kept = True
            print(
                f"Kept done/ copy (preserve_completions set): {post.metadata.get('title', '')}"
            )
        elif recurrence:
            done_path.unlink()
            print(
                f"Deleted done/ copy of recurring task: {post.metadata.get('title', '')}"
            )
            kept = False
        else:
            kept = True if keep_done_copy else None

    # The LLM can take seconds, so it's asked after letting go of the lock
    if kept is None:
        kept = _llm_keep_or_delete(post, done_path)

    # Preserve minimal pattern data regardless of keep/delete outcome
    touched["log_entry"] = log_completed_task(post, kept)

    touched["checkin"] = create_checkin(
        doing=f"completed: {task_title}",
        energy=energy,
        notes=f"actual duration: {logged_duration}. {notes}",
    )


def _llm_keep_or_delete(post: object, done_path) -> bool:
    """
    Ask LLM whether to keep or delete a completed task file.
    Deletes from done/ if disposable. Returns True if kept, False if deleted.
    """
    from llm import ask

    title = post.metadata.get("title", "")
    folder = post.metadata.get("folder", "")
    tags = post.metadata.get("tags", [])
    task_notes = post.content[:200] if post.content else ""

    prompt = f"""A task was just completed. Decide if it should be archived or deleted.

Title: {title}
Folder: {folder}
Tags: {tags}
Notes: {task_notes}

Rules:
- Keep if: work task, project, has meaningful notes, research, writing, studying
- Delete if: errand, housework, simple chore, one-off admin, grocery run, anything trivial
- When in doubt, keep

Reply with ONLY one word: keep or delete"""

    try:
        response = ask(prompt, include_system=False, use_local=False).strip().lower()
        if "delete" in response:
            done_path.unlink()
            print(f"LLM decided: delete {title}")
            return False
        else:
            print(f"LLM decided: keep {title}")
            return True
    except Exception as e:
        print(f"LLM keep/delete failed, keeping file: {e}")
        return True


_WEEKDAY_NAMES = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]


def _spawn_next_recurrence(post: object, original_filepath) -> Path | None:
    """
    Create the next instance of a recurring task. Returns its file.
    Handles: every X days, every X weeks, every X months,
             twice a day, every X hours, biweekly, fortnight,
             on mondays and wednesdays (specific day patterns)
    """
    from datetime import timedelta
    import re
    import uuid

    recurrence = post.metadata.get("recurrence", "")
    if not recurrence:
        return

    recurrence_lower = recurrence.lower()
    days = None
    hours = None

    # Parse recurrence interval
    if (
        "twice a day" in recurrence_lower
        or "2x daily" in recurrence_lower
        or "2 times a day" in recurrence_lower
    ):
        hours = 12
    elif "three times a day" in recurrence_lower or "3x daily" in recurrence_lower:
        hours = 8
    elif "hour" in recurrence_lower:
        match = re.search(r"(\d+)", recurrence_lower)
        hours = int(match.group(1)) if match else 24
    elif any(d in recurrence_lower for d in _WEEKDAY_NAMES):
        # Specific weekdays, e.g. "every Friday" or "on mondays and wednesdays".
        # This must be checked BEFORE the generic "day" branch below: every
        # weekday name ends in "day", so "every Friday" used to be read as
        # "every 1 day" and respawned the task for tomorrow.
        target_days = [i for i, d in enumerate(_WEEKDAY_NAMES) if d in recurrence_lower]
        today_weekday = datetime.now().weekday()
        # Nearest upcoming target day; offset 7 means the same weekday next
        # week, so finishing a Friday task on Friday gives next Friday.
        for offset in range(1, 8):
            if (today_weekday + offset) % 7 in target_days:
                days = offset
                break
    elif "biweekly" in recurrence_lower or "bi-weekly" in recurrence_lower:
        # Before the generic "week" branch, which would read this as 1 week
        days = 14
    elif "fortnight" in recurrence_lower:
        days = 14
    elif "day" in recurrence_lower or "daily" in recurrence_lower:
        match = re.search(r"(\d+)", recurrence_lower)
        days = int(match.group(1)) if match else 1
    elif "week" in recurrence_lower:
        match = re.search(r"(\d+)", recurrence_lower)
        weeks = int(match.group(1)) if match else 1
        days = weeks * 7
    elif "month" in recurrence_lower:
        match = re.search(r"(\d+)", recurrence_lower)
        months = int(match.group(1)) if match else 1
        days = months * 30

    if not days and not hours:
        print(f"Could not parse recurrence: {recurrence}")
        return

    # Calculate next due date
    if hours:
        next_due = datetime.now() + timedelta(hours=hours)
    else:
        next_due = datetime.now() + timedelta(days=days)

    next_due_str = next_due.strftime("%Y-%m-%d")

    # Does this task have a hard deadline or is it flexible?
    original_deadline = post.metadata.get("deadline")
    has_hard_deadline = original_deadline is not None

    # Build new task metadata
    new_metadata = dict(post.metadata)
    # Every spawned instance is a distinct task and needs its own id — the
    # Stable Task ID System (find_task_by_id, task splitting) assumes ids
    # are unique, but this previously carried the parent's id forward
    # unchanged on every recurrence, so all instances of a recurring task
    # shared one id forever.
    new_metadata["id"] = f"task_{uuid.uuid4().hex[:8]}"
    new_metadata["status"] = "unscheduled"
    new_metadata["progress"] = "0%"
    new_metadata["remaining"] = new_metadata.get("duration_estimated", "")
    new_metadata["completed"] = None
    new_metadata["calendar_event_id"] = None
    new_metadata["scheduled_time"] = None
    new_metadata["scheduled_date"] = None
    new_metadata["scheduled_duration"] = None
    new_metadata["retry_at"] = None
    new_metadata["retry_note"] = None
    new_metadata["continuation_note"] = None
    new_metadata["times_deferred"] = 0
    new_metadata["duration_actual"] = None
    # The timer's own fields (quick_start.py) belong to the finished one
    for field in ("started_at", "minutes_worked", "stopped_on"):
        new_metadata.pop(field, None)
    new_metadata["created"] = datetime.now().strftime("%Y-%m-%d")
    # A fresh occurrence starts unmuted even if the finished one was muted
    new_metadata["muted"] = False

    if has_hard_deadline:
        # Deadline-driven recurring task
        new_metadata["deadline"] = next_due_str
        new_metadata["planned_date"] = next_due_str
    else:
        # Flexible recurring task — snooze until interval passes, mark low priority
        new_metadata["deadline"] = None
        new_metadata["planned_date"] = next_due_str
        new_metadata["priority"] = "low"

    # Generate clean filename from title
    clean_title = new_metadata.get("title", "untitled").lower()
    clean_title = clean_title.replace(" ", "_")
    clean_title = re.sub(r"[^\w]", "", clean_title)
    clean_title = re.sub(r"_+", "_", clean_title)
    new_filename = f"{clean_title}.md"

    # Write in same folder as original
    destination = original_filepath.parent
    new_filepath = destination / new_filename

    # Handle collision
    counter = 2
    while new_filepath.exists():
        new_filepath = destination / f"{clean_title}_{counter}.md"
        counter += 1

    new_post = frontmatter.Post(post.content, **new_metadata)
    with open(new_filepath, "w", encoding="utf-8") as f:
        f.write(frontmatter.dumps(new_post))

    interval_str = f"{hours}hr" if hours else f"{days}d"
    print(
        f"Spawned next recurrence: {new_filepath.name} (due {next_due_str}, interval: {interval_str}, {'deadline-driven' if has_hard_deadline else 'flexible/low priority'})"
    )
    return new_filepath


def unschedule_task(task_title: str) -> str:
    """
    Remove calendar event and set task back to unscheduled.
    """
    filepath = find_task_file(task_title)

    if not filepath:
        return f"Could not find task: {task_title}"

    post = frontmatter.load(filepath)

    # Delete calendar event if exists
    event_id = post.metadata.get("calendar_event_id")
    if event_id:
        from calendar_writer import delete_calendar_event

        delete_calendar_event(event_id)

    updates = {
        "status": "unscheduled",
        "calendar_event_id": None,
        "scheduled_time": None,
        "scheduled_date": None,
        "scheduled_duration": None,
    }
    update_task_file(filepath, updates)

    message = f"'{task_title}' unscheduled."
    print(message)
    return message


def log_completed_task(post, kept: bool) -> dict:
    """
    Append a lightweight record of a completed task to the
    Completed Task Preservation Log — feeds future pattern analysis
    (actual vs estimated duration, task type patterns) without
    needing to keep full markdown files around forever.
    Returns the entry it added.
    """
    from config import VAULT_PATH
    import json

    log_path = VAULT_PATH / "system" / "completed_log.json"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    entry = {
        "id": post.metadata.get("id"),
        "title": post.metadata.get("title", ""),
        "completed": post.metadata.get("completed"),
        "duration_estimated": post.metadata.get("duration_estimated"),
        "duration_actual": post.metadata.get("duration_actual"),
        "energy_required": post.metadata.get("energy_required"),
        "tags": post.metadata.get("tags", []),
        "folder": post.metadata.get("folder", ""),
        "kept": kept,
    }

    with finish_lock:
        if log_path.exists():
            with open(log_path, "r", encoding="utf-8") as f:
                try:
                    log = json.load(f)
                except json.JSONDecodeError:
                    log = []
        else:
            log = []

        log.append(entry)

        with open(log_path, "w", encoding="utf-8") as f:
            json.dump(log, f, indent=2)
    return entry


def remove_log_entry(entry: dict) -> None:
    """Take the latest copy of this entry back out of the completed log."""
    from config import VAULT_PATH
    import json

    log_path = VAULT_PATH / "system" / "completed_log.json"
    with finish_lock:
        try:
            log = json.loads(log_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for i in range(len(log) - 1, -1, -1):
            if log[i] == entry:
                del log[i]
                log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")
                return


if __name__ == "__main__":
    print("=== Test Stopping Now ===")
    stopping_now(
        task_title="read-chapter-4-of-text-as-data-textbook",
        progress="50%",
        remaining="30min",
        continuation_note="got through the first section, need to finish the data review",
        energy="medium",
    )

    print("\n=== Test Retry Later ===")
    retry_later(
        task_title="texas data w9",
        retry_time="2026-04-05 10:00",
        retry_note="got distracted, will try again fresh in the morning",
        energy="low",
    )
