from __future__ import annotations

import json
import os
import random
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from plexapi.server import PlexServer

APP_DIR = Path(__file__).parent
DB_PATH = Path(os.getenv("DATABASE_PATH", "/app/data/trivia.db"))
FRAME_DIR = Path(os.getenv("FRAME_DIR", "/app/data/frames"))
PLEX_URL = os.getenv("PLEX_URL", "").rstrip("/")
PLEX_TOKEN = os.getenv("PLEX_TOKEN", "")
PLEX_MOVIE_SECTION = os.getenv("PLEX_MOVIE_SECTION", "").strip()
PLEX_PATH_PREFIX = os.getenv("PLEX_PATH_PREFIX", "")
MEDIA_PATH_PREFIX = os.getenv("MEDIA_PATH_PREFIX", "/media")
DEFAULT_SETTINGS = {
    "frames_per_movie": max(1, min(10, int(os.getenv("FRAMES_PER_MOVIE", "3")))),
    "auto_extract_threshold": max(1, min(100, int(os.getenv("AUTO_EXTRACT_THRESHOLD", "5")))),
    "auto_extract_limit": max(1, min(200, int(os.getenv("AUTO_EXTRACT_LIMIT", "25")))),
    "auto_extract_cooldown_seconds": max(60, int(os.getenv("AUTO_EXTRACT_COOLDOWN_SECONDS", "600"))),
}

