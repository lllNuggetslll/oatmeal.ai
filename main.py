"""Session notes + LLM summarization — API and web UI in one process."""

import sqlite3
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).parent  # anchored so the app runs from any cwd

# Explicit path, not bare load_dotenv(): the no-argument form resolves .env by
# walking up from the calling frame's directory, which silently finds nothing
# depending on how the app was launched. Must run before db/llm read the env.
load_dotenv(HERE / ".env")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from fastapi.templating import Jinja2Templates  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from starlette.requests import Request  # noqa: E402

import db  # noqa: E402
import llm  # noqa: E402

@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()  # CREATE TABLE IF NOT EXISTS — safe on every boot
    yield


app = FastAPI(title="oatmeal.ai", lifespan=lifespan)
templates = Jinja2Templates(directory=HERE / "templates")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

# Guards against a double-clicked Summarize firing two paid API calls and
# racing two summary writes for the same session. This is per-process, which
# is sound only because we run exactly one process; scaling out would need a
# row lock or an advisory lock in the database.
_summarizing: set[int] = set()
_summarizing_lock = threading.Lock()


# --- request bodies --------------------------------------------------------

class UserIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class SessionIn(BaseModel):
    user_id: int
    title: str = Field(default="Untitled session", max_length=200)


class NoteIn(BaseModel):
    text: str = Field(min_length=1)


# --- UI --------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html")


# --- users -----------------------------------------------------------------

@app.get("/api/users")
def get_users():
    return db.list_users()


@app.post("/api/users", status_code=201)
def post_user(body: UserIn):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Name cannot be blank.")
    existing = db.get_user_by_name(name)
    if existing:
        # Idempotent: re-adding a name selects the existing user rather than
        # erroring, which is what "add a user" means in a dropdown.
        return existing
    try:
        return db.create_user(name)
    except sqlite3.IntegrityError:
        raise HTTPException(409, "That user already exists.")


# --- sessions --------------------------------------------------------------

@app.get("/api/sessions")
def get_sessions(user_id: int | None = None):
    return db.list_sessions(user_id)


@app.post("/api/sessions", status_code=201)
def post_session(body: SessionIn):
    title = body.title.strip() or "Untitled session"
    try:
        return db.create_session(body.user_id, title)
    except sqlite3.IntegrityError:
        raise HTTPException(400, "No such user.")


@app.get("/api/sessions/{session_id}")
def get_session(session_id: int):
    data = db.get_session(session_id)
    if data is None:
        raise HTTPException(404, "No such session.")
    return data


@app.post("/api/sessions/{session_id}/notes", status_code=201)
def post_note(session_id: int, body: NoteIn):
    if db.get_session(session_id) is None:
        raise HTTPException(404, "No such session.")
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Note is empty.")
    if len(text) > llm.MAX_NOTE_CHARS:
        raise HTTPException(
            413,
            f"That note is {len(text):,} characters, over the "
            f"{llm.MAX_NOTE_CHARS:,} limit. Split it into smaller notes.",
        )
    return db.append_note(session_id, text)


@app.post("/api/sessions/{session_id}/summarize")
def post_summarize(session_id: int):
    data = db.get_session(session_id)
    if data is None:
        raise HTTPException(404, "No such session.")
    if not data["notes"]:
        # Rejected before the API call — an empty session would otherwise be a
        # paid request with no content in it.
        raise HTTPException(400, "Add some notes before summarizing.")

    summary = data["summary"]
    covered = summary["covers_through_seq"] if summary else 0

    # Cheapest possible saving: the summary already covers every note, so the
    # answer is on disk. Serve it and make no API call at all. This is what
    # makes repeated Summarize clicks free rather than linear in transcript size.
    if summary is not None and not data["is_stale"]:
        return data

    covered_text, _ = db.session_text(session_id, through_seq=covered)
    new_text, covers_through = db.session_text(session_id, after_seq=covered)

    # Second cheapest: there *is* new material, but not enough to be worth
    # re-reading the whole session for. Only applies once a summary exists —
    # a first summary always runs, however short the notes.
    if summary is not None and len(new_text.strip()) < llm.MIN_NEW_CHARS:
        raise HTTPException(
            409,
            f"Only {len(new_text.strip())} new characters since the last summary "
            f"(minimum {llm.MIN_NEW_CHARS}). Add more notes first.",
        )

    with _summarizing_lock:
        if session_id in _summarizing:
            raise HTTPException(409, "This session is already being summarized.")
        _summarizing.add(session_id)

    try:
        result = llm.summarize(new_text, covered_text=covered_text)
    except llm.SummarizeError as e:
        # Nothing was written: no summary row exists until we have a valid
        # response, so the notes and any prior summary are untouched.
        raise HTTPException(e.status, e.message)
    finally:
        with _summarizing_lock:
            _summarizing.discard(session_id)

    db.save_summary(
        session_id,
        covers_through,
        result["body_text"],
        result["body_json"],
        result["model"],
    )
    out = db.get_session(session_id)
    out["usage"] = result["usage"]
    return out
