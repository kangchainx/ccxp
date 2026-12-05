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
                con.execute("INSERT INTO pairs(host,host_kind,claude,cwd) VALUES (?,?,?,?)",
                            (self.codex, "codex", self.claude, str(self.root)))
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

    def test_request_wait_survives_progress_old_replies_and_timeout(self):
        request, old = uuid.uuid4().hex, uuid.uuid4().hex
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.executemany("INSERT INTO requests(id,host,claude) VALUES (?,?,?)",
                            [(rid, self.codex, self.claude) for rid in (request, old)])
        self.cli("send", "--from", "claude", "--result-for", old, "--message", "stale result")
        self.cli("send", "--from", "claude", "--progress-for", request, "--message", "checking")
        cli = [sys.executable, str(pair.SCRIPT), "listen", "--resume", request]
        timed = subprocess.run(cli + ["--timeout", "1"], env=self.env, cwd=self.root, capture_output=True,
                               text=True, timeout=5)
        self.assertNotEqual(timed.returncode, 0)
        self.assertIn("listen --resume " + request, timed.stderr)
        self.assertIn(f"[ccxp 进度 {request}] checking", timed.stdout)
        self.assertNotIn("stale result", timed.stdout)
        with subprocess.Popen(cli, env=self.env, cwd=self.root, text=True, stdout=subprocess.PIPE) as listener:
            try:
                self.assertIn("正在接收", listener.stdout.readline())
                self.assertIn("checking", listener.stdout.readline())
                self.cli("send", "--from", "claude", "--message", "unrelated final")
                self.assertIn("[ccxp 其他消息]", listener.stdout.readline())
                self.assertIsNone(listener.poll())
                self.cli("send", "--from", "claude", "--result-for", request, "--message", "verified correction")
                self.assertIn(f"[ccxp 结果 {request}] verified correction", listener.communicate(timeout=5)[0])
                self.assertEqual(listener.returncode, 0)
            finally:
                listener.kill()
        self.assertIn("verified correction", self.cli("listen", "--resume", request, "--timeout", "1"))

    def stub_claude(self, sessions, records=()):
        cli = self.root / "claude"
        cli.write_text("#!/bin/sh\nif [ \"$1\" = agents ]; then cat listing; else cat \"$CCXP_TEST_RELAY\"; fi\n")
        cli.chmod(0o700)
        (self.root / "listing").write_text(json.dumps(sessions))
        relay = self.root / "relay"
        relay.write_text("\n".join(map(json.dumps, records)))
        self.env.update(PATH=str(self.root) + os.pathsep + self.env["PATH"], CCXP_TEST_RELAY=str(relay))

    def failed_listen(self, *args):
        run = subprocess.run([sys.executable, str(pair.SCRIPT), "listen", *args, "--timeout", "10"],
                             env=self.env, cwd=self.root, capture_output=True, text=True, timeout=5)
        self.assertEqual(run.returncode, 1, run.stderr)
        return run

    def test_offline_request_fails_immediately_on_resume(self):
        self.stub_claude([])
        run = self.failed_listen("--request", "review")
        rid = run.stdout.split("]")[0].split()[-1]
        for error in (run.stderr, self.failed_listen("--resume", rid).stderr):
            self.assertIn("请求未发送", error)
            self.assertIn("无法在配对工作区唯一定位", error)

    def test_changed_or_missing_receipt_preserves_request_for_verified_reply(self):
        sessions = [dict(sessionId=self.claude, name="peer", cwd=str(self.root))]
        changed = [{"message": {"content": [{"type": "tool_use", "name": "SendMessage", "id": "call",
                                             "input": {"to": "peer", "message": "altered"}}]}},
                   {"message": {"content": [{"type": "tool_result", "tool_use_id": "call",
                                             "content": '{"success": true}'}]}}]
        for records, reason in ((changed, "正文与原请求不一致"), ([], "未取得")):
            self.stub_claude(sessions, records)
            run = self.failed_listen("--request", "review")
            rid = run.stdout.split("]")[0].split()[-1]
            self.assertIn(reason, run.stderr)
            self.assertIn("核对对端收件内容", run.stderr)
            self.cli("send", "--from", "claude", "--result-for", rid, "--message", "verified")
            self.assertIn(f"[ccxp 结果 {rid}] verified", self.cli("listen", "--resume", rid))

    def test_unlink_stops_active_request_listener(self):
        self.check_pair_change(lambda: self.cli("unlink", self.codex))

    def test_rebind_stops_active_request_listener(self):
        with patch.multiple(pair, ROOT=self.root, DB=self.root / "pairs.sqlite3"), patch.dict(os.environ, self.env), \
                patch.object(pair, "codex_transcript", return_value=self.cx), \
                patch.object(pair, "claude_transcript", return_value=self.cc), redirect_stdout(io.StringIO()):
            self.check_pair_change(lambda: pair.bind("codex", str(uuid.uuid4()), self.root))

    def check_pair_change(self, change):
        rid = uuid.uuid4().hex
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.execute("INSERT INTO requests(id,host,claude) VALUES(?,?,?)", (rid, self.codex, self.claude))
        with subprocess.Popen([sys.executable, str(pair.SCRIPT), "listen", "--resume", rid],
                              env=self.env, cwd=self.root, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as listener:
            try:
                self.assertIn("正在接收", listener.stdout.readline())
                change()
                _, error = listener.communicate(timeout=5)
                self.assertEqual(listener.returncode, 1)
                self.assertIn("请求已失效", error)
                self.assertNotIn("--resume", error)
            finally:
                listener.kill()

    def test_main_and_all_supplements_gate_resume(self):
        root, child, sibling = (uuid.uuid4().hex for _ in range(3))
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.executemany("INSERT INTO requests(id,host,claude) VALUES (?,?,?)",
                            [(r, self.codex, self.claude) for r in (root, child, sibling)])
            con.executemany("INSERT INTO supplements(child,parent) VALUES (?,?)",
                            [(child, root), (sibling, root)])
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli("send", "--from", "codex", "--message", "please reassess")
        self.cli("send", "--from", "claude", "--result-for", root, "--message", "baseline")
        self.cli("send", "--from", "claude", "--result-for", child, "--message", "first correction")
        self.cli("send", "--from", "claude", "--progress-for", sibling, "--message", "investigating")
        self.stub_claude([])
        status = self.cli("status", root)
        self.assertIn("离线", status)
        self.assertIn(sibling + " 进度：investigating", status)
        with self.assertRaises(subprocess.CalledProcessError) as timed:
            self.cli("listen", "--resume", child, "--timeout", "1")
        self.assertIn("baseline", timed.exception.output)
        self.cli("send", "--from", "claude", "--result-for", sibling, "--message", "second correction")
        replay = self.cli("listen", "--resume", root, "--timeout", "1")
        for text in ("baseline", "first correction", "second correction"):
            self.assertIn(text, replay)

    def test_result_does_not_end_host_turn_guard(self):
        self.stub_claude([])
        root = uuid.uuid4().hex
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.execute("INSERT INTO requests(id,host,claude) VALUES (?,?,?)", (root, self.codex, self.claude))
        self.cli("send", "--from", "claude", "--result-for", root, "--message", "baseline")
        self.cli("listen", "--resume", root)
        def send(*flags):
            return subprocess.run([sys.executable, str(pair.SCRIPT), "send", "--from", "codex", *flags,
                                   "--message", "more"], cwd=self.root, env=self.env, capture_output=True, text=True)
        self.assertIn("supplement " + root, send().stderr)
        self.assertIn("唯一定位", send("--notify").stderr)  # passed the guard and attempted delivery
        self.event("task_complete", "first")
        self.assertIn("唯一定位", send().stderr)

    def test_late_supplement_reopens_completed_main_and_reports_offline(self):
        root = uuid.uuid4().hex
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.execute("INSERT INTO requests(id,host,claude) VALUES(?,?,?)", (root, self.codex, self.claude))
        self.cli("send", "--from", "claude", "--result-for", root, "--message", "baseline")
        self.assertIn("baseline", self.cli("listen", "--resume", root))
        self.stub_claude([])
        evidence = "D and E failed independently; reassess."
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli("supplement", root, "--message", evidence)
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            child, = con.execute("SELECT child FROM supplements WHERE parent=?", (root,)).fetchone()
            digest, = con.execute("SELECT digest FROM handoffs WHERE recipient=?", (self.claude,)).fetchone()
        original = self.cli("original", "--for", "claude", digest)
        self.assertIn(child, original)
        self.assertIn(evidence, original)
        self.assertNotIn("[ccxp excerpt", original)
        blocked = self.failed_listen("--resume", root)
        self.assertIn(child, blocked.stderr)
        self.assertIn("受阻", blocked.stderr)
        self.assertIn("离线", self.cli("status", root))

        # Bring the peer online. The relay observes the stored original via the same digest.
        sessions = [dict(sessionId=self.claude, name="peer", cwd=str(self.root))]
        with patch.multiple(pair, ROOT=self.root, DB=self.root / "pairs.sqlite3"), patch.dict(os.environ, self.env):
            with pair.database() as con:
                bound = con.execute("SELECT * FROM pairs").fetchone()
                expected = pair.echo_tag("codex", "claude") + " " + pair.compact_handoff(
                    con, bound, "codex", original.rstrip("\n"), reference=True)
        records = [{"message": {"content": [{"type": "tool_use", "name": "SendMessage", "id": "call",
                    "input": {"to": "peer", "message": expected}}]}},
                   {"message": {"content": [{"type": "tool_result", "tool_use_id": "call",
                    "content": '{"success": true}'}]}}]
        self.stub_claude(sessions, records)
        self.assertIn(child, self.cli("retry-supplement", child))
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli("retry-supplement", child)
        self.cli("send", "--from", "claude", "--result-for", child, "--message", "recovered")
        self.assertIn("recovered", self.cli("listen", "--resume", root))
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 2)

    def test_missing_supplement_receipt_cannot_be_retried(self):
        root = uuid.uuid4().hex
        with sqlite3.connect(self.root / "pairs.sqlite3") as con:
            con.execute("INSERT INTO requests(id,host,claude) VALUES (?,?,?)", (root, self.codex, self.claude))
        self.stub_claude([dict(sessionId=self.claude, name="peer", cwd=str(self.root))])
        with self.assertRaises(subprocess.CalledProcessError) as dispatch:
            self.cli("supplement", root, "--message", "please check")
        child = dispatch.exception.output.split("]")[0].split()[-1]
        with self.assertRaises(subprocess.CalledProcessError):
            self.cli("retry-supplement", child)
        self.cli("send", "--from", "claude", "--result-for", child, "--message", "received")

    def test_codex_receives_wait_instructions_without_new_peer_text(self):
        event = json.dumps(dict(hook_event_name="UserPromptSubmit", cwd=str(self.root),
                                session_id=self.codex, transcript_path=str(self.cx)))
        for _ in range(2):
            output = json.loads(self.cli("hook", "codex", data=event))
            # Only Codex's own format: a second field would inject the same context twice.
            self.assertEqual(set(output), {"hookSpecificOutput"})
            context = output["hookSpecificOutput"]["additionalContext"]
            self.assertIn("listen --request", context)
            self.assertIn("listen --resume ID", context)
            self.assertIn("retest", context)
            self.assertIn("keep this Codex turn open", context)
            self.assertNotIn("Host is", context)


if __name__ == "__main__":
    unittest.main()
