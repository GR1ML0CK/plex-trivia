from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import main


JPEG_BYTES = b"\xff\xd8" + b"x" * 6000 + b"\xff\xd9"


class OnDemandGameplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_db_path = main.DB_PATH
        main.DB_PATH = Path(self.temp_dir.name) / "test.db"
        main.init_db()
        with main.db() as conn:
            for i in range(4):
                conn.execute(
                    """INSERT INTO movies(plex_rating_key,title,year,duration_ms,file_path)
                       VALUES(?,?,?,?,?)""",
                    (f"key-{i}", f"Movie {i}", 2000 + i, 120_000, f"/media/movie-{i}.mkv"),
                )
        self.media = Path(self.temp_dir.name) / "movie.mkv"
        self.media.touch()
        self.patchers = [
            patch.object(main, "mapped_media_path", return_value=self.media),
            patch.object(main.subprocess, "run", return_value=type("Result", (), {
                "returncode": 0, "stdout": JPEG_BYTES, "stderr": b""
            })()),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self) -> None:
        for p in self.patchers:
            p.stop()
        main.DB_PATH = self.old_db_path
        self.temp_dir.cleanup()

    def test_one_movie_per_cycle_then_rollover(self) -> None:
        questions = []
        for _ in range(4):
            question = main.new_question()
            self.assertTrue(question["image"].startswith("data:image/jpeg;base64,"))
            questions.append(question["question_id"])
        with main.db() as conn:
            first_cycle = conn.execute(
                "SELECT movie_id,status FROM cycle_movies WHERE cycle_number=1 ORDER BY movie_id"
            ).fetchall()
            asked_movies = [conn.execute("SELECT movie_id FROM game_questions WHERE id=?", (qid,)).fetchone()[0]
                            for qid in questions]
            self.assertEqual(len(first_cycle), 4)
            self.assertEqual(len(set(asked_movies)), 4)
            self.assertTrue(all(row["status"] == "attempted" for row in first_cycle))
        fifth = main.new_question()
        with main.db() as conn:
            cycle = conn.execute("SELECT cycle_number FROM game_cycle WHERE id=1").fetchone()[0]
            self.assertEqual(cycle, 2)
            count = conn.execute("SELECT COUNT(*) FROM cycle_movies WHERE cycle_number=2").fetchone()[0]
            self.assertEqual(count, 1)
        self.assertIn("image", fifth)

    def test_existing_database_migrates_movie_genres_column(self) -> None:
        current_path = main.DB_PATH
        main.DB_PATH = Path(self.temp_dir.name) / "legacy.db"
        try:
            with main.db() as conn:
                conn.execute("""CREATE TABLE movies (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  plex_rating_key TEXT UNIQUE NOT NULL,
                  title TEXT NOT NULL,
                  year INTEGER,
                  duration_ms INTEGER,
                  file_path TEXT,
                  thumb TEXT,
                  imported_at TEXT DEFAULT CURRENT_TIMESTAMP
                )""")
                conn.execute(
                    "INSERT INTO movies(plex_rating_key,title,year) VALUES(?,?,?)",
                    ("legacy", "Legacy Movie", 1970),
                )
            main.init_db()
            with main.db() as conn:
                row = conn.execute(
                    "SELECT title,genres_json FROM movies WHERE plex_rating_key='legacy'"
                ).fetchone()
            self.assertEqual(row["title"], "Legacy Movie")
            self.assertEqual(json.loads(row["genres_json"]), [])
        finally:
            main.DB_PATH = current_path

    def test_generated_image_is_not_written_to_disk(self) -> None:
        before = set(Path(self.temp_dir.name).rglob("*"))
        main.new_question()
        after = set(Path(self.temp_dir.name).rglob("*"))
        self.assertEqual(before, after)

    def test_concurrent_questions_reserve_different_movies(self) -> None:
        barrier = threading.Barrier(2)
        original_render = main.render_still

        def synchronized_render(movie):
            barrier.wait(timeout=5)
            return original_render(movie)

        with patch.object(main, "render_still", side_effect=synchronized_render):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                questions = list(pool.map(lambda _: main.new_question(), range(2)))
        with main.db() as conn:
            movie_ids = [conn.execute("SELECT movie_id FROM game_questions WHERE id=?", (q["question_id"],)).fetchone()[0]
                         for q in questions]
        self.assertEqual(len(set(movie_ids)), 2)

    def test_failed_render_still_marks_movie_attempted(self) -> None:
        with patch.object(main, "render_still", side_effect=main.HTTPException(422, "bad media")):
            with self.assertRaises(main.HTTPException):
                main.new_question()
        with main.db() as conn:
            row = conn.execute("SELECT status FROM cycle_movies WHERE cycle_number=1").fetchone()
        self.assertEqual(row["status"], "attempted")

    def test_new_question_answer_and_legacy_answer(self) -> None:
        question = main.new_question()
        with main.db() as conn:
            correct_id = conn.execute("SELECT movie_id FROM game_questions WHERE id=?", (question["question_id"],)).fetchone()[0]
        answer = main.answer(main.AnswerBody(question_id=question["question_id"], movie_id=correct_id))
        self.assertTrue(answer["correct"])

        with main.db() as conn:
            movie = conn.execute("SELECT id,title,year FROM movies LIMIT 1").fetchone()
            conn.execute("INSERT INTO frames(movie_id,filename) VALUES(?,?)", (movie["id"], "legacy.jpg"))
            frame_id = conn.execute("SELECT id FROM frames WHERE filename='legacy.jpg'").fetchone()[0]
            conn.execute("INSERT INTO questions(id,frame_id,correct_movie_id,choices_json) VALUES(?,?,?,?)",
                         ("legacy-question", frame_id, movie["id"], "[]"))
        legacy = main.answer(main.AnswerBody(question_id="legacy-question", movie_id=movie["id"]))
        self.assertTrue(legacy["correct"])

    def test_collection_exclusions_apply_to_questions_and_choices(self) -> None:
        with main.db() as conn:
            conn.execute(
                """INSERT INTO movies(plex_rating_key,title,year,duration_ms,file_path)
                   VALUES(?,?,?,?,?)""",
                ("crap-key", "Craptastic Movie", 1985, 120_000, "/media/crap.mkv"),
            )
            excluded_id = conn.execute(
                "SELECT id FROM movies WHERE plex_rating_key='crap-key'"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO plex_collections(collection_key,title,section_title) VALUES(?,?,?)",
                ("1:/library/sections/1/all?type=2&id=23", "Craptastic", "Movies"),
            )
            conn.execute(
                "INSERT INTO movie_collections(movie_id,collection_key) VALUES(?,?)",
                (excluded_id, "1:/library/sections/1/all?type=2&id=23"),
            )
        collection_key = "1:/library/sections/1/all?type=2&id=23"
        main.update_excluded_collections(main.ExcludedCollectionsBody(collection_keys=[collection_key]))
        collections = main.list_collections()["items"]
        self.assertTrue(next(item for item in collections if item["key"] == collection_key)["excluded"])

        question = main.new_question()
        with main.db() as conn:
            correct_id = conn.execute(
                "SELECT movie_id FROM game_questions WHERE id=?",
                (question["question_id"],),
            ).fetchone()["movie_id"]
            choices = conn.execute(
                "SELECT choices_json FROM game_questions WHERE id=?",
                (question["question_id"],),
            ).fetchone()["choices_json"]
        choice_ids = {choice["id"] for choice in json.loads(choices)}
        self.assertNotEqual(correct_id, excluded_id)
        self.assertNotIn(excluded_id, choice_ids)

    def test_distractors_prefer_matching_genre_and_nearby_year(self) -> None:
        correct = {"id": 1, "year": 2005, "genres_json": '["Sci-Fi"]'}
        candidates = [
            {"id": 2, "title": "Nine years away", "year": 2014, "genres_json": '["Sci-Fi"]'},
            {"id": 3, "title": "Eight years away", "year": 2013, "genres_json": '["Sci-Fi"]'},
            {"id": 4, "title": "Nearby drama", "year": 2003, "genres_json": '["Drama"]'},
        ]
        with patch.object(main.random, "sample", side_effect=lambda values, count: list(values)[:count]):
            distractors = main.select_distractors(correct, candidates)
        self.assertEqual([movie["id"] for movie in distractors], [3, 2, 4])

    def test_scan_imports_genres_and_collection_memberships(self) -> None:
        movie = SimpleNamespace(
            ratingKey=100,
            title="Craptastic Film",
            year=1985,
            genres=[SimpleNamespace(tag="Science Fiction")],
            duration=120_000,
            media=[SimpleNamespace(parts=[SimpleNamespace(file="/media/craptastic.mkv")])],
            thumb=None,
        )
        collection = SimpleNamespace(
            key="/library/sections/1/all?type=2&id=23",
            title="Craptastic",
            items=lambda: [movie],
        )
        section = SimpleNamespace(
            key=1,
            title="Movies",
            type="movie",
            all=lambda: [movie],
            collections=lambda: [collection],
        )
        plex = SimpleNamespace(library=SimpleNamespace(sections=lambda: [section]))

        with patch.object(main, "plex_connection", return_value=plex):
            main.scan_library()

        with main.db() as conn:
            row = conn.execute(
                "SELECT id,genres_json FROM movies WHERE plex_rating_key='100'"
            ).fetchone()
            membership = conn.execute(
                """SELECT pc.title,mc.collection_key FROM movie_collections mc
                   JOIN plex_collections pc ON pc.collection_key=mc.collection_key
                   WHERE mc.movie_id=?""",
                (row["id"],),
            ).fetchone()
        self.assertEqual(json.loads(row["genres_json"]), ["Science Fiction"])
        self.assertEqual(membership["title"], "Craptastic")
        self.assertEqual(membership["collection_key"], "1:/library/sections/1/all?type=2&id=23")

    def test_room_round_scores_correct_answers_after_countdown(self) -> None:
        room = main.create_room()
        code = room["room_code"]
        self.addCleanup(main._rooms.pop, code, None)
        player = main.join_room(code, main.RoomJoinBody(name="Alex"))
        main.join_room(code, main.RoomJoinBody(name="Sam"))
        main.start_room(code, main.RoomActionBody(token=room["token"]))

        with main.db() as conn:
            question = conn.execute(
                "SELECT id,movie_id FROM game_questions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        main.submit_room_answer(
            code, main.RoomAnswerBody(token=player["token"], movie_id=question["movie_id"])
        )
        before_reveal = main.room_state(code, player["token"])
        self.assertEqual(before_reveal["phase"], "question")
        self.assertIsNone(before_reveal["player_correct"])
        self.assertNotIn("image", before_reveal["question"])

        main._rooms[code]["deadline"] = 0
        after_reveal = main.room_state(code, player["token"])
        self.assertEqual(after_reveal["phase"], "reveal")
        self.assertTrue(after_reveal["player_correct"])
        scores = {entry["name"]: entry["score"] for entry in after_reveal["players"]}
        self.assertEqual(scores, {"Alex": 100, "Sam": 0})

    def test_room_reveals_as_soon_as_all_players_answer(self) -> None:
        room = main.create_room()
        code = room["room_code"]
        self.addCleanup(main._rooms.pop, code, None)
        first = main.join_room(code, main.RoomJoinBody(name="Alex"))
        second = main.join_room(code, main.RoomJoinBody(name="Sam"))
        main.start_room(code, main.RoomActionBody(token=room["token"]))
        state = main.room_state(code, first["token"])
        choices = state["question"]["choices"]
        with main.db() as conn:
            correct_id = conn.execute(
                "SELECT movie_id FROM game_questions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()["movie_id"]
        wrong_id = next(choice["id"] for choice in choices if choice["id"] != correct_id)

        main.submit_room_answer(code, main.RoomAnswerBody(token=first["token"], movie_id=correct_id))
        self.assertEqual(main.room_state(code, second["token"])["phase"], "question")
        main.submit_room_answer(code, main.RoomAnswerBody(token=second["token"], movie_id=wrong_id))

        revealed = main.room_state(code, first["token"])
        self.assertEqual(revealed["phase"], "reveal")
        self.assertEqual(
            {player["name"]: player["score"] for player in revealed["players"]},
            {"Alex": 100, "Sam": 0},
        )


if __name__ == "__main__":
    unittest.main()
