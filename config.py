from pathlib import Path
from zoneinfo import ZoneInfo
import os
import time

# The whole app thinks in Eastern time (calendar_writer.py books events in it
# too), but datetime.now() uses the machine's clock, and cloud servers run on
# UTC. There, "today" would turn into tomorrow at 7 or 8pm.
TIMEZONE = "America/New_York"

# tzset only exists on Linux/Mac. Windows uses its own clock setting, and a
# TZ variable would confuse it, so nothing changes there.
if hasattr(time, "tzset"):
    # Linux silently falls back to UTC if it doesn't know the zone. This line
    # raises instead, so a server missing its time zone data won't start.
    ZoneInfo(TIMEZONE)
    os.environ["TZ"] = TIMEZONE
    time.tzset()


def _find_vault() -> Path:
    """
    Where the task files live. SMARTSCHEDULER_VAULT wins if it is set (used on
    the cloud server); otherwise go by which computer this is.
    """
    setting = os.environ.get("SMARTSCHEDULER_VAULT", "").strip()
    if setting:
        path = Path(setting)
        # Stop here rather than run on a missing disk and look like an
        # empty task list.
        if not path.is_dir():
            raise ValueError(f"SMARTSCHEDULER_VAULT is not a folder: {setting}")
        return path

    try:
        username = os.getlogin()
    except OSError:  # no logged-in user, e.g. on a server
        username = "(none)"

    if username == "boaz_":  # desktop username
        return Path("C:/Obsidian Vault Location/SmartScheduler")
    if username == "boaza":  # laptop username
        return Path("C:/Obsidian Vaults/SmartScheduler")
    raise ValueError(
        f"Unknown machine: {username}. Set SMARTSCHEDULER_VAULT to the vault "
        "folder, or add the path to config.py"
    )


VAULT_PATH = _find_vault()

# System file paths
CORE_INSTRUCTIONS = VAULT_PATH / "system/core_instructions.md"
PREFERENCES = VAULT_PATH / "system/preferences.md"
CONTEXT = VAULT_PATH / "system/context.md"
OBSERVATIONS = VAULT_PATH / "system/observations.md"
COMPLAINTS = VAULT_PATH / "system/complaints.md"
SOFT_SCHEDULE = VAULT_PATH / "system/soft_schedule.md"
IDEAS = VAULT_PATH / "system/ideas.md"

# Task folders
INBOX = VAULT_PATH / "inbox"
TASKS = VAULT_PATH / "tasks"
SCHEDULED = VAULT_PATH / "scheduled"
DONE = VAULT_PATH / "done"
CHECKINS = VAULT_PATH / "checkins"

# Task sub-folders
## personal
PERSONAL = TASKS / "personal"
PROJECTS = PERSONAL / "projects"
HEALTH = PERSONAL / "health"
ERRANDS = PERSONAL / "errands"
HOUSEWORK = PERSONAL / "housework"
### D&D
DND = PERSONAL / "dnd"


# LLM Models
RUNTIME_MODEL = "claude-haiku-5-5"
REFINEMENT_MODEL = "claude-sonnet-4-6"

# Habit period boundaries (24hr HH:MM)
HABIT_PERIODS = {
    "morning": ("05:00", "12:00"),
    "afternoon": ("12:00", "17:00"),
    "evening": ("19:30", "23:00"),
}
# current gap between 5pm and 7:30pm
