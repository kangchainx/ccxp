import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import pair


class StoreCompatTest(unittest.TestCase):
    def test_v4_codex_paths_and_other_host_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "pairs.sqlite3"
            with patch.multiple(pair, DB=db, ROOT=Path(tmp)):
                pair.database().close()
                with sqlite3.connect(db) as con:
                    for table in ("pairs", "requests", "handoffs", "questions"):
                        con.execute(f"ALTER TABLE {table} RENAME COLUMN codex TO host")
                    con.execute("ALTER TABLE pairs ADD COLUMN host_kind TEXT NOT NULL DEFAULT 'codex'")
                    con.execute("PRAGMA user_version=4")
                    con.executemany("INSERT INTO pairs(host,claude,cwd,host_kind) VALUES(?,?,?,?)",
                                    [("c", "a", tmp, "codex"), ("g", "b", tmp, "grok")])
                    con.execute("INSERT INTO requests VALUES('req','c','a',NULL)")
                    con.execute("INSERT INTO requests VALUES('other','g','b',NULL)")
                with pair.database() as con:
                    visible = con.execute("SELECT * FROM codex_pairs").fetchall()
                    self.assertEqual([r["codex"] for r in visible], ["c"])
                    pair.check_request(con, "req", visible[0])
                    self.assertEqual(pair.pending_questions(con, visible[0]), [])
                    with self.assertRaises(ValueError):
                        pair.check_request(con, "other", visible[0])
                    pair.remove_pair(con, visible[0])
                    self.assertEqual(con.execute("SELECT host FROM pairs").fetchone()[0], "g")
                    self.assertEqual(con.execute("SELECT id FROM requests").fetchone()[0], "other")
                    self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 4)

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
