from __future__ import annotations

import concurrent.futures
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
