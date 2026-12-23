from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List
import uvicorn

from what_now import what_now
from task_entry import add_task
from reschedule import TaskNotFound, panic_button, stopping_now, retry_later
from checkin import create_checkin

app = FastAPI(title="Smart Scheduler")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:5174",
        "http://100.103.66.60:5174",
        "http://192.168.1.157:5174",
    ],
    # Any Tailscale address (100.64.0.0 to 100.127.255.255), so the app still
    # works when it runs on a different machine in the tailnet.
    allow_origin_regex=r"http://100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}:5174",
    allow_methods=["*"],
    allow_headers=["*"],
)

# Create default brackets if none exist
from bracket_manager import create_default_brackets

create_default_brackets()

# The widget finishes tasks by ID, so give one to any task without it (for
# example, a note made by hand in Obsidian)
from backfill_task_ids import backfill_task_ids

try:
    backfill_task_ids()
except Exception as e:
    print(f"Could not add missing task IDs: {e}")

# --- Request Models ---


class WhatNowRequest(BaseModel):
    energy: Optional[str] = None
    slots_remaining: Optional[str] = None


class AddTaskRequest(BaseModel):
    text: Optional[str] = None
    force: Optional[bool] = False
    apply_suggested_dates: Optional[bool] = True
    # Already-parsed task data (e.g. straight from a prior /parse-task
    # preview call, possibly edited). When provided, /add-task skips
    # parsing entirely instead of re-parsing raw text through a second,
    # independent LLM call. A single task can be sent as a one-item list.
    parsed_tasks: Optional[List[dict]] = None


class CheckinRequest(BaseModel):
    doing: str
    energy: Optional[str] = "unknown"
    slots_remaining: Optional[str] = "unknown"
    mood: Optional[str] = ""
    notes: Optional[str] = ""


class PanicRequest(BaseModel):
    reason: Optional[str] = ""


class StoppingNowRequest(BaseModel):
    task_title: str
    progress: str
    remaining: str
    continuation_note: Optional[str] = ""
    energy: Optional[str] = "unknown"


class RetryRequest(BaseModel):
    task_title: str
    retry_time: str
    retry_note: Optional[str] = ""
    energy: Optional[str] = "unknown"


class NoteRequest(BaseModel):
    note: str
    type: Optional[str] = "observation"


class ScheduleTaskRequest(BaseModel):
    task_title: str
    duration_minutes: int
    preferred_start: Optional[str] = None
    preferred_date: Optional[str] = None


class PlanTaskRequest(BaseModel):
    task_title: str
    planned_date: str


class FindSlotRequest(BaseModel):
    duration_minutes: int
    date: Optional[str] = None  # YYYY-MM-DD; None = today


class CompleteTaskRequest(BaseModel):
    task_title: str
    actual_duration: Optional[str] = ""
    actual_completion_time: Optional[str] = None
    energy: Optional[str] = "unknown"
    notes: Optional[str] = ""


class ExtendTaskRequest(BaseModel):
    task_title: str
    additional_minutes: int
    energy: Optional[str] = "unknown"


class DeleteTaskRequest(BaseModel):
    task_title: str


class UnscheduleTaskRequest(BaseModel):
    task_title: str


class CreateBracketRequest(BaseModel):
    name: str
    type: str  # "schedule" or "block"
    color: str  # "green" or "red"
    start_time: str
    end_time: str
    days: list = []
    description: Optional[str] = ""
    reflections: Optional[str] = ""
    specific_date: Optional[str] = None
    mode: Optional[str] = "rigid"
    person: Optional[str] = ""  # "" = your own bracket
    notify: Optional[bool] = None  # None = on for one-offs, off for recurring


class UpdateBracketRequest(BaseModel):
    name: Optional[str] = None
    type: Optional[str] = None
    color: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    days: Optional[list] = None
    description: Optional[str] = None
    reflections: Optional[str] = None
    specific_date: Optional[str] = None
    active: Optional[bool] = None
    mode: Optional[str] = None
    person: Optional[str] = None  # send "" to turn it back into your own bracket
    notify: Optional[bool] = None


class GenerateScheduleRequest(BaseModel):
    scope: str = "today"
    energy: int = 3
    context: Optional[str] = ""
    target_date: Optional[str] = None


class SuggestBracketsRequest(BaseModel):
    context: Optional[str] = ""
    target_date: Optional[str] = None


class CreateHabitRequest(BaseModel):
    title: str
    period: str  # morning | afternoon | evening


class ToggleHabitRequest(BaseModel):
    habit_id: str
    date_str: Optional[str] = None


class SplitTaskRequest(BaseModel):
    task_id: str
    first_chunk_minutes: int


class SetDeadlineRequest(BaseModel):
    task_title: str
    deadline: Optional[str] = None  # None/empty = remove deadline


class ParseDateRequest(BaseModel):
    text: str


class UnplanRequest(BaseModel):
    task_title: str


class MuteTaskRequest(BaseModel):
    task_title: str
    muted: bool = True  # False = unmute


class ExcludeFromBasketRequest(BaseModel):
    task_id: str


# --- Endpoints ---


@app.get("/health")
def health_check():
    """Quick check that the server is running."""
    return {"status": "ok"}


@app.post("/what-now")
def get_what_now(request: WhatNowRequest):
    """What should I do right now?"""
    try:
        response = what_now(
            current_energy=request.energy, slots_remaining=request.slots_remaining
        )
        return {"response": response}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/add-task")
