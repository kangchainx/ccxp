import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import pair


LEGACY_V3 = """
CREATE TABLE pairs (codex TEXT PRIMARY KEY, claude TEXT UNIQUE NOT NULL, cwd TEXT NOT NULL);
CREATE TABLE requests (id TEXT PRIMARY KEY, codex TEXT NOT NULL, claude TEXT NOT NULL, unsent_reason TEXT);
CREATE TABLE request_replies (seq INTEGER PRIMARY KEY, request TEXT NOT NULL, final INTEGER NOT NULL, body TEXT NOT NULL);
CREATE TABLE questions (id TEXT PRIMARY KEY, codex TEXT NOT NULL, claude TEXT NOT NULL,
    form TEXT NOT NULL, answers TEXT, seen REAL NOT NULL, receipt TEXT);
CREATE TABLE handoffs (codex TEXT NOT NULL, claude TEXT NOT NULL, recipient TEXT NOT NULL,
    digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(codex,claude,recipient,digest));
CREATE TABLE streams (sid TEXT PRIMARY KEY, path TEXT NOT NULL, inode INTEGER, pos INTEGER DEFAULT 0);
CREATE TABLE compactions (sid TEXT PRIMARY KEY, marker TEXT NOT NULL, announced INTEGER NOT NULL);
CREATE TABLE sync_cursor (recipient TEXT PRIMARY KEY, last_seq INTEGER NOT NULL);
CREATE TABLE messages (seq INTEGER PRIMARY KEY, sid TEXT NOT NULL, identity TEXT NOT NULL,
    role TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(sid, identity));
PRAGMA user_version=3;
"""


class StoreCompatTest(unittest.TestCase):
    def test_legacy_codex_store_migrates_and_isolates_grok(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "pairs.sqlite3"
            with sqlite3.connect(db) as con:
                con.executescript(LEGACY_V3)
                con.execute("INSERT INTO pairs VALUES('c','a',?)", (tmp,))
                con.execute("INSERT INTO requests VALUES('req','c','a',NULL)")
            with patch.multiple(pair, DB=db, ROOT=Path(tmp)):
                with pair.database() as con:
                    self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 4)
                    self.assertEqual([(r["host"], r["host_kind"]) for r in con.execute("SELECT * FROM pairs")],
                                     [("c", "codex")])
                    con.execute("INSERT INTO pairs(host,host_kind,claude,cwd) VALUES('g','grok','b',?)", (tmp,))
                    con.execute("INSERT INTO requests VALUES('other','g','b',NULL)")
                    codex = con.execute("SELECT * FROM pairs WHERE host_kind='codex'").fetchone()
                    self.assertEqual(pair.pending_questions(con, codex), [])
                    self.assertEqual(con.execute("SELECT COUNT(*) FROM requests WHERE host='c'").fetchone()[0], 1)
                    with self.assertRaises(ValueError):
                        pair.check_request(con, "other", codex)
                    pair.remove_pair(con, codex)
                    self.assertEqual(con.execute("SELECT host FROM pairs").fetchone()[0], "g")
                    self.assertEqual(con.execute("SELECT id FROM requests").fetchone()[0], "other")
                    self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_interrupted_migration_rolls_back_and_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "pairs.sqlite3"
            with sqlite3.connect(db) as con:
                con.executescript(LEGACY_V3)
                con.execute("INSERT INTO pairs VALUES('c','a',?)", (tmp,))
            with patch.multiple(pair, DB=db, ROOT=Path(tmp)):
                con.set_authorizer(lambda action, dbname, table, *_: sqlite3.SQLITE_DENY
                                   if action == sqlite3.SQLITE_ALTER_TABLE and table == "questions"
                                   else sqlite3.SQLITE_OK)
                with patch.object(sqlite3, "connect", return_value=con), self.assertRaises(sqlite3.DatabaseError):
                    pair.database()
                con.close()
                with sqlite3.connect(db) as reopened:
                    self.assertEqual(reopened.execute("PRAGMA user_version").fetchone()[0], 3)
                    for table in ("pairs", "requests", "questions", "handoffs"):
                        self.assertIn("codex", [r[1] for r in reopened.execute(f"PRAGMA table_info({table})")])
                    self.assertEqual(reopened.execute("SELECT codex FROM pairs").fetchone()[0], "c")
                with pair.database() as upgraded:
                    self.assertEqual(upgraded.execute("SELECT host FROM pairs").fetchone()[0], "c")
                    self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_fresh_store_is_v4(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "pairs.sqlite3"
            with patch.multiple(pair, DB=db, ROOT=Path(tmp)):
                with pair.database() as con:
                    self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 4)
                    cols = {r["name"] for r in con.execute("PRAGMA table_info(pairs)")}
                    self.assertEqual(cols, {"host", "host_kind", "claude", "cwd"})

    def test_only_linked_worktrees_share_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, linked, other = [Path(tmp) / name for name in ("main", "worktree", "unrelated")]
            for root in (base, other):
                subprocess.run(["git", "init", "-q", str(root)], check=True)
            subprocess.run(["git", "-C", str(base), "-c", "user.name=Fixture", "-c", "user.email=test@local",
                            "commit", "-qm", "fixture", "--allow-empty"], check=True)
            subprocess.run(["git", "-C", str(base), "worktree", "add", "-q", "--detach", str(linked)], check=True)
            with patch.dict(os.environ, GIT_DIR=str(base / ".git")):
                self.assertTrue(pair.in_paired_workspace({"cwd": base}, linked))
                self.assertFalse(pair.in_paired_workspace({"cwd": base}, other))
                self.assertFalse(pair.in_paired_workspace(None, linked))


if __name__ == "__main__":
    unittest.main()
