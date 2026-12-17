from __future__ import annotations

import base64
import json
import os
import random
import sqlite3
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from plexapi.server import PlexServer

APP_DIR = Path(__file__).parent
DB_PATH = Path(os.getenv("DATABASE_PATH", "/app/data/trivia.db"))
PLEX_URL = os.getenv("PLEX_URL", "").rstrip("/")
PLEX_TOKEN = os.getenv("PLEX_TOKEN", "")
PLEX_MOVIE_SECTION = os.getenv("PLEX_MOVIE_SECTION", "").strip()
PLEX_PATH_PREFIX = os.getenv("PLEX_PATH_PREFIX", "")
MEDIA_PATH_PREFIX = os.getenv("MEDIA_PATH_PREFIX", "/media")

app = FastAPI(title="Plex Trivia", version="0.2.0")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
_job_lock = threading.Lock()
_cycle_lock = threading.Lock()
_job_state: dict[str, Any] = {"running": False, "message": "Idle", "processed": 0, "total": 0}


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS movies (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          plex_rating_key TEXT UNIQUE NOT NULL,
          title TEXT NOT NULL,
          year INTEGER,
          duration_ms INTEGER,
          file_path TEXT,
          thumb TEXT,
          imported_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        -- Retain old extracted frame data; new gameplay does not read or write it.
        CREATE TABLE IF NOT EXISTS frames (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
          filename TEXT NOT NULL UNIQUE,
          position_seconds REAL,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_frames_movie ON frames(movie_id);
        CREATE TABLE IF NOT EXISTS used_frames (
          frame_id INTEGER PRIMARY KEY REFERENCES frames(id) ON DELETE CASCADE,
          used_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS app_settings (
          key TEXT PRIMARY KEY,
          value INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS questions (
          id TEXT PRIMARY KEY,
          frame_id INTEGER NOT NULL REFERENCES frames(id),
          correct_movie_id INTEGER NOT NULL REFERENCES movies(id),
          choices_json TEXT NOT NULL,
          answered INTEGER DEFAULT 0,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS game_cycle (
          id INTEGER PRIMARY KEY CHECK(id=1),
          cycle_number INTEGER NOT NULL DEFAULT 1
        );
        INSERT OR IGNORE INTO game_cycle(id,cycle_number) VALUES(1,1);
        CREATE TABLE IF NOT EXISTS cycle_movies (
          cycle_number INTEGER NOT NULL,
          movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
          status TEXT NOT NULL CHECK(status IN ('reserved','attempted')),
          reserved_at TEXT,
          attempted_at TEXT DEFAULT CURRENT_TIMESTAMP,
          PRIMARY KEY(cycle_number,movie_id)
        );
        CREATE INDEX IF NOT EXISTS idx_cycle_movies_movie ON cycle_movies(movie_id);
        CREATE TABLE IF NOT EXISTS game_questions (
          id TEXT PRIMARY KEY,
          movie_id INTEGER NOT NULL REFERENCES movies(id),
          correct_title TEXT NOT NULL,
          correct_year INTEGER,
          choices_json TEXT NOT NULL,
          answered INTEGER NOT NULL DEFAULT 0,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        """)


@app.on_event("startup")
def startup() -> None:
    init_db()


class AnswerBody(BaseModel):
    question_id: str
    movie_id: int


def plex_connection() -> PlexServer:
    if not PLEX_URL or not PLEX_TOKEN or "REPLACE_WITH" in PLEX_TOKEN or "YOUR_PLEX" in PLEX_TOKEN:
        raise HTTPException(400, "Configure PLEX_URL and PLEX_TOKEN in your local environment or app settings, then restart the container.")
    try:
        return PlexServer(PLEX_URL, PLEX_TOKEN, timeout=20)
    except Exception as exc:
        raise HTTPException(502, f"Could not connect to Plex: {exc}") from exc


def mapped_media_path(path: str) -> Path:
    if PLEX_PATH_PREFIX:
        try:
            relative = Path(path).relative_to(PLEX_PATH_PREFIX)
            return Path(MEDIA_PATH_PREFIX) / relative
        except ValueError:
            pass
    return Path(path)


def update_job(**kwargs: Any) -> None:
    _job_state.update(kwargs)


def scan_library() -> None:
    with _job_lock:
        update_job(running=True, message="Connecting to Plex…", processed=0, total=0)
        try:
            plex = plex_connection()
            sections = [s for s in plex.library.sections() if s.type == "movie"]
            if not sections:
                raise RuntimeError("No Plex movie libraries were found.")
            if PLEX_MOVIE_SECTION:
                sections = [s for s in sections if str(s.key) == PLEX_MOVIE_SECTION]
                if not sections:
                    raise RuntimeError(f"Movie section {PLEX_MOVIE_SECTION} was not found.")
            movies = []
            for section in sections:
                movies.extend(section.all())
            update_job(message="Importing movie metadata…", total=len(movies))
            with db() as conn:
                for index, movie in enumerate(movies, 1):
                    file_path = None
                    try:
                        file_path = movie.media[0].parts[0].file
                    except Exception:
                        pass
                    conn.execute("""INSERT INTO movies(plex_rating_key,title,year,duration_ms,file_path,thumb)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(plex_rating_key) DO UPDATE SET
                      title=excluded.title, year=excluded.year, duration_ms=excluded.duration_ms,
                      file_path=excluded.file_path, thumb=excluded.thumb""",
                      (str(movie.ratingKey), movie.title, movie.year, movie.duration, file_path, movie.thumb))
                    if index % 50 == 0:
                        update_job(processed=index, message=f"Imported {index} of {len(movies)} movies…")
            update_job(running=False, processed=len(movies), total=len(movies), message=f"Imported {len(movies)} movies from Plex.")
        except Exception as exc:
            update_job(running=False, message=f"Scan failed: {exc}")


def claim_movie() -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Reserve one eligible movie atomically so concurrent questions stay distinct."""
    with _cycle_lock, db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Recover reservations left behind by a killed worker.
        conn.execute("DELETE FROM cycle_movies WHERE status='reserved' AND reserved_at < datetime('now','-5 minutes')")
        eligible_count = conn.execute("""SELECT COUNT(*) FROM movies
          WHERE file_path IS NOT NULL AND duration_ms >= 60000""").fetchone()[0]
        if eligible_count < 4:
            raise HTTPException(409, "At least four movies with readable paths and a known duration of 60 seconds or more are required.")

        cycle = conn.execute("SELECT cycle_number FROM game_cycle WHERE id=1").fetchone()[0]
        def next_candidate() -> sqlite3.Row | None:
            return conn.execute("""SELECT m.* FROM movies m
              WHERE m.file_path IS NOT NULL AND m.duration_ms >= 60000
                AND NOT EXISTS (SELECT 1 FROM cycle_movies c WHERE c.cycle_number=? AND c.movie_id=m.id)
              ORDER BY RANDOM() LIMIT 1""", (cycle,)).fetchone()

        movie = next_candidate()
        if movie is None:
            in_flight = conn.execute("SELECT COUNT(*) FROM cycle_movies WHERE cycle_number=? AND status='reserved'", (cycle,)).fetchone()[0]
            if in_flight:
                raise HTTPException(409, "All remaining movies in this cycle are currently being prepared. Try again in a moment.")
            cycle += 1
            conn.execute("UPDATE game_cycle SET cycle_number=? WHERE id=1", (cycle,))
            movie = next_candidate()
        if movie is None:
            raise HTTPException(409, "No eligible movies are available. Scan Plex and verify media paths and movie durations.")

        distractors = conn.execute("SELECT id,title,year FROM movies WHERE id != ? ORDER BY RANDOM() LIMIT 3", (movie["id"],)).fetchall()
        if len(distractors) < 3:
            raise HTTPException(409, "At least four imported movies are required to play multiple-choice trivia.")
        conn.execute("INSERT INTO cycle_movies(cycle_number,movie_id,status,reserved_at) VALUES(?,?,'reserved',CURRENT_TIMESTAMP)",
                     (cycle, movie["id"]))
        choices = [{"id": movie["id"], "title": movie["title"], "year": movie["year"]}]
        choices.extend(dict(row) for row in distractors)
        random.shuffle(choices)
        return dict(movie), choices, cycle


def mark_movie_attempted(cycle: int, movie_id: int) -> None:
    with db() as conn:
        conn.execute("""UPDATE cycle_movies SET status='attempted',reserved_at=NULL,attempted_at=CURRENT_TIMESTAMP
          WHERE cycle_number=? AND movie_id=?""", (cycle, movie_id))


def render_still(movie: dict[str, Any]) -> bytes:
    source = mapped_media_path(movie["file_path"])
    if not source.is_file():
        raise HTTPException(404, f"Movie file is unavailable inside the container: {source}")
    duration = (movie["duration_ms"] or 0) / 1000
    if duration < 60:
        raise HTTPException(422, "Movie duration must be at least 60 seconds to generate a still.")
    # Sample away from the start/end where titles and credits are more likely.
    position = random.uniform(max(15, duration * 0.08), max(20, duration * 0.88))
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(position),
               "-i", str(source), "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2",
               "-q:v", "3", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"]
    try:
        result = subprocess.run(command, capture_output=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "Still generation timed out while reading this movie.") from exc
    except OSError as exc:
        raise HTTPException(503, f"Could not run FFmpeg: {exc}") from exc
    if result.returncode != 0 or len(result.stdout) < 5000:
        detail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
        message = detail[-1] if detail else "FFmpeg did not produce a valid still."
        raise HTTPException(422, f"Could not generate a still for {movie['title']}: {message}")
    return result.stdout


@app.get("/")
def home() -> FileResponse:
    return FileResponse(APP_DIR / "static" / "index.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "0.2.0"}


@app.get("/api/status")
def status() -> dict[str, Any]:
    with db() as conn:
        movies = conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
        eligible = conn.execute("SELECT COUNT(*) FROM movies WHERE file_path IS NOT NULL AND duration_ms >= 60000").fetchone()[0]
        cycle = conn.execute("SELECT cycle_number FROM game_cycle WHERE id=1").fetchone()
    return {"plex_configured": bool(PLEX_URL and PLEX_TOKEN and "REPLACE_WITH" not in PLEX_TOKEN and "YOUR_PLEX" not in PLEX_TOKEN),
            "movies": movies, "eligible_movies": eligible, "cycle": cycle[0] if cycle else 1, "job": dict(_job_state)}


@app.get("/api/plex/test")
def plex_test() -> dict[str, Any]:
    plex = plex_connection()
    sections = [{"key": str(s.key), "title": s.title, "type": s.type} for s in plex.library.sections()]
    return {"server": plex.friendlyName, "sections": sections}


@app.post("/api/scan")
def start_scan(background_tasks: BackgroundTasks) -> dict[str, str]:
    if _job_state["running"]:
        raise HTTPException(409, "Another background job is already running.")
    background_tasks.add_task(scan_library)
    return {"message": "Plex library scan started."}


@app.get("/api/movies")
def list_movies(q: str = "", limit: int = 100, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(500, limit))
    with db() as conn:
        where = "WHERE title LIKE ?" if q else ""
        params: tuple[Any, ...] = (f"%{q}%",) if q else ()
        total = conn.execute(f"SELECT COUNT(*) FROM movies {where}", params).fetchone()[0]
        rows = conn.execute(f"""SELECT m.id,m.title,m.year,
          CASE WHEN m.file_path IS NOT NULL AND m.duration_ms >= 60000 THEN 1 ELSE 0 END AS playable
          FROM movies m {where} ORDER BY m.title LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
    return {"total": total, "items": [dict(row) for row in rows]}


@app.post("/api/question")
def new_question() -> dict[str, Any]:
    movie, choices, cycle = claim_movie()
    try:
        image_bytes = render_still(movie)
    except HTTPException:
        mark_movie_attempted(cycle, movie["id"])
        raise
    except Exception:
        mark_movie_attempted(cycle, movie["id"])
        raise

    question_id = uuid.uuid4().hex
    try:
        with db() as conn:
            conn.execute("""INSERT INTO game_questions(id,movie_id,correct_title,correct_year,choices_json)
              VALUES(?,?,?,?,?)""", (question_id, movie["id"], movie["title"], movie["year"], json.dumps(choices)))
            conn.execute("""UPDATE cycle_movies SET status='attempted',reserved_at=NULL,attempted_at=CURRENT_TIMESTAMP
              WHERE cycle_number=? AND movie_id=?""", (cycle, movie["id"]))
    except Exception:
        mark_movie_attempted(cycle, movie["id"])
        raise
    return {
        "question_id": question_id,
        "image": "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii"),
        "choices": [{"id": c["id"], "label": f"{c['title']}" + (f" ({c['year']})" if c["year"] else "")} for c in choices],
    }


@app.post("/api/answer")
def answer(body: AnswerBody) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("""SELECT correct_movie_id,answered,m.title,m.year
          FROM questions q JOIN movies m ON m.id=q.correct_movie_id WHERE q.id=?""", (body.question_id,)).fetchone()
        if row:
            if row["answered"]:
                raise HTTPException(409, "This question has already been answered.")
            conn.execute("UPDATE questions SET answered=1 WHERE id=?", (body.question_id,))
            title = row["title"]
            year = row["year"]
            correct_id = row["correct_movie_id"]
        else:
            row = conn.execute("SELECT movie_id,correct_title,correct_year,answered FROM game_questions WHERE id=?", (body.question_id,)).fetchone()
            if not row:
                raise HTTPException(404, "Question not found.")
            if row["answered"]:
                raise HTTPException(409, "This question has already been answered.")
            conn.execute("UPDATE game_questions SET answered=1 WHERE id=?", (body.question_id,))
            title = row["correct_title"]
            year = row["correct_year"]
            correct_id = row["movie_id"]
        return {"correct": int(body.movie_id) == correct_id,
                "correct_movie": title + (f" ({year})" if year else "")}
