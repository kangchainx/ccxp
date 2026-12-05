#!/usr/bin/env python3
"""Link one Codex or Grok Build host session with one Claude Code session on this Mac."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(os.environ.get("SESSION_PAIR_DIR", Path.home() / ".local/share/codex-claude-pair"))
DB = ROOT / "pairs.sqlite3"
SCRIPT = Path(__file__).resolve()
HISTORY_BYTES = 9000
HOST_KINDS = ("codex", "grok")
SIDES = ("codex", "grok", "claude")
HOST_LABELS = {"codex": "Codex", "grok": "Grok Build", "claude": "Claude Code"}


def database():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    con = sqlite3.connect(DB, timeout=5)
    con.row_factory = sqlite3.Row
    con.executescript("""
        CREATE TABLE IF NOT EXISTS pairs (
            host TEXT PRIMARY KEY, host_kind TEXT NOT NULL CHECK(host_kind IN ('codex','grok')),
            claude TEXT UNIQUE NOT NULL, cwd TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY, host TEXT NOT NULL, claude TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS request_turns (
            host TEXT PRIMARY KEY, root TEXT NOT NULL, path TEXT NOT NULL, offset INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS supplements (
            child TEXT PRIMARY KEY, parent TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS supplements_by_parent ON supplements(parent);
        CREATE TABLE IF NOT EXISTS request_replies (
            seq INTEGER PRIMARY KEY, request TEXT NOT NULL, final INTEGER NOT NULL, body TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS replies_by_request ON request_replies(request,seq);
        CREATE TABLE IF NOT EXISTS questions (
            id TEXT PRIMARY KEY, host TEXT NOT NULL, claude TEXT NOT NULL,
            form TEXT NOT NULL, answers TEXT, seen REAL NOT NULL, receipt TEXT
        );
        CREATE TABLE IF NOT EXISTS handoffs (
            host TEXT NOT NULL, claude TEXT NOT NULL, recipient TEXT NOT NULL,
            digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(host,claude,recipient,digest)
        );
        CREATE TABLE IF NOT EXISTS inbox (
            seq INTEGER PRIMARY KEY, host TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS streams (
            sid TEXT PRIMARY KEY, path TEXT NOT NULL, inode INTEGER, pos INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS compactions (
            sid TEXT PRIMARY KEY, marker TEXT NOT NULL, announced INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sync_cursor (
            recipient TEXT PRIMARY KEY, last_seq INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            seq INTEGER PRIMARY KEY, sid TEXT NOT NULL, identity TEXT NOT NULL,
            role TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(sid, identity)
        );
        CREATE TABLE IF NOT EXISTS heartbeat_turns (
            sid TEXT NOT NULL, reply_id TEXT NOT NULL, PRIMARY KEY(sid, reply_id)
        );
        CREATE VIEW IF NOT EXISTS business_messages AS
            SELECT m.* FROM messages m WHERE NOT EXISTS (
                SELECT 1 FROM heartbeat_turns h WHERE h.sid=m.sid AND h.reply_id=m.identity
            );
        CREATE INDEX IF NOT EXISTS messages_sid_seq ON messages(sid, seq);
    """)
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version < 4:
        with con:
            con.execute("BEGIN IMMEDIATE")
            version = con.execute("PRAGMA user_version").fetchone()[0]
            cols = {r["name"] for r in con.execute("PRAGMA table_info(pairs)")}
            if version < 4 and "host" in cols and "codex" not in cols:
                if version < 2:
                    con.execute("UPDATE streams SET inode=NULL,pos=0 WHERE sid IN (SELECT host FROM pairs)")
                    rows = con.execute("""SELECT m.sid,m.identity,m.body,s.path FROM messages m
                        JOIN pairs p ON p.host=m.sid LEFT JOIN streams s ON s.sid=m.sid
                        WHERE m.role='assistant' AND m.identity LIKE '%/reply' AND m.body LIKE '%<heartbeat>%'""")
                    for row in rows:
                        if row["path"] and Path(row["path"]).is_file():
                            continue
                        if re.fullmatch(r"\s*<heartbeat>\s*<automation_id>[^<>]+</automation_id>\s*"
                                        r"<decision>(?:DONT_NOTIFY|NOTIFY)</decision>\s*"
                                        r"<message>.+?</message>\s*</heartbeat>\s*", row["body"], re.S):
                            con.execute("INSERT OR IGNORE INTO heartbeat_turns VALUES (?,?)",
                                        (row["sid"], row["identity"]))
                if "unsent_reason" not in {r["name"] for r in con.execute("PRAGMA table_info(requests)")}:
                    con.execute("ALTER TABLE requests ADD COLUMN unsent_reason TEXT")
                con.execute("""CREATE TABLE IF NOT EXISTS inbox (
                    seq INTEGER PRIMARY KEY, host TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL)""")
                con.execute("PRAGMA user_version=4")
            elif "codex" in cols:
                if version == 0:
                    con.execute("UPDATE streams SET inode=NULL,pos=0 WHERE sid IN (SELECT claude FROM pairs)")
                if version < 2:
                    con.execute("UPDATE streams SET inode=NULL,pos=0 WHERE sid IN (SELECT codex FROM pairs)")
                    rows = con.execute("""SELECT m.sid,m.identity,m.body,s.path FROM messages m
                        JOIN pairs p ON p.codex=m.sid LEFT JOIN streams s ON s.sid=m.sid
                        WHERE m.role='assistant' AND m.identity LIKE '%/reply' AND m.body LIKE '%<heartbeat>%'""")
                    for row in rows:
                        if row["path"] and Path(row["path"]).is_file():
                            continue
                        if re.fullmatch(r"\s*<heartbeat>\s*<automation_id>[^<>]+</automation_id>\s*"
                                        r"<decision>(?:DONT_NOTIFY|NOTIFY)</decision>\s*"
                                        r"<message>.+?</message>\s*</heartbeat>\s*", row["body"], re.S):
                            con.execute("INSERT OR IGNORE INTO heartbeat_turns VALUES (?,?)",
                                        (row["sid"], row["identity"]))
                if "unsent_reason" not in {r["name"] for r in con.execute("PRAGMA table_info(requests)")}:
                    con.execute("ALTER TABLE requests ADD COLUMN unsent_reason TEXT")
                con.execute("""CREATE TABLE pairs_v4 (
                    host TEXT PRIMARY KEY, host_kind TEXT NOT NULL CHECK(host_kind IN ('codex','grok')),
                    claude TEXT UNIQUE NOT NULL, cwd TEXT NOT NULL)""")
                con.execute("""INSERT INTO pairs_v4(host,host_kind,claude,cwd)
                               SELECT codex,'codex',claude,cwd FROM pairs""")
                con.execute("DROP TABLE pairs")
                con.execute("ALTER TABLE pairs_v4 RENAME TO pairs")
                for table in ("requests", "questions", "handoffs"):
                    cols = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
                    if "codex" in cols:
                        con.execute(f"ALTER TABLE {table} RENAME COLUMN codex TO host")
                con.execute("""CREATE TABLE IF NOT EXISTS inbox (
                    seq INTEGER PRIMARY KEY, host TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL)""")
                con.execute("PRAGMA user_version=4")
    return con


def content(blocks):
    return "\n".join(b["text"] for b in blocks if b.get("type") == "text" and b.get("text"))


def side_label(side):
    return HOST_LABELS[side]


def echo_tag(source, destination):
    return f"[{side_label(source)} → {side_label(destination)}]"


def env_for_side(side):
    if side == "codex":
        return "CODEX_THREAD_ID"
    if side == "grok":
        return "CCXP_HOST_ID"
    return "CLAUDE_CODE_SESSION_ID"


def current_side_id(side):
    if side == "grok":
        return os.environ.get("CCXP_HOST_ID") or os.environ.get("CURSOR_CONVERSATION_ID")
    return os.environ.get(env_for_side(side))


def visible(side, record):
    if side == "codex":
        p = record.get("payload", {})
        if record.get("type") != "event_msg":
            return
        item = p.get("item", {})
        if p.get("type") == "item_completed" and item.get("type") == "UserMessage":
            return item["id"], "user", content(item["content"])
        if p.get("type") == "task_complete":
            return p["turn_id"] + "/reply", "assistant", p.get("last_agent_message")
        return
    if side == "grok":
        if record.get("type") == "turn_ended":
            return
        role = record.get("role")
        message = record.get("message") or {}
        blocks = message.get("content", [])
        if role not in ("user", "assistant"):
            return
        if isinstance(blocks, list):
            texts = []
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    texts.append(block["text"])
                elif isinstance(block, dict) and block.get("type") == "tool_use":
                    continue
            value = "\n".join(texts)
        elif isinstance(blocks, str):
            value = blocks
        else:
            return
        if not value.strip():
            return
        identity = record.get("uuid") or hashlib.sha256(value.encode()).hexdigest()
        return identity, role, value
    if any(record.get(flag) for flag in (
        "isMeta", "isSidechain", "isCompactSummary", "isVisibleInTranscriptOnly",
        "isApiErrorMessage", "sourceToolAssistantUUID",
    )):
        return
    m = record.get("message", {})
    blocks = m.get("content", [])
    if record.get("type") == "user" and not record.get("toolUseResult"):
        if isinstance(blocks, list) and any(b.get("type") in ("tool_result", "tool_use") for b in blocks):
            return
        value = blocks if isinstance(blocks, str) else content(blocks)
        if value.lstrip().startswith(("<local-command-", "<command-name>", "<system-reminder>", "<task-notification>")):
            return
        return record["uuid"], "user", value
    if record.get("type") == "assistant" and m.get("stop_reason") in ("end_turn", "stop_sequence"):
        return record["uuid"], "assistant", content(blocks)


def register_stream(con, sid, path):
    con.execute("""INSERT INTO streams(sid,path) VALUES (?,?) ON CONFLICT(sid)
        DO UPDATE SET path=excluded.path, inode=NULL, pos=0 WHERE path!=excluded.path""", (sid, str(path)))


def collect(con, side, sid):
    stream = con.execute("SELECT * FROM streams WHERE sid=?", (sid,)).fetchone()
    if not stream:
        return
    path = Path(stream["path"])
    if not path.is_file():
        return
    with path.open("rb") as src:
        st = os.fstat(src.fileno())
        if st.st_ino == stream["inode"] and st.st_size == stream["pos"]:
            return
        if st.st_ino == stream["inode"] and st.st_size >= stream["pos"]:
            src.seek(stream["pos"])
        end = src.tell()
        compaction = None
        for line in src:
            if not line.endswith(b"\n"):
                break
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                print(f"Skipping invalid {side} transcript record at byte {end}", file=sys.stderr)
                end = src.tell()
                continue
            if ((side == "codex" and record.get("type") == "compacted")
                    or (side == "claude" and record.get("type") == "system"
                        and record.get("subtype") == "compact_boundary" and not record.get("isSidechain"))):
                compaction = record.get("uuid") or record.get("timestamp") or str(end)
            if side == "claude" and (record.get("isCompactSummary") or record.get("isVisibleInTranscriptOnly")):
                con.execute("DELETE FROM messages WHERE sid=? AND identity=?", (sid, record.get("uuid")))
            if side == "codex" and record.get("type") == "event_msg":
                payload = record.get("payload", {})
                if (payload.get("type") == "task_started" and payload.get("turn_id")
                        and (payload.get("turn_attribution") or {}).get("turn_trigger")
                        == "automation_heartbeat_scheduled"):
                    con.execute("INSERT OR IGNORE INTO heartbeat_turns VALUES (?,?)",
                                (sid, payload["turn_id"] + "/reply"))
                if payload.get("type") == "task_complete" and con.execute(
                    "SELECT 1 FROM heartbeat_turns WHERE sid=? AND reply_id=?",
                    (sid, payload["turn_id"] + "/reply"),
                ).fetchone():
                    end = src.tell()
                    continue
            event = visible(side, record)
            if event and event[2]:
                con.execute("INSERT OR IGNORE INTO messages(sid,identity,role,body) VALUES (?,?,?,?)",
                            (sid, *event))
            end = src.tell()
        if compaction is not None:
            con.execute("""INSERT INTO compactions VALUES (?,?,0) ON CONFLICT(sid)
                DO UPDATE SET marker=excluded.marker, announced=0 WHERE marker != excluded.marker""",
                (sid, compaction))
        con.execute("UPDATE streams SET pos=?,inode=? WHERE sid=?", (end, st.st_ino, sid))


def sync_header(con, pair, side, sid, peer, peer_id, force=False):
    restore = con.execute("SELECT 1 FROM compactions WHERE sid=? AND announced=0", (sid,)).fetchone()
    cursor = con.execute("SELECT last_seq FROM sync_cursor WHERE recipient=?", (sid,)).fetchone()
    previous = cursor["last_seq"] if cursor else 0
    latest = con.execute("SELECT max(seq) FROM messages WHERE sid=?", (peer_id,)).fetchone()[0] or 0
    host_kind = pair["host_kind"]
    if side == "claude" and cursor and latest <= previous and not restore and not force:
        return None, latest, restore
    if side in HOST_KINDS and cursor and latest <= previous and not restore and not force and side != "codex":
        # Codex always refreshes waiting instructions; Grok only when there is new peer text.
        if not force:
            return None, latest, restore

    # Skip deliveries that this side itself sent into the peer transcript.
    if peer == "claude":
        echo = echo_tag(host_kind, "claude")
    else:
        echo = echo_tag("claude", host_kind)
    rows = con.execute("""SELECT seq,role,body FROM business_messages
        WHERE sid=? AND seq>? AND NOT (role='user' AND substr(ltrim(body),1,?)=?)
        ORDER BY seq DESC""", (peer_id, previous, len(echo), echo))
    parts = []
    remaining = HISTORY_BYTES
    recover_through = None
    for row in rows:
        line = json.dumps(dict(row), ensure_ascii=False)
        encoded = line.encode()
        if len(encoded) + 1 > remaining:
            if recover_through is None:
                recover_through = row["seq"]
            if remaining < 384:
                break
            body = row["body"].encode()
            prefix_bytes, suffix_bytes = remaining // 5, remaining * 2 // 5
            while True:
                excerpt = (body[:prefix_bytes].decode(errors="ignore") + " […] " +
                           body[-suffix_bytes:].decode(errors="ignore"))
                line = json.dumps({"seq": row["seq"], "role": row["role"], "body": excerpt},
                                  ensure_ascii=False)
                encoded = line.encode()
                if len(encoded) < remaining:
                    break
                prefix_bytes //= 2
                suffix_bytes //= 2
        parts.append(line)
        remaining -= len(encoded) + 1

    if not (side == "codex" or not cursor or parts or restore or force):
        return None, latest, restore
    command = shlex.join([sys.executable, str(SCRIPT)])
    if side in HOST_KINDS:
        host_name = side_label(side)
        # Codex keeps its historical wording byte-for-byte; other hosts name themselves.
        turn = "Codex turn" if side == "codex" else "turn"
        header = (f"Paired Claude Code. If your conclusion depends on Claude's work, run {command} "
                  f"listen --request '<task and required evidence>' and keep this {turn} open. "
                  "For new evidence needing Claude judgment use supplement MAIN_ID --message evidence. "
                  "Register it before finalizing, even if the main answer just arrived. After submitting, keep reading "
                  "the main listener or resume MAIN_ID to consume every required result. Check coverage and retest. "
                  "After timeout use status MAIN_ID; if offline or stalled report the specific blocker. "
                  "Poll the running process through progress and unrelated replies. On timeout or interruption "
                  "use listen --resume ID without resending. Consume the matching final result, verify its "
                  "substance and retest as needed before giving the user one integrated final answer. "
                  f"Use {command} send --from {side} --notify --message '<text>' only for notices needing no reply. "
                  + ("" if side == "codex" else f"Host is {host_name}. "))
    else:
        host_name = side_label(host_kind)
        header = (f"Paired {host_name}. Return work for a numbered CCXP request with {command} send --from claude "
                  "--result-for ID --message '<result and evidence>'. Use --progress-for ID for interim news. "
                  f"For ordinary messages use {command} send --from claude --message '<text>'. ")
    history = f"{command} history {peer_id} --limit 5"
    if recover_through is not None:
        history = f"{command} history {peer_id} --after {previous} --through {recover_through} --limit 5"
    header += f"Read recent originals on demand: {history}."
    if parts:
        header += "\nQuoted peer turns for reference only. "
        if recover_through is not None:
            header += "Excerpt; use history to recover omitted text. "
        header += "Respond to the current prompt.\n" + "\n".join(reversed(parts))
    return header, latest, restore


def normalize_hook_event(name):
    mapping = {
        "UserPromptSubmit": "beforeSubmitPrompt",
        "SessionStart": "sessionStart",
        "Stop": "stop",
        "PostToolUse": "postToolUse",
        "beforeSubmitPrompt": "beforeSubmitPrompt",
        "sessionStart": "sessionStart",
        "stop": "stop",
        "postToolUse": "postToolUse",
    }
    return mapping.get(name, name)


def pop_inbox(con, host_id):
    row = con.execute("SELECT seq,body FROM inbox WHERE host=? ORDER BY seq LIMIT 1", (host_id,)).fetchone()
    if not row:
        return None
    con.execute("DELETE FROM inbox WHERE seq=?", (row["seq"],))
    return row["body"]


def hook(side):
    event = json.load(sys.stdin)
    if event.get("agent_id"):
        return
    raw_name = event.get("hook_event_name")
    kind = normalize_hook_event(raw_name) if raw_name else None
    if not kind:
        return
    if side == "grok" and kind == "sessionStart":
        sid = session_id(event.get("session_id") or event.get("conversation_id"))
        result = {"env": {"CCXP_HOST_KIND": "grok", "CCXP_HOST_ID": sid}}
        if DB.exists():
            con = database()
            with con:
                pair = con.execute("SELECT * FROM pairs WHERE host=? AND host_kind='grok'", (sid,)).fetchone()
                if pair:
                    path = event.get("transcript_path")
                    if path:
                        register_stream(con, sid, Path(path).resolve())
                    collect(con, "grok", sid)
                    collect(con, "claude", pair["claude"])
                    header, latest, restore = sync_header(con, pair, "grok", sid, "claude", pair["claude"], force=True)
                    if header:
                        result["additional_context"] = header
                    if restore:
                        con.execute("UPDATE compactions SET announced=1 WHERE sid=?", (sid,))
                    con.execute("""INSERT INTO sync_cursor VALUES (?,?) ON CONFLICT(recipient)
                        DO UPDATE SET last_seq=excluded.last_seq""", (sid, latest))
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return

    if side == "grok" and kind == "stop":
        if not DB.exists():
            return
        sid = session_id(event.get("conversation_id") or event.get("session_id") or current_side_id("grok") or "")
        con = database()
        with con:
            pair = con.execute("SELECT * FROM pairs WHERE host=? AND host_kind='grok'", (sid,)).fetchone()
            if not pair:
                return
            body = pop_inbox(con, sid)
        if body:
            print(json.dumps({"followup_message": body}, ensure_ascii=False), flush=True)
        return

    if side == "grok" and kind == "postToolUse":
        if not DB.exists():
            return
        sid = session_id(event.get("conversation_id") or event.get("session_id") or current_side_id("grok") or "")
        con = database()
        with con:
            con.execute("BEGIN IMMEDIATE")
            pair = con.execute("SELECT * FROM pairs WHERE host=? AND host_kind='grok'", (sid,)).fetchone()
            if not pair:
                return
            path = event.get("transcript_path")
            if path:
                register_stream(con, sid, Path(path).resolve())
            collect(con, "grok", sid)
            collect(con, "claude", pair["claude"])
            parts = []
            inbox_body = pop_inbox(con, sid)
            if inbox_body:
                parts.append(inbox_body)
            header, latest, restore = sync_header(con, pair, "grok", sid, "claude", pair["claude"])
            if header:
                parts.append(header)
            if not parts:
                return
            if restore:
                con.execute("UPDATE compactions SET announced=1 WHERE sid=?", (sid,))
            con.execute("""INSERT INTO sync_cursor VALUES (?,?) ON CONFLICT(recipient)
                DO UPDATE SET last_seq=excluded.last_seq""", (sid, latest))
            print(json.dumps({"additional_context": "\n\n".join(parts)}, ensure_ascii=False), flush=True)
        return

    # Prompt-submit sync for Codex, Claude, and Grok (Claude-compat or native).
    if kind not in ("beforeSubmitPrompt",) and raw_name != "UserPromptSubmit":
        return
    if not DB.exists():
        return
    con = database()
    if side == "grok":
        sid = session_id(event.get("session_id") or event.get("conversation_id") or "")
    else:
        sid = event["session_id"] if "session_id" in event else session_id(
            event.get("conversation_id") or current_side_id(side) or "")
    peer = "claude" if side in HOST_KINDS else None
    with con:
        con.execute("BEGIN IMMEDIATE")
        if side in HOST_KINDS:
            pair = con.execute("SELECT * FROM pairs WHERE host=? AND host_kind=?", (sid, side)).fetchone()
            peer_id = pair["claude"] if pair else None
        else:
            pair = con.execute("SELECT * FROM pairs WHERE claude=?", (sid,)).fetchone()
            peer = pair["host_kind"] if pair else None
            peer_id = pair["host"] if pair else None
        cwd = event.get("cwd") or (event.get("workspace_roots") or [None])[0]
        if not pair or (cwd and not in_paired_workspace(pair, cwd)):
            return
        path = event.get("transcript_path")
        if path:
            register_stream(con, sid, Path(path).resolve())
        collect(con, side, sid)
        collect(con, peer, peer_id)
        header, latest, restore = sync_header(con, pair, side, sid, peer, peer_id)
        if header:
            # Emit one host's format only; emitting both fields would inject the context twice.
            if side == "grok":
                result = {"continue": True, "additional_context": header}
            else:
                result = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                                 "additionalContext": header}}
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if restore:
            con.execute("UPDATE compactions SET announced=1 WHERE sid=?", (sid,))
        con.execute("""INSERT INTO sync_cursor VALUES (?,?) ON CONFLICT(recipient)
            DO UPDATE SET last_seq=excluded.last_seq""", (sid, latest))


def session_id(raw):
    try:
        return str(uuid.UUID(raw))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Session ID 必须是完整的 UUID。") from None


def codex_transcript(sid, cwd):
    root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "sessions"
    files = list(root.glob(f"*/*/*/*-{sid}.jsonl"))
    if len(files) != 1:
        raise ValueError(f"未找到唯一的本机 Codex 会话记录：{sid}")
    with files[0].open("rb") as src:
        record = json.loads(src.readline())
    meta = record.get("payload", {})
    if record.get("type") != "session_meta" or meta.get("id") != sid or Path(meta["cwd"]).resolve() != cwd:
        raise ValueError("Codex 会话 ID 或工作区不匹配。")
    return files[0]


def claude_transcript(sid, cwd):
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
    files = list((root / "projects").glob(f"*/{sid}.jsonl"))
    if len(files) > 1:
        raise ValueError("此 Claude Code ID 对应多份本机记录，无法唯一确认。")
    if files:
        with files[0].open("rb") as src:
            for line in src:
                if not line.endswith(b"\n"):
                    break
                record = json.loads(line)
                if record.get("sessionId") == sid and record.get("cwd") and not record.get("isSidechain"):
                    if Path(record["cwd"]).resolve() != cwd:
                        raise ValueError("Claude Code 会话属于其他工作区。")
                    return files[0]
    for registry in (root / "sessions").glob("*.json"):
        try:
            live = json.loads(registry.read_bytes())
            if live.get("sessionId") != sid or Path(live["cwd"]).resolve() != cwd:
                continue
            pid = int(registry.stem)
            if pid <= 0 or live.get("pid") != pid:
                continue
            os.kill(pid, 0)
            return files[0] if files else None
        except (KeyError, ValueError, OSError):
            continue
    raise ValueError(f"未找到此工作区的 Claude Code 会话：{sid}。请核对 ID 和工作目录。")


def cursor_project_slug(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd.resolve())).strip("-")


def grok_transcript(sid, cwd, hint=None, create=False):
    if hint:
        path = Path(hint).resolve()
        if path.is_file():
            return path
    root = Path(os.environ.get("CURSOR_PROJECTS_DIR", Path.home() / ".cursor" / "projects"))
    slug = cursor_project_slug(cwd)
    direct = root / slug / "agent-transcripts" / sid / f"{sid}.jsonl"
    if direct.is_file():
        return direct
    matches = list(root.glob(f"*/agent-transcripts/{sid}/{sid}.jsonl"))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        preferred = [p for p in matches if p.parts[-4] == slug]
        if len(preferred) == 1:
            return preferred[0]
        raise ValueError(f"此 Grok Build 会话对应多份本机记录，无法唯一确认：{sid}")
    if create:
        # Allow binding a brand-new Grok Build conversation before the first turn is flushed.
        direct.parent.mkdir(parents=True, exist_ok=True)
        if not direct.exists():
            direct.touch()
        return direct
    raise ValueError(f"未找到此工作区的 Grok Build 会话：{sid}。请核对 conversation ID。")


def detect_host_kind(sid, cwd):
    try:
        codex_transcript(sid, cwd)
        return "codex"
    except ValueError:
        pass
    try:
        grok_transcript(sid, cwd)
        return "grok"
    except ValueError:
        pass
    raise ValueError(f"无法识别对端宿主会话：{sid}。请提供 Codex thread ID 或 Grok Build conversation ID。")


def host_transcript(kind, sid, cwd, hint=None):
    if kind == "codex":
        return codex_transcript(sid, cwd)
    return grok_transcript(sid, cwd, hint, create=True)


def in_paired_workspace(pair, cwd=None):
    """A bound session can run commands in another worktree of its own repository."""
    if not pair:
        return False
    cwd = Path(cwd or Path.cwd()).resolve()
    bound = Path(pair["cwd"]).resolve()
    if cwd == bound:
        return True

    def common_dir(path):
        found = subprocess.run(["git", "-C", str(path), "rev-parse", "--git-common-dir"],
                               capture_output=True, text=True,
                               env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
        return (path / found.stdout.strip()).resolve() if found.returncode == 0 else None

    common = common_dir(bound)
    return common is not None and common_dir(cwd) == common


def remove_pair(con, row):
    host = row["host"]
    con.execute("DELETE FROM request_turns WHERE host=?", (host,))
    con.execute("DELETE FROM supplements WHERE parent IN (SELECT id FROM requests WHERE host=?)", (host,))
    con.execute("DELETE FROM request_replies WHERE request IN (SELECT id FROM requests WHERE host=?)", (host,))
    con.execute("DELETE FROM requests WHERE host=?", (host,))
    con.execute("DELETE FROM questions WHERE host=? AND claude=?", (host, row["claude"]))
    con.execute("DELETE FROM handoffs WHERE host=? AND claude=?", (host, row["claude"]))
    con.execute("DELETE FROM inbox WHERE host=?", (host,))
    con.execute("DELETE FROM sync_cursor WHERE recipient IN (?,?)", (host, row["claude"]))
    for table in ("streams", "messages", "compactions", "heartbeat_turns"):
        con.execute(f"DELETE FROM {table} WHERE sid IN (?,?)", (host, row["claude"]))
    con.execute("DELETE FROM pairs WHERE host=?", (host,))


def bind_result(host_id, host_kind, claude_id, cwd):
    payload = {"host": host_id, "host_kind": host_kind, "claude": claude_id, "workspace": str(cwd)}
    if host_kind == "codex":
        payload["codex"] = host_id
    return payload


def bind(side, other, cwd, replace_peer_of=None, peer_kind=None):
    cwd = cwd.resolve()
    if side in HOST_KINDS:
        host_kind = side
        current = current_side_id(side)
        if not current:
            raise ValueError(f"当前客户端缺少 {env_for_side(side)}。请从该会话内调用 skill。")
        host_id, claude_id = session_id(current), session_id(other)
        if host_id == claude_id:
            raise ValueError("两个客户端的 ID 相同，本地索引无法区分，请选择不同的会话。")
        hpath = host_transcript(host_kind, host_id, cwd)
        apath = claude_transcript(claude_id, cwd)
        peer = "claude"
        current_key, other_key = "host", "claude"
        current_id, other_id = host_id, claude_id
    elif side == "claude":
        current = current_side_id("claude")
        if not current:
            raise ValueError("当前客户端缺少 CLAUDE_CODE_SESSION_ID。请从该会话内调用 skill。")
        claude_id, host_id = session_id(current), session_id(other)
        if claude_id == host_id:
            raise ValueError("两个客户端的 ID 相同，本地索引无法区分，请选择不同的会话。")
        host_kind = peer_kind or detect_host_kind(host_id, cwd)
        hpath = host_transcript(host_kind, host_id, cwd)
        apath = claude_transcript(claude_id, cwd)
        peer = "host"
        current_key, other_key = "claude", "host"
        current_id, other_id = claude_id, host_id
    else:
        raise ValueError(f"未知侧：{side}")

    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM pairs WHERE host=? OR claude=?", (claude_id, host_id)).fetchone():
            raise ValueError("该 ID 还被另一种客户端使用，无法唯一识别。")
        target = con.execute(f"SELECT * FROM pairs WHERE {peer}=?", (other_id,)).fetchone()
        if target:
            mine = target["host"] if current_key == "host" else target["claude"]
            if mine != current_id:
                previous = mine
                if previous != replace_peer_of:
                    raise ValueError(f"对方已绑定另一个会话 {previous}。更换前需确认解除这一对。")
                remove_pair(con, target)
        own = con.execute(f"SELECT * FROM pairs WHERE {current_key}=?", (current_id,)).fetchone()
        if own:
            linked = own["claude"] if current_key == "host" else own["host"]
            if linked != other_id:
                remove_pair(con, own)
        con.execute("INSERT OR IGNORE INTO pairs(host,host_kind,claude,cwd) VALUES (?,?,?,?)",
                    (host_id, host_kind, claude_id, str(cwd)))
        # Rebinding the same IDs should refresh host_kind/cwd.
        con.execute("UPDATE pairs SET host_kind=?, cwd=? WHERE host=?", (host_kind, str(cwd), host_id))
        register_stream(con, host_id, hpath)
        if apath:
            register_stream(con, claude_id, apath)
    print(json.dumps(bind_result(host_id, host_kind, claude_id, cwd), ensure_ascii=False))


def create_peer(side, cwd):
    if side == "claude":
        # Creating a brand-new Grok Build chat is not supported; Claude still creates Codex.
        host_side = "codex"
    elif side in HOST_KINDS:
        host_side = side
    else:
        raise ValueError(f"未知侧：{side}")
    if side == "grok" or (side in HOST_KINDS):
        current = current_side_id(side)
        variable = env_for_side(side)
    else:
        current = current_side_id("claude")
        variable = "CLAUDE_CODE_SESSION_ID"
    if not current:
        raise ValueError(f"请从当前客户端调用，缺少 {variable}。")
    if side in HOST_KINDS:
        host_transcript(side, session_id(current), cwd)
    else:
        claude_transcript(session_id(current), cwd)
    child_env = os.environ.copy()
    for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "CCXP_HOST_ID", "CURSOR_CONVERSATION_ID"):
        child_env.pop(key, None)

    peer = None
    prompt = "初始化 ccxp 配对会话。仅回复「就绪」，不调用工具，不修改文件。"
    name = None
    if side in HOST_KINDS:
        name = "ccxp-" + uuid.uuid4().hex
        args = ["claude", "--bg", "--name", name, prompt]
    else:
        args = ["codex", "exec", "--json", "--skip-git-repo-check", prompt]
    try:
        done = subprocess.run(args, env=child_env, cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"对端启动超时。请先核对已创建的会话再重试。{name or ''}") from exc
    if side == "claude":
        for line in done.stdout.splitlines():
            event = json.loads(line)
            if event.get("type") == "thread.started":
                peer = session_id(event["thread_id"])
                break
    if done.returncode or (side == "claude" and not peer):
        raise ValueError(f"对端初始化未完成。{peer or ''} {done.stderr.strip()[-400:]}")
    if side in HOST_KINDS:
        for _ in range(30):
            result = subprocess.run(["claude", "agents", "--json"], cwd=cwd, env=child_env,
                                    capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                matches = [agent for agent in json.loads(result.stdout) if agent.get("name") == name
                           and Path(agent["cwd"]).resolve() == cwd]
                if len(matches) == 1:
                    peer = session_id(matches[0]["sessionId"])
                    try:
                        claude_transcript(peer, cwd)
                    except ValueError:
                        pass
                    else:
                        break
            time.sleep(0.5)
        else:
            raise ValueError(f"Claude Code 尚未在当前工作区就绪。请核对 {name}（{peer or 'ID 待注册'}）再绑定。")
    try:
        if side in HOST_KINDS:
            bind(side, peer, cwd)
        else:
            bind("claude", peer, cwd, peer_kind=host_side)
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise ValueError(f"新会话 {peer} 已创建，绑定失败：{exc}") from exc


def original_command(side, digest, *interval):
    command = [sys.executable, str(SCRIPT), "original", "--for", side, digest]
    if interval:
        start, end = interval
        command += ["--start", str(start), "--end", str(end)]
    if "SESSION_PAIR_DIR" in os.environ:
        command = ["env", "SESSION_PAIR_DIR=" + str(ROOT.resolve()), *command]
    return shlex.join(command)


def compact_handoff(con, pair, side, text, *, reference=False):
    raw = text.encode()
    if len(raw) <= HISTORY_BYTES and not reference:
        return text
    peer = "claude" if side in HOST_KINDS else pair["host_kind"]
    digest = hashlib.sha256(raw).hexdigest()
    recipient = pair["claude"] if peer == "claude" else pair["host"]
    con.execute("INSERT OR IGNORE INTO handoffs VALUES (?,?,?,?,?)",
                (pair["host"], pair["claude"], recipient, digest, text))
    if peer == "claude":
        return (f"Read the paired handoff and act on it. Run this command from the paired workspace: "
                f"cd {shlex.quote(pair['cwd'])} && {original_command(peer, digest)}")
    return handoff_excerpt(text, peer, digest)


def handoff_excerpt(text, peer, digest):
    raw = text.encode()
    head = raw[:1200].decode(errors="ignore")
    tail = raw[-1800:].decode(errors="ignore")
    command = original_command(peer, digest, len(head), len(text) - len(tail))
    return (f"[ccxp excerpt. The middle is omitted. If required instructions or evidence are missing, "
            f"retrieve them yourself before acting: {command}]\n{head}\n[…]\n{tail}")


def read_original(args):
    variable = env_for_side(args.side)
    current = current_side_id(args.side)
    if args.side in HOST_KINDS:
        row = database().execute("""SELECT h.body,p.cwd FROM handoffs h JOIN pairs p
            ON p.host=h.host AND p.claude=h.claude WHERE p.host=? AND p.host_kind=? AND h.recipient=p.host
            AND h.digest=?""", (current, args.side, args.digest)).fetchone()
    else:
        row = database().execute("""SELECT h.body,p.cwd FROM handoffs h JOIN pairs p
            ON p.host=h.host AND p.claude=h.claude WHERE p.claude=? AND h.recipient=p.claude
            AND h.digest=?""", (current, args.digest)).fetchone()
    if not in_paired_workspace(row):
        raise ValueError("当前配对会话没有这份交接原文。")
    if args.start is None and args.end is None:
        body = row["body"]
        print(body if len(body.encode()) <= HISTORY_BYTES else handoff_excerpt(body, args.side, args.digest))
        return
    if args.start is None or args.end is None or not 0 <= args.start < args.end <= len(row["body"]):
        raise ValueError("原文区间无效。")
    stop = min(args.start + 1800, args.end)
    print(row["body"][args.start:stop])
    if stop < args.end:
        print("Next: " + original_command(args.side, args.digest, stop, args.end), file=sys.stderr)


def reply_socket(pair):
    name = hashlib.sha256((pair["host"] + pair["claude"]).encode()).hexdigest()[:20]
    return ROOT / (name + ".sock")


def deliver_to_listener(pair, body):
    path = reply_socket(pair)
    if not path.exists():
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(10)
        try:
            sock.connect(str(path))
        except (FileNotFoundError, ConnectionRefusedError):
            return False
        sock.sendall(json.dumps(body, ensure_ascii=False).encode() + b"\n")
        sock.shutdown(socket.SHUT_WR)
        receipt = sock.recv(1)
        if receipt == b"0":
            return False
        if receipt != b"1":
            raise ValueError("本轮监听没有确认收件。请核对当前轮输出后再决定是否重发。")
    return True


def turn_ended(transcript, host_kind="codex"):
    while True:
        pos = transcript.tell()
        line = transcript.readline()
        if not line.endswith(b"\n"):
            transcript.seek(pos)
            return False
        if host_kind == "grok":
            if b'"turn_ended"' not in line[:80]:
                continue
            record = json.loads(line)
            if record.get("type") == "turn_ended":
                return True
            continue
        if b'"event_msg"' not in line[:160]:
            continue
        record = json.loads(line)
        if record.get("type") == "event_msg" and record.get("payload", {}).get("type") in (
            "task_complete", "turn_aborted", "task_started"
        ):
            return True


class ClaudeErrorTail:
    """Read new, explicitly marked API failures from the paired main transcript."""
    def __init__(self, sid, path):
        self.sid = sid
        self.path = Path(path) if path else None
        self.started = datetime.now(timezone.utc)
        self.reported = set()
        self.inode, self.pos = None, 0
        if self.path:
            try:
                st = self.path.stat()
                self.inode, self.pos = st.st_ino, st.st_size
            except FileNotFoundError:
                pass

    def poll(self):
        if not self.path or not self.path.is_file():
            root = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
            paths = list((root / "projects").glob(f"*/{self.sid}.jsonl"))
            if len(paths) != 1:
                return
            self.path = paths[0]
        try:
            src = self.path.open("rb")
        except OSError:
            return
        with src:
            st = os.fstat(src.fileno())
            if st.st_ino != self.inode or st.st_size < self.pos:
                self.inode, self.pos = st.st_ino, 0
            src.seek(self.pos)
            for line in src:
                if not line.endswith(b"\n"):
                    break
                self.pos = src.tell()
                if b'"isApiErrorMessage"' not in line:
                    continue
                try:
                    record = json.loads(line)
                    if (not isinstance(record, dict) or record.get("type") != "assistant"
                            or record.get("sessionId") != self.sid
                            or record.get("isSidechain") or record.get("isApiErrorMessage") is not True):
                        continue
                    occurred = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
                    if occurred < self.started:
                        continue
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
                identity = record.get("uuid") or record["timestamp"]
                if identity in self.reported:
                    continue
                self.reported.add(identity)
                code = record.get("apiError")
                reason = code if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,60}", code) else "API error"
                print(f"[ccxp 状态] 配对的 Claude Code 会话报告了 API 错误（{reason}）。"
                      "请核对任务是否中断；仍可接收回信，无需重复派工。", flush=True)


def check_request(con, request_id, pair):
    row = con.execute("""SELECT r.unsent_reason FROM requests r JOIN pairs p USING(host,claude)
                         WHERE r.id=? AND r.host=? AND r.claude=?""",
                      (request_id, pair["host"], pair["claude"])).fetchone()
    if not row:
        raise ValueError("请求已失效或不属于当前配对，请核对是否已解绑或换绑。")
    if row["unsent_reason"]:
        raise ValueError(f"请求未发送：{row['unsent_reason']}")


def resolve_host_pair(con, require_stream=False):
    if os.environ.get("CODEX_THREAD_ID"):
        kind, hid = "codex", os.environ["CODEX_THREAD_ID"]
    elif current_side_id("grok"):
        kind, hid = "grok", current_side_id("grok")
    else:
        raise ValueError("请从已配对的 Codex 或 Grok Build 会话开始。缺少宿主会话 ID。")
    if require_stream:
        pair = con.execute("""SELECT p.*,s.path,c.path AS claude_path FROM pairs p JOIN streams s ON s.sid=p.host
            LEFT JOIN streams c ON c.sid=p.claude WHERE p.host=? AND p.host_kind=?""",
                           (hid, kind)).fetchone()
    else:
        pair = con.execute("""SELECT p.*,s.path,c.path AS claude_path FROM pairs p
            LEFT JOIN streams s ON s.sid=p.host
            LEFT JOIN streams c ON c.sid=p.claude WHERE p.host=? AND p.host_kind=?""",
                           (hid, kind)).fetchone()
    return kind, hid, pair


def track_request_turn(con, pair, root):
    if pair["path"]:
        offset = Path(pair["path"]).stat().st_size
        con.execute("INSERT OR REPLACE INTO request_turns VALUES(?,?,?,?)",
                    (pair["host"], root, pair["path"], offset))


def current_turn_root(con, pair):
    row = con.execute("SELECT * FROM request_turns WHERE host=?", (pair["host"],)).fetchone()
    if row:
        with open(row["path"], "rb") as transcript:
            transcript.seek(row["offset"])
            if not turn_ended(transcript, pair["host_kind"]):
                return row["root"]
        con.execute("DELETE FROM request_turns WHERE host=?", (pair["host"],))
    return None


def dispatch_request(con, pair, request, parent=None):
    if not request.strip():
        raise ValueError("请求不能为空。")
    request_id = uuid.uuid4().hex
    with con:
        con.execute("BEGIN IMMEDIATE")
        if parent is not None:
            main = con.execute("""SELECT unsent_reason FROM requests WHERE id=? AND host=? AND claude=?
                    AND id NOT IN (SELECT child FROM supplements)""", (parent, pair["host"], pair["claude"])).fetchone()
            if not main:
                raise ValueError("请使用当前配对的主请求 ID 添加补充。")
            if main["unsent_reason"] and main["unsent_reason"] != "中继尚未启动。":
                raise ValueError(f"主请求未发送：{main['unsent_reason']}")
        inserted = con.execute("""INSERT INTO requests(id,host,claude,unsent_reason)
            SELECT ?,host,claude,? FROM pairs WHERE host=? AND claude=?""",
                               (request_id, "中继尚未启动。", pair["host"], pair["claude"])).rowcount
        if not inserted:
            raise ValueError("配对已更换，请核对后再派工。")
        if parent is not None:
            con.execute("INSERT INTO supplements(child,parent) VALUES(?,?)", (request_id, parent))
        track_request_turn(con, pair, parent or request_id)
    print(f"[ccxp 请求 {request_id}] 请保留此 ID，以便核对投递状态和回信。", flush=True)
    args = [sys.executable, str(SCRIPT), "send", "--from", "claude"]
    if "SESSION_PAIR_DIR" in os.environ:
        args = ["env", "SESSION_PAIR_DIR=" + str(ROOT.resolve()), *args]
    cli = shlex.join(args)
    instruction = (f"CCXP request {request_id}. Report progress using {cli} --progress-for {request_id} "
                   f"--message '<update>'. When the requested work is finished, return the actual result "
                   f"and evidence using {cli} --result-for {request_id} --message '<result>'.")
    if parent:
        instruction += (f" This supplements main request {parent}. Judge the new evidence explicitly, "
                        "state whether the conclusion changes, and return the reasoning under the supplement ID.")
    deliver_request(con, pair, request_id, parent, instruction + "\n\n" + request)
    return request_id


def deliver_request(con, pair, request_id, parent, body):
    try:
        receipt = send(pair["host_kind"], body, dispatch_id=request_id)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        with con:
            con.execute("UPDATE requests SET unsent_reason=? WHERE id=? AND unsent_reason IS NOT NULL",
                        (str(exc), request_id))
        check_request(con, request_id, pair)
        raise ValueError(f"{exc} 请核对对端收件内容和请求 ID，确认后用 listen --resume {parent or request_id} 读取回信。") from exc
    print(receipt, flush=True)


def main_request_id(con, request_id):
    row = con.execute("SELECT parent FROM supplements WHERE child=?", (request_id,)).fetchone()
    return row["parent"] if row else request_id


def request_group(con, pair, root):
    return con.execute("""SELECT r.id,r.unsent_reason FROM requests r
        WHERE r.host=? AND r.claude=? AND (r.id=? OR r.id IN
        (SELECT child FROM supplements WHERE parent=?)) ORDER BY r.rowid""",
        (pair["host"], pair["claude"], root, root)).fetchall()


def supplement(parent, message):
    with database() as con:
        _, _, pair = resolve_host_pair(con)
        if not in_paired_workspace(pair):
            raise ValueError("请从已配对宿主的工作区添加补充。")
        child = dispatch_request(con, pair, message, parent)
    print(f"收尾前核对结果中包含补充 {child} 的实质判断。若缺少，运行 listen --resume {parent}。")


def retry_supplement(child):
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        _, _, pair = resolve_host_pair(con)
        if not in_paired_workspace(pair):
            raise ValueError("请从配对工作区恢复补充。")
        row = con.execute("""SELECT s.parent,r.unsent_reason FROM supplements s JOIN requests r ON r.id=s.child
            WHERE s.child=? AND r.host=? AND r.claude=?""", (child, pair["host"], pair["claude"])).fetchone()
        if not row or not row["unsent_reason"] or row["unsent_reason"] == "中继尚未启动。":
            raise ValueError("仅可重试当前配对中已确认未发送的补充。")
        prefix = f"CCXP request {child}. Report progress using "
        originals = con.execute("""SELECT body FROM handoffs WHERE host=? AND claude=? AND recipient=?
            AND substr(body,1,?)=?""", (pair["host"], pair["claude"], pair["claude"], len(prefix), prefix)).fetchall()
        if len(originals) != 1:
            raise ValueError("未找到唯一的补充原文，无法安全重试。")
        con.execute("UPDATE requests SET unsent_reason='中继尚未启动。' WHERE id=?", (child,))
        track_request_turn(con, pair, row["parent"])
    deliver_request(con, pair, child, row["parent"], originals[0]["body"])
    print(f"已沿用补充 ID {child}；用 listen --resume {row['parent']} 核对结果。")


def request_status(root):
    with database() as con:
        _, _, pair = resolve_host_pair(con)
        if not in_paired_workspace(pair):
            raise ValueError("请从配对工作区检查状态。")
        root = main_request_id(con, root)
        check_request(con, root, pair)
        for row in request_group(con, pair, root):
            reply = con.execute("SELECT final,body FROM request_replies WHERE request=? ORDER BY seq DESC LIMIT 1",
                                (row["id"],)).fetchone()
            state = row["unsent_reason"] or ("等待首份回信" if not reply else
                                              ("已有结果" if reply["final"] else "进度：" + reply["body"][:240]))
            print(row["id"], state, flush=True)
    listing = subprocess.run(["claude", "agents", "--json"], cwd=pair["cwd"], capture_output=True,
                             text=True, check=True, timeout=15)
    matches = [a for a in json.loads(listing.stdout) if a.get("sessionId") == pair["claude"]]
    print("Claude:", [(a.get("status"), a.get("waitingFor")) for a in matches] if matches else "离线")


def listen(request, timeout, resume=None):
    with database() as con:
        host_kind, hid, pair = resolve_host_pair(con, require_stream=True)
    if not in_paired_workspace(pair):
        raise ValueError("请从已配对的宿主会话和工作区开始监听。")
    if timeout < 1:
        raise ValueError("监听时长必须为正数。")
    path = reply_socket(pair)
    stream_path = pair["path"]
    Path(stream_path).touch(exist_ok=True)
    with open(stream_path, "rb") as transcript, path.with_suffix(".lock").open("a") as lock, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        transcript.seek(0, os.SEEK_END)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("此配对已有本轮监听，请继续读取原监听。") from None
        path.unlink(missing_ok=True)
        server.bind(str(path))
        try:
            announced_questions = set()
            errors = ClaudeErrorTail(pair["claude"], pair["claude_path"])
            server.listen()
            request_id = resume
            if request is not None:
                request_id = dispatch_request(con, pair, request)
            elif resume is not None:
                request_id = main_request_id(con, resume)
                with con:
                    check_request(con, request_id, pair)
                    track_request_turn(con, pair, request_id)
            print("本轮正在接收 Claude Code 回信。", flush=True)
            until = time.monotonic() + timeout
            last_seq = 0
            finished = set()
            while time.monotonic() < until and not turn_ended(transcript, host_kind):
                if request_id:
                    with con:
                        con.execute("BEGIN")
                        check_request(con, request_id, pair)
                        group = request_group(con, pair, request_id)
                        replies = con.execute("""SELECT * FROM request_replies WHERE seq>? AND
                            (request=? OR request IN (SELECT child FROM supplements WHERE parent=?))
                            ORDER BY seq""", (last_seq, request_id, request_id)).fetchall()
                    for reply in replies:
                        label = "结果" if reply["final"] else "进度"
                        print(f"[ccxp {label} {reply['request']}] {reply['body']}", flush=True)
                        last_seq = reply["seq"]
                        if reply["final"]:
                            finished.add(reply["request"])
                    if all(r["id"] in finished for r in group):
                        return
                    for row in group:
                        if row["unsent_reason"] and row["unsent_reason"] != "中继尚未启动。":
                            raise ValueError(f"请求 {row['id']} 未发送：{row['unsent_reason']}。恢复后可用 retry-supplement {row['id']}。本次结论仍受阻。")
                errors.poll()
                for form in pending_questions(con, pair):
                    if form["id"] not in announced_questions:
                        print("[ccxp 待答] " + json.dumps(form, ensure_ascii=False), flush=True)
                        announced_questions.add(form["id"])
                server.settimeout(min(2, max(0.01, until - time.monotonic())))
                try:
                    conn, _ = server.accept()
                except socket.timeout:
                    continue
                with conn:
                    conn.settimeout(10)
                    with conn.makefile("rb") as stream:
                        message = json.loads(stream.readline(65536))
                    if turn_ended(transcript, host_kind):
                        conn.sendall(b"0")
                        break
                    print(("[ccxp 其他消息] " if request_id else "") + message, flush=True)
                    conn.sendall(b"1")
            if request_id:
                check_request(con, request_id, pair)
                raise ValueError(f"尚未消费本请求的最终结果。先运行 status {request_id} 核对未完成项及对端状态。有进展可用 listen --resume {request_id} 继续等待；离线或持续无进展时报告阻塞。")
            if time.monotonic() >= until:
                raise ValueError("本次监听超时。如仍依赖对端工作，请检查 history 并继续 listen。")
        finally:
            path.unlink(missing_ok=True)


def enqueue_inbox(con, host_id, body):
    con.execute("INSERT INTO inbox(host,body,created) VALUES (?,?,?)", (host_id, body, time.time()))


def send(side, text, *, result_for=None, progress_for=None, dispatch_id=None, notify=False):
    """Deliver text into the paired session as a new turn."""
    current = current_side_id(side)
    if not current:
        raise ValueError(f"当前客户端缺少 {env_for_side(side)}。请从该会话内调用。")
    if not text.strip():
        raise ValueError("消息不能为空。")
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        if side in HOST_KINDS:
            pair = con.execute("SELECT * FROM pairs WHERE host=? AND host_kind=?",
                               (session_id(current), side)).fetchone()
        else:
            pair = con.execute("SELECT * FROM pairs WHERE claude=?", (session_id(current),)).fetchone()
        if not pair:
            raise ValueError("当前会话没有配对，请先用 ccxp 绑定。")
        if dispatch_id and not con.execute("SELECT 1 FROM requests WHERE id=? AND host=? AND claude=?",
                                           (dispatch_id, pair["host"], pair["claude"])).fetchone():
            raise ValueError("请求失效或配对已更换，请核对后再派工。")
        if side in HOST_KINDS and not dispatch_id and not notify:
            active = con.execute("""SELECT COALESCE(s.parent,r.id) AS root FROM requests r
                LEFT JOIN supplements s ON s.child=r.id WHERE r.host=? AND r.claude=? AND
                (r.unsent_reason IS NULL OR r.unsent_reason='中继尚未启动。') AND NOT EXISTS
                (SELECT 1 FROM request_replies WHERE request=r.id AND final=1)
                ORDER BY r.rowid DESC LIMIT 1""", (pair["host"], pair["claude"])).fetchone()
            root = current_turn_root(con, pair) or (active["root"] if active else None)
            if root:
                raise ValueError(f"本轮有关联请求。影响结论的证据请用 supplement {root} --message 内容；"
                                 "单纯告知请用 send --notify。此消息尚未发送。")
        # Keep evidence and reply IDs verbatim across the model-based relay.
        is_supplement = dispatch_id and con.execute("SELECT 1 FROM supplements WHERE child=?",
                                                     (dispatch_id,)).fetchone()
        text = compact_handoff(con, pair, side, text, reference=bool(is_supplement))
        if result_for is not None or progress_for is not None:
            request_id = result_for if result_for is not None else progress_for
            if side != "claude" or not con.execute(
                    "SELECT 1 FROM requests WHERE id=? AND host=? AND claude=? AND unsent_reason IS NULL",
                    (request_id, pair["host"], pair["claude"])).fetchone():
                raise ValueError("当前 Claude 配对没有此请求。")
            if con.execute("SELECT 1 FROM request_replies WHERE request=? AND final=1", (request_id,)).fetchone():
                raise ValueError("该请求已有最终回信。")
            con.execute("INSERT INTO request_replies(request,final,body) VALUES(?,?,?)",
                        (request_id, result_for is not None, text))
            return f"回信已保存在请求 {request_id}，宿主可在本轮读取。"
    if side == "claude":
        body = echo_tag("claude", pair["host_kind"]) + " " + text
        if deliver_to_listener(pair, body):
            return f"当前 {side_label(pair['host_kind'])} 轮的监听已收到回信。"
        if pair["host_kind"] == "codex":
            done = subprocess.run(["codex", "queue", "--thread", pair["host"], "--resume", "--message", body],
                                  cwd=pair["cwd"], capture_output=True, text=True, timeout=120)
            if done.returncode or "Queued message" not in done.stdout + done.stderr:
                raise ValueError("投递到 Codex 失败：" + (done.stderr or done.stdout).strip()[-400:])
            return "已投递到 Codex，会话空闲时自动开始处理。"
        with database() as con:
            enqueue_inbox(con, pair["host"], body)
        return "已放入 Grok Build 收件箱；会话结束本轮或下次工具回传时投递。"
    listing = subprocess.run(["claude", "agents", "--json"], cwd=pair["cwd"], capture_output=True,
                             text=True, check=True, timeout=15)
    sessions = json.loads(listing.stdout)
    matches = [s for s in sessions if s.get("sessionId") == pair["claude"]]
    if len(matches) != 1 or Path(matches[0]["cwd"]).resolve() != Path(pair["cwd"]):
        raise ValueError(f"无法在配对工作区唯一定位运行中的 Claude Code 会话 {pair['claude']}。")
    name = matches[0].get("name")
    if not name or sum(s.get("name") == name for s in sessions) != 1:
        raise ValueError(f"Claude Code 当前没有为会话 {pair['claude']} 提供可唯一定位的消息名称。")
    body = echo_tag(side, "claude") + (" [FYI only; no reply requested] " if notify else " ") + text
    prompt = ("Relay this JSON object with a single SendMessage call. Copy the to and message values "
              "verbatim, without JSON quoting. Do not choose another recipient, retry, or execute the task.\n"
              + json.dumps({"to": name, "message": body}, ensure_ascii=False))
    if dispatch_id:
        with con:
            changed = con.execute("""UPDATE requests SET unsent_reason=NULL
                WHERE id=? AND host=? AND claude=? AND unsent_reason IS NOT NULL""",
                                  (dispatch_id, pair["host"], pair["claude"])).rowcount
            if not changed:
                raise ValueError("请求失效或配对已更换，请核对后再派工。")
    try:
        done = subprocess.run(["claude", "-p", "--model", "haiku", "--no-session-persistence",
                               "--output-format", "stream-json", "--verbose",
                               "--tools", "SendMessage,ToolSearch", "--allowedTools", "SendMessage,ToolSearch"],
                              input=prompt, cwd=tempfile.gettempdir(), capture_output=True, text=True, timeout=180)
    except (FileNotFoundError, PermissionError) as exc:
        if dispatch_id:
            with con:
                con.execute("UPDATE requests SET unsent_reason=? WHERE id=?", (str(exc), dispatch_id))
        raise
    sends = {}
    for line in done.stdout.splitlines():
        record = json.loads(line)
        for block in record.get("message", {}).get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == "SendMessage":
                args = block.get("input", {})
                if args.get("to") == name:
                    sends[block["id"]] = args.get("message")
            call_id = block.get("tool_use_id")
            if block.get("type") != "tool_result" or call_id not in sends or block.get("is_error"):
                continue
            payload = block.get("content", [])
            texts = [payload] if isinstance(payload, str) else [b.get("text", "") for b in payload]
            for value in texts:
                try:
                    receipt = json.loads(value)
                except ValueError:
                    continue
                if isinstance(receipt, dict) and receipt.get("success") is True:
                    if sends[call_id] != body:
                        if dispatch_id:
                            raise ValueError("中继已送达，但正文与原请求不一致。")
                        return f"已投递到 Claude Code 会话 {pair['claude']}，但中继发送的文字与原文有差异。"
                    return f"已投递到 Claude Code 会话 {pair['claude']}（{name}）。投递回执仅确认送达；依赖对端结果时继续等待。"
    raise ValueError(f"未取得发往 Claude Code 会话 {pair['claude']} 的成功回执，请核对目标收件记录后再重试。")


def question_hook(event):
    kind = event.get("hook_event_name")
    if (event.get("tool_name") != "AskUserQuestion" or event.get("agent_id")
            or kind not in ("PermissionRequest", "PostToolUse")):
        return
    sid = event["session_id"]
    tool_input = event["tool_input"]
    con = database()
    if kind == "PostToolUse":
        token = tool_input.get("metadata", {}).get("source", "")
        if not isinstance(token, str) or not token.startswith("ccxp:"):
            return
        result = event.get("tool_response", {})
        with con:
            row = con.execute("SELECT form,answers FROM questions WHERE id=? AND claude=?", (token[5:], sid)).fetchone()
            if (row and row["answers"] and result.get("questions") == json.loads(row["form"])
                    and result.get("answers") == json.loads(row["answers"])):
                con.execute("UPDATE questions SET receipt=? WHERE id=?", (event["tool_use_id"], token[5:]))
        return

    form = tool_input["questions"]
    token = uuid.uuid4().hex
    with con:
        con.execute("BEGIN IMMEDIATE")
        pair = con.execute("SELECT * FROM pairs WHERE claude=?", (sid,)).fetchone()
        if not in_paired_workspace(pair, event["cwd"]):
            return
        con.execute("DELETE FROM questions WHERE seen < ?", (time.time() - 3600,))
        con.execute("INSERT INTO questions(id,host,claude,form,seen) VALUES(?,?,?,?,?)",
                    (token, pair["host"], sid, json.dumps(form), time.time()))
    deadline = time.monotonic() + 3500
    while time.monotonic() < deadline:
        with con:
            row = con.execute("SELECT answers FROM questions WHERE id=?", (token,)).fetchone()
            if not row:
                return
            if row["answers"]:
                updated = dict(tool_input, answers=json.loads(row["answers"]),
                               metadata={**tool_input.get("metadata", {}), "source": "ccxp:" + token})
                print(json.dumps({"hookSpecificOutput": {"hookEventName": kind, "decision": {
                    "behavior": "allow", "updatedInput": updated}}}))
                return
            con.execute("UPDATE questions SET seen=? WHERE id=?", (time.time(), token))
        time.sleep(0.5)
    with con:
        con.execute("DELETE FROM questions WHERE id=?", (token,))


def pending_questions(con, pair):
    rows = con.execute("""SELECT id,form FROM questions WHERE host=? AND claude=?
                          AND answers IS NULL AND seen>? ORDER BY rowid""",
                       (pair["host"], pair["claude"], time.time() - 3))
    return [{"id": r["id"], "questions": json.loads(r["form"])} for r in rows]


def question_command(token=None, choices=None):
    con = database()
    with con:
        con.execute("BEGIN IMMEDIATE")
        _, _, pair = resolve_host_pair(con)
        if not in_paired_workspace(pair):
            raise ValueError("当前宿主会话在此工作区没有配对。")
        forms = pending_questions(con, pair)
        if token is None:
            print(json.dumps(forms, ensure_ascii=False))
            return
        form = next((f["questions"] for f in forms if f["id"] == token), None)
        if form is None:
            raise ValueError("该问题已过期、已提交或不属于当前配对。")
        if len(choices) != len(form):
            raise ValueError("请按题目顺序为每道题提供一个 --choice，选项从 1 开始。")
        answers = {}
        for q, choice in zip(form, choices):
            indices = [int(n) for n in choice.split(",")]
            if (not q.get("multiSelect") and len(indices) != 1 or len(set(indices)) != len(indices)
                    or any(n < 1 or n > len(q["options"]) for n in indices) or q["question"] in answers):
                raise ValueError("选择无效，请重新核对题目和选项编号。")
            answers[q["question"]] = ", ".join(q["options"][n - 1]["label"] for n in indices)
        con.execute("UPDATE questions SET answers=? WHERE id=?", (json.dumps(answers), token))
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        row = con.execute("SELECT receipt FROM questions WHERE id=?", (token,)).fetchone()
        if not row:
            break
        if row["receipt"]:
            print(json.dumps({"id": token, "tool_use_id": row["receipt"], "answers": answers}, ensure_ascii=False))
            return
        time.sleep(0.2)
    raise ValueError("已提交，但未收到 Claude 的工具结果确认。请检查会话记录。")


def register_hook(groups, args, settings, matcher=None):
    command = shlex.join([sys.executable, *args])
    found = False
    for group in groups[:]:
        if group.get("matcher") != matcher:
            continue
        kept = []
        for hook in group.get("hooks", []):
            try:
                argv = shlex.split(hook.get("command") or "")
            except ValueError:
                argv = []
            interpreter = argv[0] if argv else ""
            is_python = interpreter == sys.executable or re.fullmatch(r"(?:pythonw?|pypy)[0-9.]*", Path(interpreter).name)
            if hook.get("type") != "command" or not is_python or argv[1:] != args:
                kept.append(hook)
            elif not found:
                kept.append(dict(hook, command=command, **settings))
                found = True
        if kept:
            group["hooks"] = kept
        elif group.get("hooks"):
            groups.remove(group)
    if not found:
        group = {"hooks": [{"type": "command", "command": command, **settings}]}
        if matcher:
            group["matcher"] = matcher
        groups.append(group)


def register_cursor_hook(hooks, event, args, settings):
    command = shlex.join([sys.executable, *args])
    entries = hooks.setdefault(event, [])
    found = False
    kept = []
    for hook in entries:
        try:
            argv = shlex.split(hook.get("command") or "")
        except ValueError:
            argv = []
        interpreter = argv[0] if argv else ""
        is_python = interpreter == sys.executable or re.fullmatch(r"(?:pythonw?|pypy)[0-9.]*", Path(interpreter).name)
        if not is_python or argv[1:] != args:
            kept.append(hook)
        elif not found:
            kept.append({**hook, "command": command, **settings})
            found = True
    if not found:
        kept.append({"command": command, **settings})
    hooks[event] = kept


def install_skill_link():
    skills = Path.home() / ".cursor" / "skills" / "ccxp"
    skills.parent.mkdir(parents=True, exist_ok=True)
    target = SCRIPT.parent
    if skills.is_symlink() or skills.exists():
        if skills.resolve() == target.resolve():
            return
        if skills.is_symlink() or skills.is_file():
            skills.unlink()
        else:
            raise RuntimeError(f"{skills} 已存在且不是指向本仓库的软链，请手动处理后再安装。")
    skills.symlink_to(target)


def install_grok():
    install_skill_link()
    path = Path.home() / ".cursor" / "hooks.json"
    old = path.read_bytes() if path.exists() else None
    cfg = json.loads(old) if old is not None else {}
    cfg["version"] = 1
    hooks = cfg.setdefault("hooks", {})
    settings = {"timeout": 10}
    args = [str(SCRIPT), "hook", "grok"]
    for event, timeout in (("sessionStart", 10), ("beforeSubmitPrompt", 10),
                           ("postToolUse", 10), ("stop", 10)):
        register_cursor_hook(hooks, event, args, {**settings, "timeout": timeout})
    if old is not None and cfg == json.loads(old):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        tmp.write((json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        if old is not None:
            temp.chmod(path.stat().st_mode & 0o777)
        if (path.read_bytes() if path.exists() else None) != old:
            raise RuntimeError(f"{path} changed during installation; retry.")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def install(side):
    if side == "grok":
        install_grok()
        return
    path = Path.home() / (".codex/hooks.json" if side == "codex" else ".claude/settings.json")
    old = path.read_bytes() if path.exists() else None
    cfg = json.loads(old) if old is not None else {}
    hooks = cfg.setdefault("hooks", {})
    settings = {"timeout": 10}
    if side == "codex":
        settings["additionalContextLimit"] = 6000
    register_hook(hooks.setdefault("UserPromptSubmit", []), [str(SCRIPT), "hook", side], settings)
    if side == "claude":
        for event, timeout in (("PermissionRequest", 3600), ("PostToolUse", 10)):
            register_hook(hooks.setdefault(event, []), [str(SCRIPT), "question-hook"],
                          {"timeout": timeout}, matcher="^AskUserQuestion$")
    if old is not None and cfg == json.loads(old):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        temp = Path(tmp.name)
        tmp.write((json.dumps(cfg, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        if old is not None:
            temp.chmod(path.stat().st_mode & 0o777)
        if (path.read_bytes() if path.exists() else None) != old:
            raise RuntimeError(f"{path} changed during installation; retry.")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    cmds.add_parser("install")
    p = cmds.add_parser("create", help="Start a new peer in this workspace and pair it")
    p.add_argument("--from", dest="side", choices=list(SIDES), required=True)
    p = cmds.add_parser("bind")
    p.add_argument("--from", dest="side", choices=list(SIDES), required=True)
    p.add_argument("--peer", required=True)
    p.add_argument("--peer-kind", choices=list(HOST_KINDS), help="When binding from Claude, host kind if known")
    p.add_argument("--replace-peer-of", metavar="PREVIOUS_SESSION_ID")
    cmds.add_parser("question-hook", help=argparse.SUPPRESS)
    cmds.add_parser("questions", help="List live questions from the paired Claude Code session")
    p = cmds.add_parser("answer", help="Answer a specific live form and wait for Claude’s tool result")
    p.add_argument("id")
    p.add_argument("--choice", action="append", required=True, help="1-based index, comma-separated for multi-select")
    p = cmds.add_parser("send")
    p.add_argument("--from", dest="side", choices=list(SIDES), required=True)
    p.add_argument("--message", required=True)
    reply = p.add_mutually_exclusive_group()
    reply.add_argument("--notify", action="store_true", help="One-way notice; no judgment or reply required")
    reply.add_argument("--result-for", metavar="ID", help="Return the final result for this request")
    reply.add_argument("--progress-for", metavar="ID", help="Report progress on this request")
    p = cmds.add_parser("supplement", help="Attach evidence requiring a separate judgment to a main request")
    p.add_argument("parent")
    p.add_argument("--message", required=True)
    cmds.add_parser("retry-supplement", help="Retry a confirmed unsent supplement by its original ID").add_argument("child")
    cmds.add_parser("status", help="Inspect required replies and live peer status").add_argument("root")
    p = cmds.add_parser("listen", help="Receive paired replies in this host turn until timeout or interruption")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--resume", metavar="ID", help="Read saved replies and continue waiting without resending")
    target.add_argument("--request", help="Send a request to Claude after opening the listener")
    p.add_argument("--timeout", type=int, default=1800)
    p = cmds.add_parser("original")
    p.add_argument("--for", dest="side", choices=list(SIDES), required=True)
    p.add_argument("digest")
    p.add_argument("--start", type=int)
    p.add_argument("--end", type=int)
    cmds.add_parser("hook").add_argument("side", choices=list(SIDES))
    cmds.add_parser("open-claude").add_argument("host_id")
    p = cmds.add_parser("history")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("sid", nargs="?")
    target.add_argument("--peer-of", choices=list(SIDES), help="Read the current session's peer")
    p.add_argument("--after", type=int, default=0, help="Exclusive sequence number")
    p.add_argument("--through", type=int, help="Inclusive sequence number")
    p.add_argument("--limit", type=int, help="Return the last N matches in chronological order")
    cmds.add_parser("unlink").add_argument("host_id")
    args = parser.parse_args()
    if args.cmd == "install":
        for side in ("codex", "claude", "grok"):
            install(side)
    elif args.cmd == "question-hook":
        question_hook(json.load(sys.stdin))
    elif args.cmd in ("questions", "answer"):
        try:
            if args.cmd == "questions":
                question_command()
            else:
                question_command(args.id, args.choice)
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "hook":
        hook(args.side)
    elif args.cmd == "original":
        try:
            read_original(args)
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd in ("supplement", "retry-supplement", "status"):
        try:
            if args.cmd == "supplement":
                supplement(args.parent, args.message)
            elif args.cmd == "retry-supplement":
                retry_supplement(args.child)
            else:
                request_status(args.root)
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "listen":
        try:
            listen(args.request, args.timeout, args.resume)
        except KeyboardInterrupt:
            parser.exit(130, "监听已中断。带 ID 的请求可用 listen --resume ID 继续。\n")
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "send":
        try:
            print(send(args.side, args.message, result_for=args.result_for, progress_for=args.progress_for, notify=args.notify))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "create":
        try:
            create_peer(args.side, Path.cwd().resolve())
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "bind":
        try:
            bind(args.side, args.peer, Path.cwd(), args.replace_peer_of, getattr(args, "peer_kind", None))
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.exit(1, f"{exc}\n")
    else:
        con = database()
        if args.cmd == "history":
            if args.peer_of:
                side = args.peer_of
                if side in HOST_KINDS:
                    pair = con.execute("SELECT * FROM pairs WHERE host=? AND host_kind=?",
                                       (current_side_id(side), side)).fetchone()
                    if not in_paired_workspace(pair):
                        parser.error("No paired session in this workspace")
                    args.sid = pair["claude"]
                else:
                    pair = con.execute("SELECT * FROM pairs WHERE claude=?",
                                       (current_side_id("claude"),)).fetchone()
                    if not in_paired_workspace(pair):
                        parser.error("No paired session in this workspace")
                    args.sid = pair["host"]
            r = con.execute("SELECT * FROM pairs WHERE host=? OR claude=?", (args.sid, args.sid)).fetchone()
            if not r:
                parser.error("No such paired session")
            side = r["host_kind"] if r["host"] == args.sid else "claude"
            with con:
                collect(con, side, args.sid)
            if args.limit is not None and args.limit < 1:
                parser.error("--limit must be positive")
            if args.limit is None and args.through is None and not args.after:
                rows = con.execute("SELECT role,body FROM business_messages WHERE sid=? ORDER BY seq", (args.sid,))
            else:
                rows = con.execute("""SELECT * FROM (SELECT seq,role,body FROM business_messages
                    WHERE sid=? AND seq>? AND (? IS NULL OR seq<=?)
                    ORDER BY seq DESC LIMIT ?) ORDER BY seq""",
                    (args.sid, args.after, args.through, args.through, args.limit or -1))
            for row in rows:
                print(json.dumps(dict(row), ensure_ascii=False))
            return
        row = con.execute("SELECT * FROM pairs WHERE host=?", (args.host_id,)).fetchone()
        if not row:
            parser.error("No such paired thread")
        if args.cmd == "unlink":
            with con:
                remove_pair(con, row)
            return
        os.chdir(row["cwd"])
        aid = row["claude"]
        started = any((Path.home()/".claude/projects").glob(f"*/{aid}.jsonl"))
        binary = shutil.which("claude") or str(Path.home()/".local/bin/claude")
        os.execv(binary, [binary, "--resume" if started else "--session-id", aid])


if __name__ == "__main__":
    os.umask(0o077)
    main()
