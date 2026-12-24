from __future__ import annotations

import base64
import json
import os
import random
import secrets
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
from pydantic import BaseModel
from plexapi.server import PlexServer

APP_DIR = Path(__file__).parent
APP_VERSION = "0.2.1"
DB_PATH = Path(os.getenv("DATABASE_PATH", "/app/data/trivia.db"))
PLEX_URL = os.getenv("PLEX_URL", "").rstrip("/")
PLEX_TOKEN = os.getenv("PLEX_TOKEN", "")
PLEX_MOVIE_SECTION = os.getenv("PLEX_MOVIE_SECTION", "").strip()
PLEX_PATH_PREFIX = os.getenv("PLEX_PATH_PREFIX", "")
MEDIA_PATH_PREFIX = os.getenv("MEDIA_PATH_PREFIX", "/media")

app = FastAPI(title="Plex Trivia", version=APP_VERSION)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
_job_lock = threading.Lock()
_cycle_lock = threading.Lock()
_rooms_lock = threading.RLock()
_rooms: dict[str, dict[str, Any]] = {}
ROOM_ROUND_SECONDS = 30
DISTRACTOR_YEAR_WINDOW = 8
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
          genres_json TEXT NOT NULL DEFAULT '[]',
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
        CREATE TABLE IF NOT EXISTS plex_collections (
          collection_key TEXT PRIMARY KEY,
          title TEXT NOT NULL,
          section_title TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS movie_collections (
          movie_id INTEGER NOT NULL REFERENCES movies(id) ON DELETE CASCADE,
          collection_key TEXT NOT NULL,
          PRIMARY KEY(movie_id,collection_key)
        );
        CREATE INDEX IF NOT EXISTS idx_movie_collections_collection
          ON movie_collections(collection_key);
        CREATE TABLE IF NOT EXISTS excluded_collections (
          collection_key TEXT PRIMARY KEY,
          title TEXT NOT NULL
        );
        """)
        movie_columns = {row["name"] for row in conn.execute("PRAGMA table_info(movies)")}
        if "genres_json" not in movie_columns:
            conn.execute("ALTER TABLE movies ADD COLUMN genres_json TEXT NOT NULL DEFAULT '[]'")


@app.on_event("startup")
def startup() -> None:
    init_db()


class AnswerBody(BaseModel):
    question_id: str
    movie_id: int


class RoomJoinBody(BaseModel):
    name: str


class RoomActionBody(BaseModel):
    token: str


class RoomAnswerBody(RoomActionBody):
    movie_id: int


class ExcludedCollectionsBody(BaseModel):
    collection_keys: list[str]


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


def plex_collection_title(collection: Any) -> str:
    for attribute in ("tag", "title", "name"):
        title = getattr(collection, attribute, None)
        if title and str(title).strip():
            return str(title).strip()
    raise RuntimeError(f"Plex collection {getattr(collection, 'key', '(unknown)')} has no readable name.")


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
                    genres = set()
                    for genre in getattr(movie, "genres", []):
                        tag = getattr(genre, "tag", None) or getattr(genre, "title", None)
                        if tag is None and isinstance(genre, str):
                            tag = genre
                        if tag and str(tag).strip():
                            genres.add(str(tag).strip())
                    conn.execute("""INSERT INTO movies(plex_rating_key,title,year,genres_json,duration_ms,file_path,thumb)
                      VALUES(?,?,?,?,?,?,?) ON CONFLICT(plex_rating_key) DO UPDATE SET
                      title=excluded.title, year=excluded.year, genres_json=excluded.genres_json,
                      duration_ms=excluded.duration_ms,
                      file_path=excluded.file_path, thumb=excluded.thumb""",
                      (str(movie.ratingKey), movie.title, movie.year, json.dumps(sorted(genres)),
                       movie.duration, file_path, movie.thumb))
                    if index % 50 == 0:
                        update_job(processed=index, message=f"Imported {index} of {len(movies)} movies…")

            update_job(processed=len(movies), message="Importing Plex collections…")
            collection_rows = []
            collection_memberships = []
            for section in sections:
                for collection in section.collections():
                    collection_key = f"{section.key}:{collection.key}"
                    collection_rows.append((collection_key, plex_collection_title(collection), section.title))
                    collection_memberships.extend(
                        (str(item.ratingKey), collection_key) for item in collection.items()
                    )
            with db() as conn:
                movie_ids = {
                    row["plex_rating_key"]: row["id"]
                    for row in conn.execute("SELECT id,plex_rating_key FROM movies")
                }
                conn.execute("DELETE FROM movie_collections")
                conn.execute("DELETE FROM plex_collections")
                conn.executemany(
                    "INSERT INTO plex_collections(collection_key,title,section_title) VALUES(?,?,?)",
                    collection_rows,
                )
                conn.executemany(
                    "INSERT OR IGNORE INTO movie_collections(movie_id,collection_key) VALUES(?,?)",
                    ((movie_ids[rating_key], key) for rating_key, key in collection_memberships
                     if rating_key in movie_ids),
                )
            update_job(running=False, processed=len(movies), total=len(movies),
                       message=f"Imported {len(movies)} movies and {len(collection_rows)} collections from Plex.")
        except Exception as exc:
            update_job(running=False, message=f"Scan failed: {exc}")


def claim_movie() -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Reserve one eligible movie atomically so concurrent questions stay distinct."""
    with _cycle_lock, db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Recover reservations left behind by a killed worker.
        conn.execute("DELETE FROM cycle_movies WHERE status='reserved' AND reserved_at < datetime('now','-5 minutes')")
        eligible_count = conn.execute("""SELECT COUNT(*) FROM movies m
          WHERE m.file_path IS NOT NULL AND m.duration_ms >= 60000
            AND NOT EXISTS (
              SELECT 1 FROM movie_collections mc
              JOIN excluded_collections ec ON ec.collection_key=mc.collection_key
              WHERE mc.movie_id=m.id
            )""").fetchone()[0]
        if eligible_count < 4:
            raise HTTPException(409, "At least four non-excluded movies with readable paths and a known duration of 60 seconds or more are required.")

        cycle = conn.execute("SELECT cycle_number FROM game_cycle WHERE id=1").fetchone()[0]
        def next_candidate() -> sqlite3.Row | None:
            return conn.execute("""SELECT m.* FROM movies m
              WHERE m.file_path IS NOT NULL AND m.duration_ms >= 60000
                AND NOT EXISTS (
                  SELECT 1 FROM movie_collections mc
                  JOIN excluded_collections ec ON ec.collection_key=mc.collection_key
                  WHERE mc.movie_id=m.id
                )
                AND NOT EXISTS (SELECT 1 FROM cycle_movies c WHERE c.cycle_number=? AND c.movie_id=m.id)
              ORDER BY RANDOM() LIMIT 1""", (cycle,)).fetchone()

        movie = next_candidate()
        if movie is None:
            in_flight = conn.execute("""SELECT COUNT(*) FROM cycle_movies c
              JOIN movies m ON m.id=c.movie_id
              WHERE c.cycle_number=? AND c.status='reserved'
                AND NOT EXISTS (
                  SELECT 1 FROM movie_collections mc
                  JOIN excluded_collections ec ON ec.collection_key=mc.collection_key
                  WHERE mc.movie_id=m.id
                )""", (cycle,)).fetchone()[0]
            if in_flight:
                raise HTTPException(409, "All remaining movies in this cycle are currently being prepared. Try again in a moment.")
            cycle += 1
            conn.execute("UPDATE game_cycle SET cycle_number=? WHERE id=1", (cycle,))
            movie = next_candidate()
        if movie is None:
            raise HTTPException(409, "No non-excluded playable movies are available. Scan Plex, review collection exclusions, and verify media paths and durations.")

        candidates = conn.execute("""SELECT m.id,m.title,m.year,m.genres_json FROM movies m
          WHERE m.id != ? AND NOT EXISTS (
            SELECT 1 FROM movie_collections mc
            JOIN excluded_collections ec ON ec.collection_key=mc.collection_key
            WHERE mc.movie_id=m.id
          )""", (movie["id"],)).fetchall()
        distractors = select_distractors(movie, candidates)
        if len(distractors) < 3:
            raise HTTPException(409, "At least four non-excluded imported movies are required to play multiple-choice trivia.")
        conn.execute("INSERT INTO cycle_movies(cycle_number,movie_id,status,reserved_at) VALUES(?,?,'reserved',CURRENT_TIMESTAMP)",
                     (cycle, movie["id"]))
        choices = [{"id": movie["id"], "title": movie["title"], "year": movie["year"]}]
        choices.extend(dict(row) for row in distractors)
        random.shuffle(choices)
        return dict(movie), choices, cycle


def _genres(movie: Any) -> set[str]:
    try:
        values = json.loads(movie["genres_json"] or "[]")
    except (TypeError, json.JSONDecodeError):
        return set()
    if not isinstance(values, list):
        return set()
    return {str(value).strip().casefold() for value in values if str(value).strip()}


def select_distractors(movie: Any, candidates: list[Any]) -> list[dict[str, Any]]:
    source_genres = _genres(movie)
    source_year = movie["year"]
    matches = [
        (
            candidate,
            bool(source_genres.intersection(_genres(candidate))),
            source_year is not None and candidate["year"] is not None
            and abs(source_year - candidate["year"]) <= DISTRACTOR_YEAR_WINDOW,
        )
        for candidate in candidates
    ]
    pools = [
        [candidate for candidate, same_genre, nearby in matches if same_genre and nearby],
        [candidate for candidate, same_genre, _ in matches if same_genre],
        [candidate for candidate, _, nearby in matches if nearby],
        [candidate for candidate, _, _ in matches],
    ]
    selected: list[Any] = []
    selected_ids: set[int] = set()
    for pool in pools:
        remaining = [candidate for candidate in pool if candidate["id"] not in selected_ids]
        take = min(3 - len(selected), len(remaining))
        if take:
            chosen = random.sample(remaining, take)
            selected.extend(chosen)
            selected_ids.update(candidate["id"] for candidate in chosen)
        if len(selected) == 3:
            break
    return [{"id": row["id"], "title": row["title"], "year": row["year"]} for row in selected]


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
    return {"status": "ok", "version": APP_VERSION}


@app.get("/api/status")
def status() -> dict[str, Any]:
    with db() as conn:
        movies = conn.execute("SELECT COUNT(*) FROM movies").fetchone()[0]
        eligible = conn.execute("""SELECT COUNT(*) FROM movies m
          WHERE m.file_path IS NOT NULL AND m.duration_ms >= 60000
            AND NOT EXISTS (
              SELECT 1 FROM movie_collections mc
              JOIN excluded_collections ec ON ec.collection_key=mc.collection_key
              WHERE mc.movie_id=m.id
            )""").fetchone()[0]
        cycle = conn.execute("SELECT cycle_number FROM game_cycle WHERE id=1").fetchone()
    return {"plex_configured": bool(PLEX_URL and PLEX_TOKEN and "REPLACE_WITH" not in PLEX_TOKEN and "YOUR_PLEX" not in PLEX_TOKEN),
            "movies": movies, "eligible_movies": eligible, "cycle": cycle[0] if cycle else 1, "job": dict(_job_state)}


@app.get("/api/collections")
def list_collections() -> dict[str, Any]:
    with db() as conn:
        available = conn.execute(
            "SELECT collection_key,title,section_title FROM plex_collections ORDER BY title COLLATE NOCASE"
        ).fetchall()
        excluded = conn.execute(
            "SELECT collection_key,title FROM excluded_collections ORDER BY title COLLATE NOCASE"
        ).fetchall()
    available_keys = {row["collection_key"] for row in available}
    excluded_keys = {row["collection_key"] for row in excluded}
    items = [
        {"key": row["collection_key"], "title": row["title"], "section": row["section_title"],
         "excluded": row["collection_key"] in excluded_keys, "available": True}
        for row in available
    ]
    items.extend(
        {"key": row["collection_key"], "title": row["title"], "section": "",
         "excluded": True, "available": False}
        for row in excluded if row["collection_key"] not in available_keys
    )
    return {"items": items}


@app.put("/api/collections/excluded")
def update_excluded_collections(body: ExcludedCollectionsBody) -> dict[str, Any]:
    requested = set(body.collection_keys)
    with _cycle_lock, db() as conn:
        available = {
            row["collection_key"]: row["title"]
            for row in conn.execute("SELECT collection_key,title FROM plex_collections")
        }
        configured = {
            row["collection_key"]: row["title"]
            for row in conn.execute("SELECT collection_key,title FROM excluded_collections")
        }
        titles = {**configured, **available}
        unknown = requested - titles.keys()
        if unknown:
            raise HTTPException(422, "Refresh the Plex library before selecting unknown collections.")
        if requested != configured.keys():
            conn.execute("DELETE FROM excluded_collections")
            conn.executemany(
                "INSERT INTO excluded_collections(collection_key,title) VALUES(?,?)",
                ((key, titles[key]) for key in requested),
            )
            conn.execute("UPDATE game_cycle SET cycle_number=cycle_number+1 WHERE id=1")
    return {"excluded": len(requested)}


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
          CASE WHEN m.file_path IS NOT NULL AND m.duration_ms >= 60000 THEN 1 ELSE 0 END AS playable,
          CASE WHEN EXISTS (
            SELECT 1 FROM movie_collections mc
            JOIN excluded_collections ec ON ec.collection_key=mc.collection_key
            WHERE mc.movie_id=m.id
          ) THEN 1 ELSE 0 END AS excluded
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


def _room_or_404(code: str) -> dict[str, Any]:
    room = _rooms.get(code.upper())
    if not room:
        raise HTTPException(404, "Room not found. Check the code or create a new room.")
    return room


def _check_host(room: dict[str, Any], token: str) -> None:
    if not secrets.compare_digest(room["host_token"], token):
        raise HTTPException(403, "Only the TV host can control this room.")


def _close_room_round(room: dict[str, Any]) -> None:
    if room["phase"] != "question":
        return
    all_players_answered = bool(room["players"]) and all(
        player["answer"] is not None for player in room["players"].values()
    )
    if time.time() < room["deadline"] and not all_players_answered:
        return
    for player in room["players"].values():
        if player["answer"] == room["correct_movie_id"]:
            player["score"] += 100
    room["phase"] = "reveal"


def _start_room_round(code: str, token: str) -> dict[str, str]:
    with _rooms_lock:
        room = _room_or_404(code)
        _check_host(room, token)
        if room["phase"] not in ("lobby", "reveal"):
            raise HTTPException(409, "The current round must finish before another can start.")
        previous_phase = room["phase"]
        room["phase"] = "preparing"

    try:
        question = new_question()
        correct_movie_id = _question_answer_id(question["question_id"])
    except Exception:
        with _rooms_lock:
            room = _rooms.get(code.upper())
            if room and room["phase"] == "preparing":
                room["phase"] = previous_phase
        raise

    with _rooms_lock:
        room = _room_or_404(code)
        room["round"] += 1
        room["question"] = question
        room["correct_movie_id"] = correct_movie_id
        room["deadline"] = time.time() + ROOM_ROUND_SECONDS
        for player in room["players"].values():
            player["answer"] = None
        room["phase"] = "question"
        room["updated_at"] = time.time()
    return {"phase": "question", "message": f"Question {room['round']} is live."}


def _question_answer_id(question_id: str) -> int:
    with db() as conn:
        row = conn.execute("SELECT movie_id FROM game_questions WHERE id=?", (question_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Question not found.")
    return row["movie_id"]


@app.post("/api/rooms")
def create_room() -> dict[str, str]:
    with _rooms_lock:
        now = time.time()
        for code in [key for key, room in _rooms.items() if now - room["updated_at"] > 4 * 60 * 60]:
            del _rooms[code]
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(5))
        while code in _rooms:
            code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(5))
        host_token = uuid.uuid4().hex
        _rooms[code] = {
            "host_token": host_token,
            "phase": "lobby",
            "round": 0,
            "question": None,
            "correct_movie_id": None,
            "deadline": None,
            "players": {},
            "updated_at": now,
        }
    return {"room_code": code, "token": host_token}


@app.post("/api/rooms/{code}/join")
def join_room(code: str, body: RoomJoinBody) -> dict[str, str]:
    name = body.name.strip()
    if not name or len(name) > 24:
        raise HTTPException(422, "Player names must be between 1 and 24 characters.")
    with _rooms_lock:
        room = _room_or_404(code)
        if room["phase"] != "lobby":
            raise HTTPException(409, "This game has already started. Join the next room.")
        if len(room["players"]) >= 20:
            raise HTTPException(409, "This room is full (maximum 20 players).")
        if any(player["name"].casefold() == name.casefold() for player in room["players"].values()):
            raise HTTPException(409, "That player name is already in use in this room.")
        token = uuid.uuid4().hex
        room["players"][token] = {"name": name, "score": 0, "answer": None}
        room["updated_at"] = time.time()
    return {"room_code": code.upper(), "token": token}


@app.get("/api/rooms/{code}/state")
def room_state(code: str, token: str) -> dict[str, Any]:
    with _rooms_lock:
        room = _room_or_404(code)
        is_host = secrets.compare_digest(room["host_token"], token)
        player = room["players"].get(token)
        if not is_host and player is None:
            raise HTTPException(403, "This device is not connected to the room.")
        _close_room_round(room)
        room["updated_at"] = time.time()
        question = room["question"]
        is_revealed = room["phase"] == "reveal"
        players = []
        for item in room["players"].values():
            result = {"name": item["name"], "score": item["score"]}
            if is_revealed:
                result["correct"] = item["answer"] == room["correct_movie_id"]
                result["answered"] = item["answer"] is not None
            players.append(result)
        state = {
            "room_code": code.upper(),
            "role": "host" if is_host else "player",
            "phase": room["phase"],
            "round": room["round"],
            "players": players,
            "answered_count": sum(p["answer"] is not None for p in room["players"].values()),
            "player_answered": bool(player and player["answer"] is not None),
            "player_correct": (player["answer"] == room["correct_movie_id"])
                              if player and is_revealed else None,
            "seconds_left": max(0, int(room["deadline"] - time.time() + 0.999)) if room["deadline"] else 0,
            "question": None,
            "correct_movie": None,
        }
        if question:
            state["question"] = {
                "choices": question["choices"],
            }
        if is_revealed and room["correct_movie_id"] is not None:
            correct_choice = next(choice for choice in question["choices"]
                                  if choice["id"] == room["correct_movie_id"])
            state["correct_movie"] = correct_choice["label"]
    return state


@app.get("/api/rooms/{code}/image")
def room_question_image(code: str, token: str) -> dict[str, str]:
    with _rooms_lock:
        room = _room_or_404(code)
        if not secrets.compare_digest(room["host_token"], token) and token not in room["players"]:
            raise HTTPException(403, "This device is not connected to the room.")
        if not room["question"]:
            raise HTTPException(404, "There is no question image yet.")
        return {"image": room["question"]["image"]}


@app.post("/api/rooms/{code}/start")
def start_room(code: str, body: RoomActionBody) -> dict[str, str]:
    with _rooms_lock:
        room = _room_or_404(code)
        _check_host(room, body.token)
        if room["phase"] != "lobby":
            raise HTTPException(409, "The game has already started.")
    return _start_room_round(code, body.token)


@app.post("/api/rooms/{code}/next")
def next_room_question(code: str, body: RoomActionBody) -> dict[str, str]:
    return _start_room_round(code, body.token)


@app.post("/api/rooms/{code}/answer")
def submit_room_answer(code: str, body: RoomAnswerBody) -> dict[str, str]:
    with _rooms_lock:
        room = _room_or_404(code)
        player = room["players"].get(body.token)
        if player is None:
            raise HTTPException(403, "Only joined players can answer.")
        _close_room_round(room)
        if room["phase"] != "question":
            raise HTTPException(409, "This question is no longer accepting answers.")
        if player["answer"] is not None:
            raise HTTPException(409, "Your answer has already been submitted.")
        valid_choices = {choice["id"] for choice in room["question"]["choices"]}
        if body.movie_id not in valid_choices:
            raise HTTPException(422, "Choose one of the answers shown for this question.")
        player["answer"] = body.movie_id
        room["updated_at"] = time.time()
        _close_room_round(room)
    return {"message": "Answer submitted."}
