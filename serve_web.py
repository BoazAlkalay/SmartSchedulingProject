"""
Serve the finished web app (web/dist) on port 5174.

This replaces `npm run dev` when nobody is editing the web app, e.g. on the
cloud server. It uses the same port, so the phone's Home Screen icon still
works. The API is separate: server.py on port 8000.

Build first, and again after any change to web/:
    cd web
    npm run build
"""

from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

DIST = Path(__file__).resolve().parent / "web" / "dist"


class WebApp(StaticFiles):
    """
    Static files, with the browser told to check for a new version each time.
    Without this, the phone can keep showing an old build after an update.
    Files under /assets/ have a unique name per build, so those can be kept.
    """

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if scope["path"].startswith("/assets/") and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response


if not (DIST / "index.html").is_file():
    raise SystemExit("No finished web app found. Run: cd web, then npm run build")

app = Starlette(routes=[Mount("/", app=WebApp(directory=DIST, html=True))])

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=5174)