def add_task_endpoint(request: AddTaskRequest):
    """
    Add one or more new tasks. Two modes:
    - parsed_tasks given: skip parsing entirely, create files directly
      from data the /parse-task preview already computed.
    - text given (no parsed_tasks): parse raw text from scratch, as before.
    """
    try:
        from task_entry import create_tasks_from_parsed, title_exists

        # Duplicate protection only applies to the single-task path from
        # AddTaskModal's handleAdd — that's the only caller with a UI to
        # resolve a duplicate (the DUPLICATE step + "Create Anyway" button).
        # Multi-task decomposition and the raw-text path (iPhone Shortcuts)
        # have no such UI, so they stay non-blocking as before rather than
        # silently stranding the person with no way to proceed.
        if (
            request.parsed_tasks
            and len(request.parsed_tasks) == 1
            and not request.force
        ):
            candidate_title = (
                request.parsed_tasks[0].get("title", "").replace("_", " ").strip()
            )
            if candidate_title and title_exists(candidate_title):
                return {"status": "duplicate", "title": candidate_title}

        if request.parsed_tasks:
            filepaths = create_tasks_from_parsed(
                request.parsed_tasks,
                apply_suggested_dates=request.apply_suggested_dates,
            )
        elif request.text:
            filepaths = add_task(
                request.text, apply_suggested_dates=request.apply_suggested_dates
            )
        else:
            raise HTTPException(
                status_code=400, detail="Must provide either text or parsed_tasks."
            )

        if not filepaths:
            raise HTTPException(status_code=400, detail="Failed to parse task.")

        import frontmatter as fm

        titles = [fm.load(fp).metadata.get("title", "") for fp in filepaths]

        return {
            "status": "created",
            "count": len(filepaths),
            "files": [str(fp) for fp in filepaths],
            "titles": titles,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/parse-task")
def parse_task_endpoint(request: AddTaskRequest):
    try:
        from task_entry import parse_task_from_text

        task_data = parse_task_from_text(request.text)

        if task_data is None:
            raise HTTPException(status_code=400, detail="Failed to parse task.")

        if isinstance(task_data, list):
            summaries = []
            for t in task_data:
                summaries.append(
                    f"Title: {t.get('title', '?')}\n"
                    f"Duration: {t.get('duration_estimated', '?')}\n"
                    f"Energy: {t.get('energy_required', '?')}"
                )
            return {
                "status": "parsed",
                "multi": True,
                "tasks": task_data,
                "summary": "\n\n".join(summaries),
            }

        summary = f"""Title: {task_data.get('title', '?')}
Duration: {task_data.get('duration_estimated', '?')}
Energy: {task_data.get('energy_required', '?')}
Priority: {task_data.get('priority', '?')}
Deadline: {task_data.get('deadline', 'none')}
Folder: {task_data.get('folder', '?')}
Tags: {', '.join(task_data.get('tags', []))}"""

        return {
            "status": "parsed",
            "multi": False,
            "task": task_data,
            "summary": summary,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/task-details")
def get_task_details(title: str):
    """Return key details for a specific task by title."""
    try:
        from config import TASKS, INBOX
        import frontmatter
        from reschedule import find_task_file

        print(f"DEBUG task-details: looking for '{title}'")

        filepath = find_task_file(title)

        print(f"DEBUG task-details: found {filepath}")
        if not filepath:
            raise HTTPException(status_code=404, detail=f"Task not found: {title}")

        post = frontmatter.load(filepath)
        print(
            f"DEBUG task-details: title in frontmatter = '{post.metadata.get('title')}'"
        )
        return {
            "title": post.metadata.get("title", ""),
            "scheduled_time": post.metadata.get("scheduled_time"),
            "scheduled_date": post.metadata.get("scheduled_date"),
            "duration_estimated": post.metadata.get("duration_estimated"),
            "remaining": post.metadata.get("remaining"),
            "energy_required": post.metadata.get("energy_required"),
            "status": post.metadata.get("status"),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/tasks/titles")
def get_task_titles():
    """Return task titles as a plain list for Shortcuts."""
    try:
        from config import TASKS, INBOX
        import frontmatter

        titles = []
        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            post = frontmatter.load(filepath)
            title = post.metadata.get("title", "")
            status = post.metadata.get("status", "")
            if title and status and status != "done":
                titles.append(title)

        return titles
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/tasks/current")
def get_current_tasks():
    """Return current unfinished tasks as a simple list."""
    try:
        from config import TASKS, INBOX, VAULT_PATH
        from task_entry import compute_suggested_time, compute_scheduled_end
        import frontmatter

        tasks = []

        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            post = frontmatter.load(filepath)
            status = post.metadata.get("status", "")
            title = post.metadata.get("title", "")

            # Skip files without proper task structure
            if not title or not status:
                continue

            if status not in ["done"]:
                tasks.append(
                    {
                        "id": post.metadata.get("id"),
                        "title": title,
                        "status": status,
                        "energy": post.metadata.get("energy_required", "unknown"),
                        "file": filepath.name,
                        "vault_path": str(
                            filepath.relative_to(VAULT_PATH).with_suffix("")
                        ).replace("\\", "/"),
                        "planned_date": str(post.metadata.get("planned_date", ""))
                        or None,
                        "planned_window_start": str(
                            post.metadata.get("planned_window_start", "")
                        )
                        or None,
                        "planned_window_end": str(
                            post.metadata.get("planned_window_end", "")
                        )
                        or None,
                        "duration": post.metadata.get("duration_estimated", ""),
                        "deadline": str(post.metadata.get("deadline", "")) or None,
                        "priority": post.metadata.get("priority", "medium"),
                        "progress": post.metadata.get("progress", ""),
                        "created": str(post.metadata.get("created", "")) or None,
                        "muted": bool(post.metadata.get("muted", False)),
                        "suggested_time": compute_suggested_time(post.metadata),
                        "scheduled_end": compute_scheduled_end(post.metadata),
                        # Which day a scheduled task is booked for, so the
                        # task list can keep future-dated ones out of today's
                        # Scheduled section.
                        "scheduled_date": str(post.metadata.get("scheduled_date", ""))
                        or None,
                        "scheduled_time": str(post.metadata.get("scheduled_time", ""))
                        or None,
                    }
                )

        return {"tasks": tasks, "titles": [t["title"] for t in tasks]}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class ScheduleAtSuggestedRequest(BaseModel):
    task_title: str
    # The day being viewed in the app (YYYY-MM-DD). Only used when the task
    # has no usable suggested time and a free slot has to be found; today
    # (or a past/missing date) searches from now.
    date: Optional[str] = None


@app.post("/schedule-at-suggested")
def schedule_at_suggested_endpoint(request: ScheduleAtSuggestedRequest):
    """
    Schedule a task at its own suggested start time, with no further input.
    The time comes from compute_suggested_time() (fixed start time, else
    deadline minus duration), the same value the context menu labels the
    button with. The click is the confirmation; an overlap with an existing
    calendar event is reported back as a heads-up, never blocks.

    When there is no suggested time, or it has already passed, the task goes
    into the first free slot on today (or on the viewed future date) instead.
    Deterministic Python only -- no LLM call.
    """
    try:
        import frontmatter as fm
        from datetime import datetime, timedelta
        from calendar_writer import schedule_task
        from reschedule import find_task_file
        from split_task import parse_duration_to_minutes
        from task_entry import compute_suggested_time

        filepath = find_task_file(request.task_title)
        if not filepath:
            raise HTTPException(
                status_code=404, detail=f"Task not found: {request.task_title}"
            )
        meta = fm.load(filepath).metadata
        title = meta.get("title", request.task_title)

        duration = parse_duration_to_minutes(
            str(meta.get("duration_estimated") or "")
        ) or 60

        suggested = compute_suggested_time(meta)
        start = datetime.fromisoformat(suggested) if suggested else None

        if start is None or start < datetime.now():
            # No usable suggested time: take the first free slot instead.
            from calendar_writer import find_best_slot

            slot = find_best_slot(duration, request.date)
            if not slot:
                where = f"on {request.date}" if request.date else "today"
                return {
                    "status": "no_slot",
                    "message": f"No free slot found {where} for this task.",
                }
            slot_start = datetime.fromisoformat(slot["start_iso"])
            return schedule_task(
                task_title=title,
                duration_minutes=duration,
                preferred_start=slot_start.strftime("%H:%M"),
                preferred_date=slot_start.strftime("%Y-%m-%d"),
            )

        result = schedule_task(
            task_title=title,
            duration_minutes=duration,
            preferred_start=start.strftime("%H:%M"),
            preferred_date=start.strftime("%Y-%m-%d"),
        )

        # Heads-up only: schedule_task books the exact time without
        # checking the calendar, so say so if something is already there.
        if isinstance(result, dict) and result.get("status", "").startswith(
            "scheduled"
        ):
            try:
                from calendar_reader import get_all_events, parse_event_time

                end = start + timedelta(minutes=duration)
                local = start.astimezone()
                events = get_all_events(
                    time_min=local - timedelta(hours=12),
                    time_max=local + timedelta(minutes=duration) + timedelta(hours=12),
                )
                overlaps = []
                for e in events:
                    if e.get("all_day") or e.get("id") == result.get("event_id"):
                        continue
                    e_start = parse_event_time(e["start"]).replace(tzinfo=None)
                    e_end = parse_event_time(e["end"]).replace(tzinfo=None)
                    if e_start < end and e_end > start:
                        overlaps.append(e.get("title", "Untitled"))
                if overlaps:
                    result["overlaps"] = overlaps
            except Exception as overlap_err:
                print(f"Overlap check skipped: {overlap_err}")

        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/schedule-task")
def schedule_task_endpoint(request: ScheduleTaskRequest):
    """Find a slot and schedule a task on Google Calendar."""
    try:
        from calendar_writer import schedule_task

        result = schedule_task(
            task_title=request.task_title,
            duration_minutes=request.duration_minutes,
            preferred_start=request.preferred_start,
            preferred_date=request.preferred_date,  # NEW
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/unschedule-task")
def unschedule_task_endpoint(request: UnscheduleTaskRequest):
    """Remove calendar event and return task to unscheduled pool."""
    try:
        from reschedule import unschedule_task

        message = unschedule_task(request.task_title)
        return {"status": "unscheduled", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/plan-task")
def plan_task_endpoint(request: PlanTaskRequest):
    try:
        from reschedule import plan_task, plan_task_window
        from date_parser import parse_natural_date, parse_date_window

        # This used to have its own inline "today/tomorrow/weekday-name"
        # parser (a third, independent copy of the same logic retry_later
        # and date_parser already had), which fell back to saving the raw
        # unparsed string as parsed_date when nothing matched -- the same
        # "Invalid Date" bug fixed in retry_later. Reuse the shared
        # deterministic parser instead, which refuses unparseable input
        # rather than passing it through.
        raw = request.planned_date.strip()

        # Try reading it as a range ("between wed and fri", "mon-fri",
        # "sometime this week") before falling back to a single date --
        # one "Plan for Day" prompt handles both, same pattern used
        # elsewhere (handleResumeTime splits on whether a time was typed).
        window = parse_date_window(raw)
        if window:
            start_date, end_date = window
            message = plan_task_window(
                task_title=request.task_title, start_date=start_date, end_date=end_date
            )
            return {
                "status": "planned_window",
                "message": message,
                "date": start_date,
                "window_start": start_date,
                "window_end": end_date,
            }

        parsed = parse_natural_date(raw)
        if parsed is None:
            raise ValueError(
                f'Couldn\'t read "{raw}" as a date or range. Try: today, '
                f"tomorrow, friday, 2026-10-20, between wed and fri, or "
                f"sometime this week."
            )
        # plan_task() is date-only (assigns a day without scheduling a
        # specific time) -- drop any time component parse_natural_date
        # may have read (e.g. "friday 3pm").
        parsed_date = parsed.split("T")[0]

        message = plan_task(task_title=request.task_title, planned_date=parsed_date)
        return {"status": "planned", "message": message, "date": parsed_date}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/queue-next")
def queue_next():
    """
    Find the end of the current contiguous block of scheduled tasks
    and suggest a start time for the next task.
    """
    try:
        from config import TASKS, INBOX
        import frontmatter
        from datetime import datetime, timedelta
        import re

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")

        # Collect all scheduled tasks today
        scheduled = []

        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            post = frontmatter.load(filepath)
            status = post.metadata.get("status", "")
            title = post.metadata.get("title", "")
            scheduled_time = post.metadata.get("scheduled_time")
            scheduled_date = post.metadata.get("scheduled_date", today_str)
            duration = post.metadata.get("duration_estimated", "")

            if (
                status != "scheduled"
                or not scheduled_time
                or scheduled_date != today_str
            ):
                continue

            try:
                try:
                    start_dt = datetime.strptime(
                        f"{scheduled_date} {scheduled_time}", "%Y-%m-%d %I:%M %p"
                    )
                except ValueError:
                    start_dt = datetime.strptime(
                        f"{scheduled_date} {scheduled_time}", "%Y-%m-%d %H:%M"
                    )
            except Exception:
                continue

            # Parse duration to minutes
            duration = post.metadata.get("scheduled_duration") or post.metadata.get(
                "duration_estimated", ""
            )
            total_minutes = 0
            hr_match = re.search(r"([\d.]+)\s*hr", duration)
            min_match = re.search(r"(\d+)\s*min", duration)
            if hr_match:
                total_minutes += int(float(hr_match.group(1)) * 60)
            if min_match:
                total_minutes += int(min_match.group(1))

            end_dt = start_dt + timedelta(minutes=total_minutes)
            scheduled.append((start_dt, end_dt, title))

        # Sort by start time
        scheduled.sort(key=lambda x: x[0])

        # Find contiguous block from now
        # Start from now, walk forward through tasks
        GAP_THRESHOLD = timedelta(minutes=15)
        block_end = now

        for start_dt, end_dt, title in scheduled:
            if start_dt > block_end + GAP_THRESHOLD:
                break  # gap too large, stop here
            if end_dt > block_end:
                block_end = end_dt

        return {
            "block_end": block_end.strftime("%I:%M %p"),
            "block_end_iso": block_end.strftime("%Y-%m-%dT%H:%M:%S"),
            "suggested_next_start": (block_end + timedelta(minutes=10)).strftime(
                "%H:%M"
            ),
            "suggested_next_start_iso": (block_end + timedelta(minutes=10)).strftime(
                "%Y-%m-%dT%H:%M:%S"
            ),
            "no_tasks": len(scheduled) == 0,
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/complete-task")
def complete_task_endpoint(request: CompleteTaskRequest):
    """Mark a task as complete."""
    from reschedule import TaskNotFound, complete_task

    try:
        message = complete_task(
            task_title=request.task_title,
            actual_duration=request.actual_duration,
            actual_completion_time=request.actual_completion_time,
            energy=request.energy,
            notes=request.notes,
        )
        return {"status": "done", "message": message}
    except TaskNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# --- Done and Undo by ID (quick_done.py), for the iPhone widget ---


def _quick(action, *args):
    from quick_done import CannotUndo, TaskNotFound

    try:
        return action(*args)
    except TaskNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except CannotUndo as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tasks/{task_id}/done")
def finish_task_endpoint(task_id: str):
    """Finish exactly this task. Safe to repeat. Returns an undo_id."""
    from quick_done import finish_task

    return _quick(finish_task, task_id)


@app.post("/habits/{habit_id}/done")
def finish_habit_endpoint(habit_id: str, date_str: Optional[str] = None):
    """Set a habit to done. Safe to repeat. Returns an undo_id."""
    from quick_done import finish_habit

    return _quick(finish_habit, habit_id, date_str)


@app.get("/widget")
def widget_endpoint():
    """What the iPhone widget shows: now, next, today, any time, habits."""
    try:
        from widget_data import widget_data

        return widget_data()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/tasks/{task_id}/start")
def start_task_endpoint(task_id: str, minutes: Optional[int] = None):
    """Start this task now, pausing whatever is running. Returns an undo_id."""
    from quick_start import start_task

    return _quick(start_task, task_id, minutes)


@app.post("/tasks/{task_id}/break")
def take_break_endpoint(
    task_id: str, left: Optional[int] = None, minutes: Optional[int] = None
):
    """Pause this task and take a break. Again with `left`: correct the time left."""
    from quick_start import take_break

    return _quick(take_break, task_id, left, minutes)


@app.post("/tasks/{task_id}/stop")
def stop_task_endpoint(task_id: str):
    """Stop for today, with the place saved. Returns an undo_id."""
    from quick_start import stop_task

    return _quick(stop_task, task_id)


@app.post("/tasks/{task_id}/more")
def add_time_endpoint(task_id: str, minutes: int):
    """More minutes for the running task, or for its break."""
    from quick_start import add_time

    return _quick(add_time, task_id, minutes)


@app.post("/undo-done/{undo_id}")
def undo_done_endpoint(undo_id: str):
    """Reverse the last Done, Start, Break, Stop or More, for up to an hour."""
    from quick_done import undo

    return _quick(undo, undo_id)


@app.post("/stopping-now")
def stopping_now_endpoint(request: StoppingNowRequest):
    """Stopping on a task but need more time."""
    try:
        message = stopping_now(
            task_title=request.task_title,
            progress=request.progress,
            remaining=request.remaining,
            continuation_note=request.continuation_note,
            energy=request.energy,
        )
        return {"status": "saved", "message": message}
    except TaskNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/extend-task")
def extend_task_endpoint(request: ExtendTaskRequest):
    """Extend a task that's currently in progress."""
    try:
        from reschedule import extend_task

        message = extend_task(
            task_title=request.task_title,
            additional_minutes=request.additional_minutes,
            energy=request.energy,
        )
        return {"status": "extended", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/delete-task")
def delete_task_endpoint(request: DeleteTaskRequest):
    """Delete a task file and its calendar event if one exists."""
    try:
        from reschedule import find_task_file
        import frontmatter

        filepath = find_task_file(request.task_title)

        if not filepath:
            raise HTTPException(
                status_code=404, detail=f"Task not found: {request.task_title}"
            )

        post = frontmatter.load(filepath)

        # Delete calendar event if exists
        event_id = post.metadata.get("calendar_event_id")
        if event_id:
            from calendar_writer import delete_calendar_event

            delete_calendar_event(event_id)

        # Delete the file
        filepath.unlink()

        return {"status": "deleted", "message": f"'{request.task_title}' deleted."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/retry")
def retry_endpoint(request: RetryRequest):
    """Didn't start — set a retry time."""
    try:
        message = retry_later(
            task_title=request.task_title,
            retry_time=request.retry_time,
            retry_note=request.retry_note,
            energy=request.energy,
        )
        return {"status": "retry set", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class DailyNudgeRequest(BaseModel):
    enabled: bool
    time: Optional[str] = "08:30"  # 24-hour HH:MM


@app.get("/daily-nudge")
def daily_nudge_status_endpoint():
    """Whether the daily "plan your day" calendar event is on, and when."""
    try:
        from calendar_writer import daily_nudge_status

        return daily_nudge_status()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/daily-nudge")
def daily_nudge_endpoint(request: DailyNudgeRequest):
    """Turn the daily nudge on (at `time`) or off. Safe to call repeatedly."""
    try:
        from calendar_writer import set_daily_nudge, clear_daily_nudge

        if request.enabled:
            result = set_daily_nudge(request.time or "08:30")
            if result.get("status") == "error":
                raise HTTPException(status_code=400, detail=result["message"])
            return result
        return clear_daily_nudge()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class SnoozeNudgeRequest(BaseModel):
    # Exactly one of these: push the next nudge back by N minutes, or move
    # it to a clock time ("HH:MM", 24-hour) on the day it was due.
    minutes: Optional[int] = None
    time: Optional[str] = None


@app.post("/daily-nudge/snooze")
def snooze_daily_nudge_endpoint(request: SnoozeNudgeRequest):
    """Move only the next daily nudge, leaving the daily schedule alone."""
    try:
        from calendar_writer import snooze_daily_nudge

        result = snooze_daily_nudge(request.minutes, request.time)
        if result.get("status") == "error":
            raise HTTPException(status_code=400, detail=result["message"])
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/next-up")
def next_up_endpoint(limit: int = 3):
    """
    What's coming next, for the iPhone "Up Next" Shortcut: the next scheduled
    tasks (soonest first) with a suggested alarm time -- the start minus the
    task's own longest reminder lead -- plus any block running right now and
    how many tasks are planned for today but not scheduled yet. Blocks that
    already started are listed under "running", never "next", so every
    alarm_at in "next" is still in the future. Plain Python, no LLM.
    """
    try:
        from datetime import datetime, timedelta
        from config import TASKS, INBOX
        from calendar_writer import reminder_minutes
        from task_entry import compute_scheduled_start, compute_scheduled_end
        import frontmatter

        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        upcoming = []
        running = []
        planned_unscheduled = []

        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            meta = frontmatter.load(filepath).metadata
            title = meta.get("title")
            status = meta.get("status", "")
            if not title or status == "done":
                continue

            start = compute_scheduled_start(meta)
            if start is not None:
                # Skip blocks that ended already; keep one in progress.
                end_iso = compute_scheduled_end(meta)
                if end_iso and datetime.fromisoformat(end_iso) < now:
                    continue
                if start <= now:
                    running.append({"title": title, "ends": end_iso})
                    continue
                lead = reminder_minutes(
                    meta.get("energy_required", ""),
                    fixed=bool(meta.get("parsed_datetime")),
                )[0]
                upcoming.append(
                    {
                        "title": title,
                        "start": start.strftime("%Y-%m-%dT%H:%M"),
                        "minutes_until": int((start - now).total_seconds() // 60),
                        "alarm_at": (start - timedelta(minutes=lead)).strftime(
                            "%Y-%m-%dT%H:%M"
                        ),
                        "energy": meta.get("energy_required", ""),
                    }
                )
            elif status != "scheduled" and str(meta.get("planned_date") or "")[:10] == today:
                planned_unscheduled.append(title)

        upcoming.sort(key=lambda t: t["start"])
        return {
            "next": upcoming[: max(limit, 1)],
            "running": running,
            "planned_unscheduled_today": {
                "count": len(planned_unscheduled),
                "titles": planned_unscheduled[:5],
            },
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/panic-status")
def panic_status_endpoint():
    """Whether the last panic can still be undone, and how many tasks it holds."""
    try:
        from reschedule import panic_undo_status

        return panic_undo_status()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/undo-panic")
def undo_panic_endpoint():
    """Put back the tasks the last panic reset (until the next 3am)."""
    try:
        from reschedule import undo_panic

        return undo_panic()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/panic")
def panic_endpoint(request: PanicRequest):
    """Panic button — reset everything without judgment."""
    try:
        message = panic_button(request.reason)
        return {"status": "reset", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/find-slot")
def find_slot_endpoint(request: FindSlotRequest):
    """Find the best available slot for a given duration."""
    try:
        from calendar_writer import find_best_slot

        slot = find_best_slot(request.duration_minutes, request.date)
        if not slot:
            return {
                "status": "no_slot",
                "message": f"No available slot found {'on ' + request.date if request.date else 'today'}",
            }
        return {
            "status": "found",
            "start": slot["start"],
            "end": slot["end"],
            "start_iso": slot["start_iso"],
            "end_iso": slot["end_iso"],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/whats-coming")
def whats_coming(scope: str = "today_remaining", start: str = None, end: str = None):
    try:
        from calendar_reader import get_all_events, parse_event_time
        from config import TASKS, INBOX, VAULT_PATH
        import frontmatter
        import json
        from datetime import datetime, timedelta, timezone

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")

        # --- Define time window ---
        if start and end:
            # Explicit range requested (e.g. the calendar grid's actual
            # visible Week/Month range) — bypasses the named-scope logic
            # below entirely, since a scope can't express arbitrary ranges.
            window_start = datetime.fromisoformat(f"{start}T00:00:00")
            window_end = datetime.fromisoformat(f"{end}T23:59:59")
            days_ahead = max((window_end - now).days + 1, 1)
        elif scope == "full_today":
            window_start = datetime.fromisoformat(f"{today_str}T00:00:00")
            window_end = datetime.fromisoformat(f"{today_str}T23:59:59")
            days_ahead = 1
        elif scope == "two_days":
            window_start = now
            window_end = datetime.fromisoformat(f"{tomorrow_str}T23:59:59")
            days_ahead = 2
        elif scope == "full_two_days":
            window_start = datetime.fromisoformat(f"{today_str}T00:00:00")
            window_end = datetime.fromisoformat(f"{tomorrow_str}T23:59:59")
            days_ahead = 2
        else:
            window_start = now
            window_end = datetime.fromisoformat(f"{today_str}T23:59:59")
            days_ahead = 1

            # --- Fetch calendar events ---
        # For an explicit range, or the "full_*" named scopes (used by the
        # calendar grid), look back to the start of the window so events
        # truncated earlier today (e.g. completed tasks) still show up
        # instead of aging out of Google's own timeMin filter the instant
        # they end.
        calendar_time_min = None
        calendar_time_max = None
        if start and end:
            calendar_time_min = window_start.astimezone(timezone.utc)
            calendar_time_max = window_end.astimezone(timezone.utc)
        elif scope in ("full_today", "full_two_days"):
            calendar_time_min = window_start.astimezone(timezone.utc)

        calendar_warnings = []
        raw_events = get_all_events(
            days_ahead=days_ahead,
            time_min=calendar_time_min,
            time_max=calendar_time_max,
            warnings=calendar_warnings,
        )

        # A completed task's calendar remnant (truncated on completion) is
        # indistinguishable from a real appointment once the task itself
        # moves to done/ — cross-reference the Completed Task Preservation
        # Log by title + date so the frontend can style it differently.
        completed_lookup = set()
        completed_log_path = VAULT_PATH / "system" / "completed_log.json"
        if completed_log_path.exists():
            try:
                with open(completed_log_path, "r", encoding="utf-8") as f:
                    completed_entries = json.load(f)
                for entry in completed_entries:
                    c_title = str(entry.get("title", "")).strip().lower()
                    c_date = str(entry.get("completed", "")).strip()
                    if c_title and c_date:
                        completed_lookup.add((c_title, c_date))
            except (json.JSONDecodeError, OSError):
                pass

        items = []

        for e in raw_events:
            if e["all_day"]:
                continue
            try:
                start_dt = parse_event_time(e["start"]).replace(tzinfo=None)
                end_dt = parse_event_time(e["end"]).replace(tzinfo=None)
            except Exception:
                continue
            if start_dt < window_start or start_dt > window_end:
                continue
            is_completed = (
                e["title"].strip().lower(),
                start_dt.strftime("%Y-%m-%d"),
            ) in completed_lookup

            items.append(
                {
                    "type": "calendar",
                    "title": e["title"],
                    "calendar": e["calendar"],
                    "start_dt": start_dt,
                    "start": start_dt.strftime("%I:%M %p"),
                    "end": end_dt.strftime("%I:%M %p"),
                    "date": start_dt.strftime("%Y-%m-%d"),
                    "status": None,
                    "energy": None,
                    "overdue": False,
                    "completed": is_completed,
                }
            )

        # --- Fetch scheduled tasks ---
        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            try:
                post = frontmatter.load(filepath)
            except Exception as load_err:
                # A file caught mid-write (or malformed) shouldn't take the
                # whole calendar down -- skip it for this request.
                print(f"whats-coming: skipping unreadable {filepath}: {load_err}")
                continue
            title = post.metadata.get("title", "")
            status = post.metadata.get("status", "")
            scheduled_time = post.metadata.get("scheduled_time")
            scheduled_date = post.metadata.get("scheduled_date")

            if (
                not title
                or status not in ["scheduled", "in-progress"]
                or not scheduled_time
            ):
                continue

            date_str = scheduled_date if scheduled_date else today_str

            try:
                try:
                    task_dt = datetime.strptime(
                        f"{date_str} {scheduled_time}", "%Y-%m-%d %I:%M %p"
                    )
                except ValueError:
                    task_dt = datetime.strptime(
                        f"{date_str} {scheduled_time}", "%Y-%m-%d %H:%M"
                    )
            except Exception:
                continue

            # Calculate end time based on duration
            import re

            total_minutes = 0
            dur = post.metadata.get("scheduled_duration") or post.metadata.get(
                "duration_estimated", ""
            )
            hr_match = re.search(r"([\d.]+)\s*hr", str(dur))
            min_match = re.search(r"(\d+)\s*min", str(dur))
            if hr_match:
                total_minutes += int(float(hr_match.group(1)) * 60)
            if min_match:
                total_minutes += int(min_match.group(1))
            if total_minutes == 0:
                total_minutes = 60

            task_end_dt = task_dt + timedelta(minutes=total_minutes)
            overdue = task_end_dt < now

            if scope == "today_remaining":
                if task_dt > window_end:
                    continue
            else:
                if task_dt < window_start or task_dt > window_end:
                    continue

            duration = post.metadata.get("scheduled_duration") or post.metadata.get(
                "duration_estimated", ""
            )
            energy = post.metadata.get("energy_required", "unknown")

            items.append(
                {
                    "type": "task",
                    "id": post.metadata.get("id"),
                    "title": title,
                    "calendar": None,
                    "start_dt": task_dt,
                    "start": task_dt.strftime("%I:%M %p"),
                    "end": None,
                    "date": date_str,
                    "status": status,
                    "energy": energy,
                    "duration": duration,
                    "overdue": overdue,
                }
            )

        # --- Fetch planned tasks ---
        planned_items = []

        # Every date the requested window actually spans, derived from
        # window_start/window_end directly rather than a hardcoded scope
        # check — so this stays correct for any scope, and for an explicit
        # Week/Month range too.
        relevant_dates = set()
        d = window_start.date()
        end_date = window_end.date()
        while d <= end_date:
            relevant_dates.add(d.strftime("%Y-%m-%d"))
            d += timedelta(days=1)

        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            try:
                post = frontmatter.load(filepath)
            except Exception as load_err:
                print(f"whats-coming: skipping unreadable {filepath}: {load_err}")
                continue
            p_title = post.metadata.get("title", "")
            p_status = post.metadata.get("status", "")
            p_date = post.metadata.get("planned_date")
            if p_date:
                p_date = str(p_date).strip()

            if not p_title or not p_date or p_status in ["done", "scheduled"]:
                continue
            if p_date not in relevant_dates:
                continue

            planned_items.append(
                {
                    "type": "planned",
                    "id": post.metadata.get("id"),
                    "title": p_title,
                    "date": p_date,
                    "energy": post.metadata.get("energy_required", "unknown"),
                    "duration": post.metadata.get("duration_estimated", ""),
                }
            )

        # --- Sort: overdue tasks first, then chronological ---
        items.sort(key=lambda x: (not x["overdue"], x["start_dt"]))

        # --- Strip start_dt (not JSON serializable) ---
        for item in items:
            del item["start_dt"]

        # --- Build plain text summary ---
        if not items and not planned_items:
            summary = "Nothing scheduled for this window. Free time."
        else:
            lines = []
            current_date = None
            showed_overdue_header = False

            for item in items:
                if item["overdue"] and not showed_overdue_header:
                    lines.append("⚠️ Overdue")
                    showed_overdue_header = True
                elif (
                    not item["overdue"]
                    and showed_overdue_header
                    and current_date is None
                ):
                    lines.append("")

                if (
                    scope == "two_days"
                    and not item["overdue"]
                    and item["date"] != current_date
                ):
                    current_date = item["date"]
                    label = "Today" if current_date == today_str else "Tomorrow"
                    lines.append(f"\n── {label} ──")

                if item["type"] == "calendar":
                    lines.append(
                        f"📅 {item['start']} {item['title']} ({item['calendar']})"
                    )
                else:
                    duration_str = (
                        f" · {item['duration']}" if item.get("duration") else ""
                    )
                    energy_str = f" [{item['energy']}]" if item.get("energy") else ""
                    overdue_flag = " ⚠️" if item["overdue"] else ""
                    lines.append(
                        f"✅ {item['start']} {item['title']}{duration_str}{energy_str}{overdue_flag}"
                    )

            # --- Render planned tasks ---
            if planned_items:
                if scope == "two_days":
                    for date in [today_str, tomorrow_str]:
                        day_planned = [p for p in planned_items if p["date"] == date]
                        if day_planned:
                            label = "Today" if date == today_str else "Tomorrow"
                            lines.append(f"\n📋 Planned — {label}")
                            for p in day_planned:
                                duration_str = (
                                    f" · {p['duration']}" if p.get("duration") else ""
                                )
                                energy_str = (
                                    f" [{p['energy']}]" if p.get("energy") else ""
                                )
                                lines.append(
                                    f"  📋 {p['title']}{duration_str}{energy_str}"
                                )
                else:
                    lines.append("\n📋 Planned (no time set)")
                    for p in planned_items:
                        duration_str = (
                            f" · {p['duration']}" if p.get("duration") else ""
                        )
                        energy_str = f" [{p['energy']}]" if p.get("energy") else ""
                        lines.append(f"  📋 {p['title']}{duration_str}{energy_str}")

            summary = "\n".join(lines).strip()

        # Say so if the cloud's nightly backup has quietly stopped working
        from cloud.backup import warning as backup_warning

        if backup_warning():
            calendar_warnings.append(backup_warning())

        # The What's Coming Shortcut only shows the summary, so say it there too
        if calendar_warnings:
            summary = "\n".join(f"⚠️ {w}" for w in calendar_warnings) + "\n\n" + summary

        return {
            "scope": scope,
            "warnings": calendar_warnings,
            "generated_at": now.strftime("%Y-%m-%d %H:%M"),
            "count": len(items) + len(planned_items),
            "summary": summary,
            "items": items,
            "planned_items": planned_items,
        }

    except Exception as e:
        import traceback

        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


# checkin and system observations/complaints


@app.post("/checkin")
def checkin_endpoint(request: CheckinRequest):
    """Log what you're currently doing."""
    try:
        filepath = create_checkin(
            doing=request.doing,
            energy=request.energy,
            slots_remaining=request.slots_remaining,
            mood=request.mood,
            notes=request.notes,
        )
        return {"status": "logged", "file": str(filepath)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/note")
def note_endpoint(request: NoteRequest):
    """Log a note to observations or complaints."""
    try:
        from config import OBSERVATIONS, COMPLAINTS
        from datetime import datetime

        today = datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = f"\n## {today}\n{request.note}\n"

        if request.type == "complaint":
            filepath = COMPLAINTS
        elif request.type == "idea":
            from config import IDEAS

            filepath = IDEAS
        else:
            filepath = OBSERVATIONS

        with open(filepath, "a", encoding="utf-8") as f:
            f.write(entry)

        return {"status": "logged", "type": request.type}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# - refinement -
@app.post("/propose-refinements")
def propose_refinements_endpoint():
    """Propose refinements to core_instructions.md based on observations and complaints."""
    try:
        from refine import propose_refinements

        message = propose_refinements()
        return {"status": "proposed", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/apply-refinements")
def apply_refinements_endpoint():
    """Apply approved changes from pending_changes.md to core_instructions.md."""
    try:
        from refine import apply_refinements

        message = apply_refinements()
        return {"status": "applied", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/reinitialize")
def reinitialize_endpoint():
    """Rebuild core_instructions.md from scratch."""
    try:
        from refine import reinitialize_core

        message = reinitialize_core()
        return {"status": "reinitialized", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/consolidate-ideas")
def consolidate_ideas_endpoint():
    """Consolidate ideas.md into a structured roadmap.md."""
    try:
        from refine import consolidate_ideas

        message = consolidate_ideas()
        return {"status": "consolidated", "message": message}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/brackets")
def get_brackets_endpoint(include_people: bool = False):
    """
    Return all active brackets.
    Other people's brackets are only included with ?include_people=true.
    """
    try:
        from bracket_manager import get_brackets

        return {"brackets": get_brackets(include_people=include_people)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/people")
def get_people_endpoint():
    """Return the distinct people named on brackets."""
    try:
        from bracket_manager import get_people

        return {"people": get_people()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/baskets/current")
def get_current_basket_endpoint():
    """Return the currently active basket bracket's pool, if any."""
    try:
        from bracket_manager import get_current_basket_id, get_basket_pool

        basket_id = get_current_basket_id()
        if not basket_id:
            return {"status": "none"}
        return get_basket_pool(basket_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/brackets")
def create_bracket_endpoint(request: CreateBracketRequest):
    """Create a new bracket."""
    try:
        from bracket_manager import create_bracket

        bracket = create_bracket(
            name=request.name,
            bracket_type=request.type,
            color=request.color,
            start_time=request.start_time,
            end_time=request.end_time,
            days=request.days,
            description=request.description,
            reflections=request.reflections,
            specific_date=request.specific_date,
            mode=request.mode,
            person=request.person,
            notify=request.notify,
        )
        return {"status": "created", "bracket": bracket}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/brackets/{bracket_id}")
def update_bracket_endpoint(bracket_id: str, request: UpdateBracketRequest):
    """Update an existing bracket."""
    try:
        from bracket_manager import update_bracket

        updates = {k: v for k, v in request.dict().items() if v is not None}
        bracket = update_bracket(bracket_id, updates)
        if not bracket:
            raise HTTPException(status_code=404, detail="Bracket not found")
        return {"status": "updated", "bracket": bracket}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/brackets/{bracket_id}")
def delete_bracket_endpoint(bracket_id: str):
    """Delete a bracket."""
    try:
        from bracket_manager import delete_bracket

        success = delete_bracket(bracket_id)
        if not success:
            raise HTTPException(status_code=404, detail="Bracket not found")
        return {"status": "deleted"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/brackets/date/{date_str}")
def get_brackets_for_date_endpoint(date_str: str, include_people: bool = False):
    """
    Return brackets that apply to a specific date.
    Other people's brackets are only included with ?include_people=true.
    """
    try:
        from bracket_manager import get_brackets_for_date

        return {
            "brackets": get_brackets_for_date(date_str, include_people=include_people)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/baskets/{bracket_id}/pool")
def get_basket_pool_endpoint(bracket_id: str):
    """Get the pool of habits and tasks matching a basket bracket."""
    try:
        from bracket_manager import get_basket_pool

        result = get_basket_pool(bracket_id)
        if result.get("status") == "error":
            raise HTTPException(status_code=404, detail=result["message"])
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/baskets/{bracket_id}/exclude-task")
def exclude_from_basket_endpoint(bracket_id: str, request: ExcludeFromBasketRequest):
    """Remove a task from a specific basket's pool going forward."""
    try:
        from reschedule import find_task_by_id
        import frontmatter

        filepath = find_task_by_id(request.task_id)
        if not filepath:
            raise HTTPException(status_code=404, detail="Task not found")

        post = frontmatter.load(filepath)
        excluded = post.metadata.get("excluded_baskets") or []
        if bracket_id not in excluded:
            excluded.append(bracket_id)
        post.metadata["excluded_baskets"] = excluded

        with open(filepath, "w", encoding="utf-8") as f:
            f.write(frontmatter.dumps(post))

        return {"status": "excluded"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/generate-schedule")
def generate_schedule_endpoint(request: GenerateScheduleRequest):
    """Generate a proposed schedule using LLM."""
    try:
        from generate_schedule import generate_schedule

        result = generate_schedule(
            scope=request.scope,
            energy=request.energy,
            context=request.context,
            target_date=request.target_date,
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/suggest-brackets")
def suggest_brackets_endpoint(request: SuggestBracketsRequest):
    """Propose one-off brackets for a given date based on calendar, tasks, and context."""
    try:
        from suggest_brackets import suggest_brackets_today

        result = suggest_brackets_today(
            context=request.context, target_date=request.target_date
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/habits")
def create_habit_endpoint(request: CreateHabitRequest):
    """Create a new habit."""
    try:
        from habit_manager import create_habit

        habit = create_habit(request.title, request.period)
        return {"status": "created", "habit": habit}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/habits/today")
def get_habits_today(date_str: Optional[str] = None):
    """Return all active habits with today's completion status, current period, and badge count."""
    try:
        from habit_manager import (
            get_habits,
            get_today_status,
            get_current_period,
            get_badge_count,
        )

        habits = get_habits()
        status = get_today_status(date_str)
        for h in habits:
            h["done"] = status.get(h["id"], False)
        return {
            "habits": habits,
            "current_period": get_current_period(),
            "badge_count": get_badge_count(date_str),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/habits/toggle")
def toggle_habit_endpoint(request: ToggleHabitRequest):
    """Toggle a habit's completion status for today (or a given date)."""
    try:
        from habit_manager import toggle_habit

        new_status = toggle_habit(request.habit_id, request.date_str)
        return {"status": "toggled", "done": new_status}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/check-stale-scheduled")
def check_stale_scheduled():
    """Find tasks marked scheduled with a scheduled_date in the past, or scheduled without a real calendar sync."""
    try:
        from config import TASKS, INBOX
        import frontmatter
        from datetime import datetime

        today_str = datetime.now().strftime("%Y-%m-%d")
        stale = []
        unsynced = []

        for filepath in list(TASKS.rglob("*.md")) + list(INBOX.rglob("*.md")):
            post = frontmatter.load(filepath)
            if post.metadata.get("status") != "scheduled":
                continue

            scheduled_date = str(post.metadata.get("scheduled_date", ""))
            if scheduled_date and scheduled_date < today_str:
                stale.append(
                    {
                        "title": post.metadata.get("title", ""),
                        "scheduled_date": scheduled_date,
                        "file": filepath.name,
                    }
                )

            if not post.metadata.get("calendar_event_id"):
                unsynced.append(
                    {
                        "title": post.metadata.get("title", ""),
                        "scheduled_date": scheduled_date,
                        "scheduled_time": post.metadata.get("scheduled_time", ""),
                        "file": filepath.name,
                    }
                )

        lines = []
        if stale:
            lines.append(f"⚠️ {len(stale)} stale scheduled task(s):")
            for s in stale:
                lines.append(f"  {s['title']} — scheduled_date: {s['scheduled_date']}")
        if unsynced:
            lines.append(
                f"⚠️ {len(unsynced)} task(s) scheduled but not synced to Google Calendar:"
            )
            for u in unsynced:
                lines.append(
                    f"  {u['title']} — {u['scheduled_date']} {u['scheduled_time']}"
                )
        if not lines:
            lines.append("No stale or unsynced scheduled tasks found.")

        message = "\n".join(lines)

        return {
            "status": "ok",
            "stale": stale,
            "unsynced": unsynced,
            "message": message,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/split-task")
def split_task_endpoint(request: SplitTaskRequest):
    """Split a task into two linked chunks."""
    try:
        from split_task import split_task

        result = split_task(request.task_id, request.first_chunk_minutes)
        if result["status"] == "error":
            raise HTTPException(status_code=400, detail=result["message"])
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/set-deadline")
def set_deadline_endpoint(request: SetDeadlineRequest):
    """
    Change or remove a task's deadline.

    Accepts natural language ("today", "yesterday", "friday 5pm", "oct 12")
    as well as YYYY-MM-DD / YYYY-MM-DDTHH:MM. The text is always resolved to
    a real date before it is written -- if it can't be understood, nothing
    is saved and status "unparsed" is returned, so the literal words can
    never end up in a task file.
    """
    try:
        from reschedule import find_task_file, update_task_file
        from date_parser import parse_natural_date

        filepath = find_task_file(request.task_title)
        if not filepath:
            raise HTTPException(
                status_code=404, detail=f"Task not found: {request.task_title}"
            )

        text = (request.deadline or "").strip()
        if not text:
            update_task_file(filepath, {"deadline": None})
            return {"status": "updated", "deadline": None}

        parsed = parse_natural_date(text)
        if parsed is None:
            return {
                "status": "unparsed",
                "message": (
                    f'Couldn\'t read "{text}" as a date, so the deadline was '
                    "left unchanged. Try: today, tomorrow, friday 5pm, "
                    "oct 12, or 2026-10-12."
                ),
            }

        update_task_file(filepath, {"deadline": parsed})
        return {"status": "updated", "deadline": parsed}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/parse-date")
def parse_date_endpoint(request: ParseDateRequest):
    """
    Resolve free-text natural language ("tomorrow 9am", "friday 6pm",
    "oct 25") into a real date or date+time, with no side effects --
    unlike /set-deadline, this doesn't look up or write to any task file.
    Used by the Add Task modal's "Schedule At" box so typing a new date
    there (not just a new time) actually changes what gets scheduled,
    through the same deterministic parser as Change Deadline.
    """
    from date_parser import parse_natural_date

    text = (request.text or "").strip()
    if not text:
        return {
            "status": "unparsed",
            "message": "Enter a date and time, e.g. \"friday 6pm\" or \"tomorrow 9am\".",
        }

    parsed = parse_natural_date(text)
    if parsed is None:
        return {
            "status": "unparsed",
            "message": (
                f'Couldn\'t read "{text}" as a date/time. Try: today 6pm, '
                "tomorrow 9am, friday 5pm, oct 12 2pm, or 2026-10-12 18:00."
            ),
        }

    return {"status": "parsed", "value": parsed}


@app.post("/parse-date-window")
def parse_date_window_endpoint(request: ParseDateRequest):
    """
    Resolve free-text natural language into a date RANGE ("between wed
    and fri", "mon-fri", "sometime this week"), with no side effects --
    same shape as /parse-date above, just for planned windows instead of
    a single date. Used by the Add Task preview's per-linked-task window
    editor, which only has an in-memory not-yet-created task dict to
    update, not a real file to write through /plan-task.
    """
    from date_parser import parse_date_window

    text = (request.text or "").strip()
    if not text:
        return {
            "status": "unparsed",
            "message": 'Enter a range, e.g. "between wed and fri" or "mon-fri".',
        }

    window = parse_date_window(text)
    if window is None:
        return {
            "status": "unparsed",
            "message": (
                f'Couldn\'t read "{text}" as a range. Try: between wed and fri, '
                "monday through friday, or sometime this week."
            ),
        }

    start, end = window
    return {"status": "parsed", "start": start, "end": end}


@app.post("/unplan-task")
def unplan_task_endpoint(request: UnplanRequest):
    """Clear a task's planned_date (or planned window) without needing to pick a new day."""
    try:
        from reschedule import find_task_file, update_task_file

        filepath = find_task_file(request.task_title)
        if not filepath:
            raise HTTPException(
                status_code=404, detail=f"Task not found: {request.task_title}"
            )
        update_task_file(
            filepath,
            {
                "planned_date": None,
                "planned_window_start": None,
                "planned_window_end": None,
            },
        )
        return {"status": "unplanned"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/mute-task")
def mute_task_endpoint(request: MuteTaskRequest):
    """
    Mute a task "for now" (or unmute it). A muted task is tucked into the
    pool's collapsed Muted section and skipped by Generate Schedule, What Now
    and baskets -- see is_muted() in reschedule.py for when a mute is ignored.
    """
    try:
        from reschedule import find_task_file, update_task_file

        filepath = find_task_file(request.task_title)
        if not filepath:
            raise HTTPException(
                status_code=404, detail=f"Task not found: {request.task_title}"
            )
        update_task_file(filepath, {"muted": bool(request.muted)})
        return {"status": "muted" if request.muted else "unmuted"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=8000, reload=True)
