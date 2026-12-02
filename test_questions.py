import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import pair


class QuestionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Path(tmp.name)
        for attribute, value in (("ROOT", store), ("DB", store / "pairs.sqlite3")):
            mock = patch.object(pair, attribute, value)
            mock.start()
            self.addCleanup(mock.stop)
        env = patch.dict(os.environ, CODEX_THREAD_ID="codex")
        env.start()
        self.addCleanup(env.stop)
        self.form = [{"question": "Pick", "options": [{"label": "A"}, {"label": "B"}]}]
        self.con = pair.database()
        self.addCleanup(self.con.close)
        with self.con:
            self.con.execute("INSERT INTO pairs(host,host_kind,claude,cwd) VALUES (?,?,?,?)",
                             ("codex", "codex", "claude", str(Path.cwd().resolve())))
            self.con.execute("INSERT INTO questions(id,host,claude,form,answers,seen,receipt) VALUES (?,?,?,?,NULL,?,NULL)",
                             ("current", "codex", "claude", json.dumps(self.form), time.time()))

    def test_invalid_choices_and_stale_ids_leave_live_question_open(self):
        for token, choices in (("old", ["2"]), ("current", ["1,2"]), ("current", []),
                               ("current", ["0"]), ("current", ["3"])):
            with self.assertRaises(ValueError):
                pair.question_command(token, choices)
        with redirect_stdout(io.StringIO()) as output:
            pair.question_command()
        self.assertEqual(json.loads(output.getvalue()), [{"id": "current", "questions": self.form}])
        with patch.dict(os.environ, CODEX_THREAD_ID="other"), self.assertRaises(ValueError):
            pair.question_command("current", ["2"])

    def test_only_matching_claude_tool_result_confirms(self):
        with self.con:
            self.con.execute("UPDATE questions SET answers=?", (json.dumps({"Pick": "B"}),))
        event = dict(hook_event_name="PostToolUse", session_id="claude", tool_use_id="call",
                     tool_name="AskUserQuestion", tool_input={"metadata": {"source": "ccxp:current"}},
                     tool_response={"questions": self.form, "answers": {"Pick": "B"}})
        for update in ({"tool_name": "Bash"}, {"tool_name": "ExitPlanMode"}, {"session_id": "other"},
                       {"tool_response": {"answers": {"Pick": "A"}}}, {"agent_id": "child"}):
            pair.question_hook(dict(event, **update))
            self.assertIsNone(self.con.execute("SELECT receipt FROM questions").fetchone()[0])
        pair.question_hook(event)
        self.assertEqual(self.con.execute("SELECT receipt FROM questions").fetchone()[0], "call")

    def test_permission_requests_for_other_tools_produce_no_decision(self):
        for tool in ("Bash", "Edit", "ExitPlanMode", "mcp__example__AskUserQuestion"):
            with redirect_stdout(io.StringIO()) as output:
                pair.question_hook(dict(hook_event_name="PermissionRequest", tool_name=tool))
            self.assertEqual(output.getvalue(), "")


class InstallTest(unittest.TestCase):
    def test_reinstall_with_another_python_merges_registered_hooks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            for side, relative in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json")):
                path = Path(tmp) / relative
                with patch.object(pair.sys, "executable", "/old python/bin/python3"):
                    pair.install(side)
                cfg = json.loads(path.read_bytes())
                unrelated = {"type": "command", "command": "echo 'other hook'"}
                for groups in cfg["hooks"].values():
                    duplicate = dict(groups[0], hooks=[dict(groups[0]["hooks"][0]), unrelated])
                    groups.append(duplicate)
                path.write_text(json.dumps(cfg))
                with patch.object(pair.sys, "executable", "/new python/bin/python3"):
                    pair.install(side)
                    installed = path.read_bytes()
                    pair.install(side)
                self.assertEqual(path.read_bytes(), installed)
                for groups in json.loads(installed)["hooks"].values():
                    handlers = [handler for group in groups for handler in group["hooks"]]
                    self.assertEqual(len(handlers), 2)
                    self.assertTrue(handlers[0]["command"].startswith("'/new python/bin/python3' "))
                    self.assertEqual(handlers[1], unrelated)

    def test_grok_install_writes_hooks_and_skill_link(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)):
            with patch.object(pair.sys, "executable", "/opt/bin/python3"):
                pair.install("grok")
            hooks = json.loads((Path(tmp) / ".cursor/hooks.json").read_text())
            self.assertEqual(hooks["version"], 1)
            for event in ("sessionStart", "beforeSubmitPrompt", "postToolUse", "stop"):
                self.assertIn("hook grok", hooks["hooks"][event][0]["command"])
            skill = Path(tmp) / ".cursor/skills/ccxp"
            self.assertTrue(skill.is_symlink())
            self.assertEqual(skill.resolve(), pair.SCRIPT.parent.resolve())
