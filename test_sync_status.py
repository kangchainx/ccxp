"""Regression tests for scheduled receipts and explicit peer API errors."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pair


class SyncStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.codex, self.claude = str(uuid.uuid4()), str(uuid.uuid4())
        self.cx, self.cc = self.root / "codex.jsonl", self.root / "claude.jsonl"
        self.cx.touch()
        self.cc.touch()
        self.env = dict(os.environ, SESSION_PAIR_DIR=tmp.name, CODEX_THREAD_ID=self.codex,
                        CLAUDE_CODE_SESSION_ID=self.claude)
        with patch.multiple(pair, ROOT=self.root, DB=self.root / "pairs.sqlite3"):
            with pair.database() as con:
                con.execute("INSERT INTO pairs VALUES (?,?,?)", (self.codex, self.claude, str(self.root)))
                for sid, path in [(self.codex, self.cx), (self.claude, self.cc)]:
                    pair.register_stream(con, sid, path)

    def cli(self, *args, data=None):
        return subprocess.check_output([sys.executable, str(pair.SCRIPT), *args], input=data,
                                       text=True, env=self.env, cwd=self.root, timeout=8)

    def hook(self):
        return self.cli("hook", "claude", data=json.dumps(dict(hook_event_name="UserPromptSubmit",
                        cwd=str(self.root), session_id=self.claude, transcript_path=str(self.cc))))

    def event(self, kind, tid, **fields):
        with self.cx.open("a") as out:
            print(json.dumps(dict(type="event_msg", payload=dict(type=kind, turn_id=tid, **fields))), file=out)

    def test_receipts_across_upgrade_and_partial_turns(self):
        receipt = "<heartbeat><automation_id>test</automation_id><decision>NOTIFY</decision><message>news</message></heartbeat>"
        self.event("task_started", "old", turn_attribution={"turn_trigger": "automation_heartbeat_scheduled"})
        self.event("task_complete", "old", last_agent_message="Status update\n" + receipt)
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.execute("INSERT INTO messages(sid,identity,role,body) VALUES (?,?,?,?)",
                        (self.codex, "old/reply", "assistant", "Status update\n" + receipt))
            con.execute("UPDATE streams SET inode=?,pos=? WHERE sid=?",
                        (self.cx.stat().st_ino, self.cx.stat().st_size, self.codex))
            con.execute("INSERT INTO sync_cursor VALUES (?,0)", (self.claude,))
            con.execute("PRAGMA user_version=1")
        self.assertEqual(self.hook(), "")
        for args in ([], ["--after", "0", "--limit", "1"]):
            self.assertEqual(self.cli("history", self.codex, *args), "")
        self.event("task_started", "poll", turn_attribution={"turn_trigger": "automation_heartbeat_scheduled"})
        self.assertEqual(self.hook(), "")
        self.event("task_complete", "poll", last_agent_message="quiet status")
        self.event("task_started", "business", turn_attribution={"turn_trigger": "composer"})
        self.event("task_complete", "business", last_agent_message=receipt)
        ctx = json.loads(self.hook())["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(ctx.count(receipt), 1)  # Identical XML in a business turn is legitimate.
        self.assertNotIn("quiet status", ctx)
        self.assertEqual(self.hook(), "")
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            self.assertIsNone(con.execute("SELECT seq FROM messages WHERE identity='poll/reply'").fetchone())

    def error(self, **overrides):
        return dict({"type": "assistant", "sessionId": self.claude, "uuid": str(uuid.uuid4()),
                     "isApiErrorMessage": True, "apiError": "connection_failed",
                     "timestamp": datetime.now(timezone.utc).isoformat()}, **overrides)

    def test_partial_replayed_foreign_and_sidechain_errors(self):
        old = self.error()
        self.cc.write_text(json.dumps(old) + "\n")
        tail = pair.ClaudeErrorTail(self.claude, self.cc)
        fresh = self.error()
        with self.cc.open("a") as out:
            for bad in (self.error(isSidechain=True), self.error(sessionId=self.codex),
                        self.error(isApiErrorMessage=False)):
                print(json.dumps(bad), file=out)
            out.write(json.dumps(fresh))
        buf = io.StringIO()
        with redirect_stdout(buf):
            tail.poll()
            self.assertEqual(buf.getvalue(), "")
            with self.cc.open("a") as out:
                out.write("\n")
            tail.poll()
            moved = self.cc.with_suffix(".new")
            moved.write_text("\n".join(map(json.dumps, (old, fresh))) + "\n")
            moved.replace(self.cc)
            tail.poll()
        self.assertEqual(buf.getvalue().count("[ccxp 状态]"), 1)

    def test_listener_reports_error_then_accepts_normal_reply(self):
        with subprocess.Popen([sys.executable, "-u", str(pair.SCRIPT), "listen", "--timeout", "7"],
                              env=self.env, cwd=self.root, text=True, stdout=subprocess.PIPE) as listener:
            try:
                self.assertIn("正在接收", listener.stdout.readline())
                with self.cc.open("a") as out:
                    print(json.dumps(self.error()), file=out)
                self.assertIn("connection_failed", listener.stdout.readline())
                self.assertIn("已收到", self.cli("send", "--from", "claude", "--message", "verified"))
                self.assertIn("[Claude Code → Codex] verified", listener.stdout.readline())
            finally:
                listener.kill()


if __name__ == "__main__":
    unittest.main()