# /app/data is commonly a mounted volume, which can hide directories created
# in the image. Create the frames directory before StaticFiles validates it.
FRAME_DIR.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Plex Trivia", version="0.1.0")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.mount("/frames", StaticFiles(directory=FRAME_DIR), name="frames")
_job_lock = threading.Lock()
_job_state: dict[str, Any] = {"running": False, "message": "Idle", "processed": 0, "total": 0}
_last_auto_extract_at = 0.0


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    FRAME_DIR.mkdir(parents=True, exist_ok=True)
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
        """)
        conn.executemany("INSERT OR IGNORE INTO app_settings(key,value) VALUES(?,?)", DEFAULT_SETTINGS.items())


@app.on_event("startup")
def startup() -> None:
    init_db()


class AnswerBody(BaseModel):
    question_id: str
    movie_id: int


class SettingsBody(BaseModel):
    frames_per_movie: int = Field(ge=1, le=10)
    auto_extract_threshold: int = Field(ge=1, le=100)
    auto_extract_limit: int = Field(ge=1, le=200)
    auto_extract_cooldown_seconds: int = Field(ge=60, le=86400)


def get_settings(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT key,value FROM app_settings").fetchall()
    return {row["key"]: row["value"] for row in rows}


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


def extract_frames() -> None:
    with _job_lock:
        update_job(running=True, message="Preparing frame extraction…", processed=0, total=0)
        saved = missing_media = short_media = failed = 0
        first_error = ""
        first_missing_path = ""
        try:
            with db() as conn:
                settings = get_settings(conn)
                frames_per_movie = settings["frames_per_movie"]
                limit = settings["auto_extract_limit"]
                rows = conn.execute("""
                  SELECT m.* FROM movies m
                  LEFT JOIN frames f ON f.movie_id=m.id
                  WHERE m.file_path IS NOT NULL
                  GROUP BY m.id
                  HAVING COUNT(f.id) < ?
                  ORDER BY RANDOM() LIMIT ?
                """, (frames_per_movie, max(1, min(200, limit)))).fetchall()
                update_job(total=len(rows), message=f"Extracting frames from {len(rows)} movies…")
                for index, movie in enumerate(rows, 1):
                    source = mapped_media_path(movie["file_path"])
                    if not source.exists():
                        missing_media += 1
                        if not first_missing_path:
                            first_missing_path = f"{movie['file_path']} → {source}"
                        update_job(processed=index, message=f"Missing media path for {movie['title']}: {source}")
                        continue
                    duration = (movie["duration_ms"] or 0) / 1000
                    if duration < 60:
                        short_media += 1
                        update_job(processed=index, message=f"Skipped short or unknown-duration movie: {movie['title']}")
                        continue
                    existing = conn.execute("SELECT COUNT(*) FROM frames WHERE movie_id=?", (movie["id"],)).fetchone()[0]
                    needed = max(0, frames_per_movie - existing)
                    for _ in range(needed):
                        # Avoid the opening and closing credits; sample between 8% and 88%.
                        position = random.uniform(max(15, duration * 0.08), max(20, duration * 0.88))
                        filename = f"{movie['id']}_{uuid.uuid4().hex[:12]}.jpg"
                        output = FRAME_DIR / filename
                        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", str(position),
                                   "-i", str(source), "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2",
                                   "-q:v", "3", "-y", str(output)]
                        try:
                            result = subprocess.run(command, capture_output=True, text=True, timeout=90)
                            if result.returncode == 0 and output.exists() and output.stat().st_size > 5000:
                                conn.execute("INSERT INTO frames(movie_id,filename,position_seconds) VALUES(?,?,?)",
                                             (movie["id"], filename, position))
                                saved += 1
                            else:
                                failed += 1
                                if not first_error:
                                    first_error = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "FFmpeg produced no valid image"
                                output.unlink(missing_ok=True)
                        except (OSError, subprocess.TimeoutExpired) as exc:
                            failed += 1
                            if not first_error:
                                first_error = str(exc)
                            output.unlink(missing_ok=True)
                    update_job(processed=index, message=f"Processed {index} of {len(rows)}: saved {saved} stills")
            summary = (f"Extraction finished: saved {saved} stills from {len(rows)} movies; "
                       f"{missing_media} missing media paths, {short_media} short/unknown duration, {failed} FFmpeg failures.")
            if not rows:
                summary = "No movies need stills. Scan Plex first, check the stills-per-movie setting, or verify your media paths."
            elif missing_media and first_missing_path:
                summary += f" First missing path (Plex → container): {first_missing_path}. Check PLEX_PATH_PREFIX and MEDIA_PATH_PREFIX, or the /media volume mount."
            if failed and first_error:
                summary += f" First FFmpeg error: {first_error}"
            update_job(running=False, processed=len(rows), total=len(rows), message=summary)
        except Exception as exc:
            update_job(running=False, message=f"Frame extraction failed: {exc}")


@app.get("/")
def home() -> FileResponse:
    return FileResponse(APP_DIR / "static" / "index.html")


@app.get("/api/settings")
def read_settings() -> dict[str, int]:
    with db() as conn:
        return get_settings(conn)


@app.put("/api/settings")
def save_settings(body: SettingsBody) -> dict[str, Any]:
    values = body.model_dump()
    with db() as conn:
        conn.executemany("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         values.items())
    return {"settings": values, "message": "Settings saved."}


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "0.1.0"}


@app.get("/api/status")
def status() -> dict[str, Any]:
    with db() as conn:
        movies = conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
        frames = conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0]
    return {"plex_configured": bool(PLEX_URL and PLEX_TOKEN and "REPLACE_WITH" not in PLEX_TOKEN and "YOUR_PLEX" not in PLEX_TOKEN),
            "movies": movies, "frames": frames, "job": dict(_job_state)}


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


@app.post("/api/extract")
def start_extract(background_tasks: BackgroundTasks) -> dict[str, str]:
    if _job_state["running"]:
        raise HTTPException(409, "Another background job is already running.")
    background_tasks.add_task(extract_frames)
    return {"message": "Frame extraction started."}


@app.get("/api/movies")
def list_movies(q: str = "", limit: int = 100, offset: int = 0) -> dict[str, Any]:
    limit = max(1, min(500, limit))
    with db() as conn:
        where = "WHERE title LIKE ?" if q else ""
        params: tuple[Any, ...] = (f"%{q}%",) if q else ()
        total = conn.execute(f"SELECT COUNT(*) FROM movies {where}", params).fetchone()[0]
        rows = conn.execute(f"""SELECT m.id,m.title,m.year,COUNT(f.id) AS frame_count
          FROM movies m LEFT JOIN frames f ON f.movie_id=m.id {where}
          GROUP BY m.id ORDER BY m.title LIMIT ? OFFSET ?""", (*params, limit, offset)).fetchall()
    return {"total": total, "items": [dict(r) for r in rows]}


def maybe_start_auto_extraction(unused_frames: int) -> bool:
    global _last_auto_extract_at
    now = time.monotonic()
    if _job_state["running"]:
        return False
    with db() as conn:
        settings = get_settings(conn)
    if unused_frames > settings["auto_extract_threshold"]:
        return False
    if now - _last_auto_extract_at < settings["auto_extract_cooldown_seconds"]:
        return False
    if not _job_lock.acquire(blocking=False):
        return False
    try:
        if _job_state["running"]:
            return False
        _last_auto_extract_at = now
        update_job(running=True, message="Automatic extraction queued…", processed=0, total=0)
        try:
            threading.Thread(target=extract_frames, daemon=True).start()
        except RuntimeError as exc:
            update_job(running=False, message=f"Could not start automatic extraction: {exc}")
            return False
        return True
    finally:
        _job_lock.release()


@app.post("/api/question")
def new_question() -> dict[str, Any]:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        unused_count = conn.execute("SELECT COUNT(*) FROM frames f LEFT JOIN used_frames u ON u.frame_id=f.id WHERE u.frame_id IS NULL").fetchone()[0]
        # Request more frames as the current cycle is exhausted, before resetting it.
        maybe_start_auto_extraction(unused_count)
        if unused_count == 0:
            # Begin a new cycle only after every still has been presented.
            conn.execute("DELETE FROM used_frames")
        frames = conn.execute("""SELECT f.id AS frame_id,f.filename,m.id AS movie_id,m.title,m.year
          FROM frames f JOIN movies m ON m.id=f.movie_id
          LEFT JOIN used_frames u ON u.frame_id=f.id
          WHERE u.frame_id IS NULL ORDER BY RANDOM() LIMIT 1""").fetchone()
        if not frames:
            if _job_state["running"]:
                raise HTTPException(409, "No unused stills are available yet. Automatic extraction has started; try again shortly.")
            raise HTTPException(409, "No screenshots are available yet. Scan Plex and extract movie frames first.")
        distractors = conn.execute("SELECT id,title,year FROM movies WHERE id != ? ORDER BY RANDOM() LIMIT 3",
                                   (frames["movie_id"],)).fetchall()
        if len(distractors) < 3:
            raise HTTPException(409, "At least four movies are required to play multiple-choice trivia.")
        choices = [{"id": frames["movie_id"], "title": frames["title"], "year": frames["year"]}]
        choices.extend([dict(r) for r in distractors])
        random.shuffle(choices)
        question_id = uuid.uuid4().hex
        conn.execute("INSERT INTO questions(id,frame_id,correct_movie_id,choices_json) VALUES(?,?,?,?)",
                     (question_id, frames["frame_id"], frames["movie_id"], json.dumps(choices)))
        conn.execute("INSERT INTO used_frames(frame_id) VALUES(?)", (frames["frame_id"],))
        return {"question_id": question_id, "image": f"/frames/{frames['filename']}",
                "choices": [{"id": c["id"], "label": f"{c['title']}" + (f" ({c['year']})" if c["year"] else "")} for c in choices]}


@app.post("/api/answer")
def answer(body: AnswerBody) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute("""SELECT q.correct_movie_id,q.answered,m.title,m.year
          FROM questions q JOIN movies m ON m.id=q.correct_movie_id WHERE q.id=?""", (body.question_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Question not found.")
        if row["answered"]:
            raise HTTPException(409, "This question has already been answered.")
        conn.execute("UPDATE questions SET answered=1 WHERE id=?", (body.question_id,))
        return {"correct": int(body.movie_id) == row["correct_movie_id"],
                "correct_movie": row["title"] + (f" ({row['year']})" if row["year"] else "")}


@app.get("/api/frames/recent")
def recent_frames(limit: int = 30) -> dict[str, Any]:
    with db() as conn:
        rows = conn.execute("""SELECT f.filename,m.title,m.year FROM frames f JOIN movies m ON m.id=f.movie_id
          ORDER BY f.created_at DESC LIMIT ?""", (max(1, min(100, limit)),)).fetchall()
    return {"items": [{"image": f"/frames/{r['filename']}", "title": r['title'], "year": r['year']} for r in rows]}
