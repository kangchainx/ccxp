"""Grok Build host pairing, inbox delivery, and schema migration."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import pair


class GrokPeerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = self.root / "store"
        self.host = str(uuid.uuid4())
        self.claude = str(uuid.uuid4())
        self.projects = self.root / "projects"
        slug = pair.cursor_project_slug(self.root)
        self.transcript = self.projects / slug / "agent-transcripts" / self.host / f"{self.host}.jsonl"
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text(json.dumps({
            "role": "user",
            "uuid": str(uuid.uuid4()),
            "message": {"content": [{"type": "text", "text": "hello from grok"}]},
        }) + "\n")
        self.claude_home = self.root / "claude-home" / "projects" / "test"
        self.claude_home.mkdir(parents=True)
        (self.claude_home / f"{self.claude}.jsonl").write_text(
            json.dumps({"sessionId": self.claude, "cwd": str(self.root)}) + "\n")
        self.env = dict(
            os.environ,
            SESSION_PAIR_DIR=str(self.store),
            CCXP_HOST_ID=self.host,
            CLAUDE_CODE_SESSION_ID=self.claude,
            CURSOR_PROJECTS_DIR=str(self.projects),
            CLAUDE_CONFIG_DIR=str(self.root / "claude-home"),
        )

    def cli(self, *args, data=None):
        return subprocess.check_output(
            [sys.executable, str(pair.SCRIPT), *args],
            input=data, text=True, env=self.env, cwd=self.root, timeout=8)

    def test_schema_migrates_legacy_codex_pairs(self):
        legacy = self.root / "legacy"
        legacy.mkdir()
        db = legacy / "pairs.sqlite3"
        with sqlite3.connect(db) as con:
            con.executescript("""
                CREATE TABLE pairs (codex TEXT PRIMARY KEY, claude TEXT UNIQUE NOT NULL, cwd TEXT NOT NULL);
                CREATE TABLE requests (id TEXT PRIMARY KEY, codex TEXT NOT NULL, claude TEXT NOT NULL);
                CREATE TABLE questions (
                    id TEXT PRIMARY KEY, codex TEXT NOT NULL, claude TEXT NOT NULL,
                    form TEXT NOT NULL, answers TEXT, seen REAL NOT NULL, receipt TEXT);
                CREATE TABLE handoffs (
                    codex TEXT NOT NULL, claude TEXT NOT NULL, recipient TEXT NOT NULL,
                    digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(codex,claude,recipient,digest));
                CREATE TABLE streams (sid TEXT PRIMARY KEY, path TEXT NOT NULL, inode INTEGER, pos INTEGER DEFAULT 0);
                CREATE TABLE messages (
                    seq INTEGER PRIMARY KEY, sid TEXT NOT NULL, identity TEXT NOT NULL,
                    role TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(sid, identity));
                CREATE TABLE heartbeat_turns (sid TEXT NOT NULL, reply_id TEXT NOT NULL, PRIMARY KEY(sid, reply_id));
                CREATE TABLE compactions (sid TEXT PRIMARY KEY, marker TEXT NOT NULL, announced INTEGER NOT NULL);
                CREATE TABLE sync_cursor (recipient TEXT PRIMARY KEY, last_seq INTEGER NOT NULL);
                INSERT INTO pairs VALUES ('old-codex','old-claude','/tmp/ws');
                PRAGMA user_version=3;
            """)
        with patch.multiple(pair, ROOT=legacy, DB=db):
            con = pair.database()
            row = con.execute("SELECT host,host_kind,claude FROM pairs").fetchone()
            self.assertEqual(tuple(row), ("old-codex", "codex", "old-claude"))
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 4)
            self.assertTrue(con.execute("SELECT 1 FROM sqlite_master WHERE name='inbox'").fetchone())

    def test_bind_session_start_and_history(self):
        binding = json.loads(self.cli("bind", "--from", "grok", "--peer", self.claude))
        self.assertEqual(binding["host_kind"], "grok")
        self.assertEqual(binding["host"], self.host)
        self.assertEqual(binding["claude"], self.claude)
        event = json.dumps(dict(
            hook_event_name="sessionStart",
            session_id=self.host,
            transcript_path=str(self.transcript),
            cwd=str(self.root),
        ))
        result = json.loads(self.cli("hook", "grok", data=event))
        self.assertEqual(set(result), {"env", "additional_context"})
        self.assertEqual(result["env"]["CCXP_HOST_KIND"], "grok")
        self.assertEqual(result["env"]["CCXP_HOST_ID"], self.host)
        self.assertIn("Paired Claude Code", result["additional_context"])
        history = self.cli("history", self.host, "--limit", "5")
        self.assertIn("hello from grok", history)

    def test_claude_send_queues_inbox_and_stop_delivers(self):
        self.cli("bind", "--from", "grok", "--peer", self.claude)
        out = self.cli("send", "--from", "claude", "--message", "finding")
        self.assertIn("收件箱", out)
        stop = json.loads(self.cli("hook", "grok", data=json.dumps(dict(
            hook_event_name="stop", conversation_id=self.host))))
        self.assertEqual(stop["followup_message"], "[Claude Code → Grok Build] finding")
        empty = self.cli("hook", "grok", data=json.dumps(dict(
            hook_event_name="stop", conversation_id=self.host)))
        self.assertEqual(empty, "")


if __name__ == "__main__":
    unittest.main()
