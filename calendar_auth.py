import os
import threading
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from pathlib import Path

# Scopes we need
SCOPES = ['https://www.googleapis.com/auth/calendar.readonly',
          'https://www.googleapis.com/auth/calendar.events']

# Token files — one per account
PERSONAL_TOKEN = Path("token_personal.json")
SCHOOL_TOKEN = Path("token_school.json")
CREDENTIALS_FILE = Path("credentials.json")

# FastAPI runs these sync endpoints in a thread pool, and the calendar view
# fires several requests at once. Without a lock, one thread can read a token
# file while another is rewriting it (or two refresh at once).
_auth_lock = threading.Lock()


def school_calendar_enabled() -> bool:
    """
    The school calendar is on unless SCHOOL_CALENDAR is set to off (or
    false/no/0). Read on each call, but the environment is fixed when the
    server starts, so changing it needs a restart.
    """
    value = os.environ.get("SCHOOL_CALENDAR", "on").strip().lower()
    return value not in ("off", "false", "no", "0")


def get_calendar_service(token_file: Path, allow_browser: bool = True) -> object:
    """
    Authenticate and return a Google Calendar service object.
    Handles token refresh automatically.

    Credential load/refresh/save is serialized with a lock, and the token
    file is written atomically. Each call still builds its own service
    object, so none is shared between threads.

    allow_browser: if False, raise instead of opening a browser sign-in when
    there is no usable token. The sign-in waits for someone at this computer
    while holding the lock, which would freeze every other calendar request.
    """
    with _auth_lock:
        creds = None

        # Load existing token if it exists
        if token_file.exists():
            creds = Credentials.from_authorized_user_file(
                str(token_file), SCOPES
            )

        # if no valid credentials then authenticate
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
            elif not allow_browser:
                raise RuntimeError(
                    f"No usable sign-in in {token_file} "
                    "(run: python calendar_auth.py)"
                )
            else:
                flow = InstalledAppFlow.from_client_secrets_file(
                    str(CREDENTIALS_FILE), SCOPES
                )
                creds = flow.run_local_server(port=0)

            # saves token for next time (write to a temp file, then swap)
            tmp_file = token_file.with_name(token_file.name + ".tmp")
            with open(tmp_file, 'w') as f:
                f.write(creds.to_json())
            os.replace(tmp_file, token_file)

    return build('calendar', 'v3', credentials=creds)

def get_personal_service():
    """ get calendar service for personal google account """
    # Fly sets FLY_APP_NAME. Nobody can use a browser there, so a missing
    # sign-in has to be an error, not a wait that never ends.
    on_cloud = "FLY_APP_NAME" in os.environ
    return get_calendar_service(PERSONAL_TOKEN, allow_browser=not on_cloud)

def get_school_service(allow_browser: bool = False):
    """ get calendar service for school google account """
    return get_calendar_service(SCHOOL_TOKEN, allow_browser)

if __name__ == "__main__":
    print("Authenticating personal Google account...")
    personal = get_personal_service()
    print("Personal account connected.")
    
    if school_calendar_enabled():
        print("\nAuthenticating school Google account...")
        school = get_school_service(allow_browser=True)
        print("School account connected.")
    else:
        print("\nSchool calendar is off (SCHOOL_CALENDAR), skipping it.")

    print("\nDone.")
