#!/usr/bin/env python3
"""Link one Codex thread with one Claude Code session on this Mac."""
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


def database():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    con = sqlite3.connect(DB, timeout=5)
    con.row_factory = sqlite3.Row
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version == 4:
        con.execute("""CREATE TEMP VIEW codex_pairs AS SELECT host AS codex,claude,cwd
                       FROM main.pairs WHERE host_kind='codex'""")
        return con
    if version > 4:
        raise ValueError(f"不支持此配对数据库版本：{version}")
    con.executescript("""
        CREATE TABLE IF NOT EXISTS pairs (
            codex TEXT PRIMARY KEY, claude TEXT UNIQUE NOT NULL, cwd TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY, codex TEXT NOT NULL, claude TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS request_replies (
            seq INTEGER PRIMARY KEY, request TEXT NOT NULL, final INTEGER NOT NULL, body TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS replies_by_request ON request_replies(request,seq);
        CREATE TABLE IF NOT EXISTS questions (
            id TEXT PRIMARY KEY, codex TEXT NOT NULL, claude TEXT NOT NULL,
            form TEXT NOT NULL, answers TEXT, seen REAL NOT NULL, receipt TEXT
        );
        CREATE TABLE IF NOT EXISTS handoffs (
            codex TEXT NOT NULL, claude TEXT NOT NULL, recipient TEXT NOT NULL,
            digest TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(codex,claude,recipient,digest)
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
    if con.execute("PRAGMA user_version").fetchone()[0] < 3:
        with con:
            con.execute("BEGIN IMMEDIATE")
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                con.execute("UPDATE streams SET inode=NULL,pos=0 WHERE sid IN (SELECT claude FROM pairs)")
            if version < 2:
                # Replay native turn attribution lazily, including a turn still in progress.
                con.execute("UPDATE streams SET inode=NULL,pos=0 WHERE sid IN (SELECT codex FROM pairs)")
                # If a legacy log is offline, its indexed scheduler envelopes still need filtering.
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
            if version < 3:
                if "unsent_reason" not in {r["name"] for r in con.execute("PRAGMA table_info(requests)")}:
                    con.execute("ALTER TABLE requests ADD COLUMN unsent_reason TEXT")
                con.execute("PRAGMA user_version=3")
    con.execute("CREATE TEMP VIEW codex_pairs AS SELECT codex,claude,cwd FROM main.pairs")
    return con


def host_column(con):
    return "host" if con.execute("PRAGMA user_version").fetchone()[0] == 4 else "codex"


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


def content(blocks):
    return "\n".join(b["text"] for b in blocks if b.get("type") == "text" and b.get("text"))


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
                # A complete malformed line cannot improve on the next poll.
                # Incomplete lines above remain unconsumed until the writer finishes.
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


def hook(side):
    event = json.load(sys.stdin)
    if not DB.exists() or event.get("hook_event_name") != "UserPromptSubmit" or event.get("agent_id"):
        return
    con = database()
    sid = event["session_id"]
    peer = "claude" if side == "codex" else "codex"
    with con:
        con.execute("BEGIN IMMEDIATE")
        pair = con.execute(f"SELECT * FROM codex_pairs WHERE {side}=?", (sid,)).fetchone()
        if not in_paired_workspace(pair, event["cwd"]):
            return
        path = event.get("transcript_path")
        if path:
            register_stream(con, sid, Path(path).resolve())
        collect(con, side, sid)
        collect(con, peer, pair[peer])
        restore = con.execute("SELECT 1 FROM compactions WHERE sid=? AND announced=0", (sid,)).fetchone()
        peer_id = pair[peer]
        cursor = con.execute("SELECT last_seq FROM sync_cursor WHERE recipient=?", (sid,)).fetchone()
        previous = cursor["last_seq"] if cursor else 0
        latest = con.execute("SELECT max(seq) FROM messages WHERE sid=?", (peer_id,)).fetchone()[0] or 0
        if side != "codex" and cursor and latest <= previous and not restore:
            return

        # Only native turns from the peer are useful back here. In particular a
        # queued Codex user message may contain this Claude session's own send.
        echo = "[Claude Code → Codex]" if peer == "codex" else "[Codex → Claude Code]"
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
                # Leave space for the preceding turn as well as the latest
                # conclusion. Measure the rendered JSON, including escapes.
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

        if side == "codex" or not cursor or parts or restore:
            command = shlex.join([sys.executable, str(SCRIPT)])
            if side == "codex":
                header = (f"Paired Claude Code. If your conclusion depends on Claude's work, run {command} "
                          "listen --request '<task and required evidence>' and keep this Codex turn open. "
                          "Poll the running process through progress and unrelated replies. On timeout or interruption "
                          "use listen --resume ID without resending. Consume the matching final result, verify its "
                          "substance and retest as needed before giving the user one integrated final answer. "
                          f"Use {command} send --from codex --message '<text>' only for notices needing no reply. ")
            else:
                header = (f"Paired Codex. Return work for a numbered CCXP request with {command} send --from claude "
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
            result = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": header}}
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if restore:
            con.execute("UPDATE compactions SET announced=1 WHERE sid=?", (sid,))
        con.execute("""INSERT INTO sync_cursor VALUES (?,?) ON CONFLICT(recipient)
            DO UPDATE SET last_seq=excluded.last_seq""", (sid, latest))


def session_id(raw):
    try:
        return str(uuid.UUID(raw))
    except ValueError:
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
    # A newly opened terminal can be registered before its first chat turn is saved.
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


def remove_pair(con, row):
    key = host_column(con)
    con.execute(f"DELETE FROM request_replies WHERE request IN (SELECT id FROM requests WHERE {key}=?)", (row["codex"],))
    con.execute(f"DELETE FROM requests WHERE {key}=?", (row["codex"],))
    con.execute(f"DELETE FROM questions WHERE {key}=? AND claude=?", (row["codex"], row["claude"]))
    con.execute(f"DELETE FROM handoffs WHERE {key}=? AND claude=?", (row["codex"], row["claude"]))
    con.execute("DELETE FROM sync_cursor WHERE recipient IN (?,?)", (row["codex"], row["claude"]))
    for table in ("streams", "messages", "compactions", "heartbeat_turns"):
        con.execute(f"DELETE FROM {table} WHERE sid IN (?,?)", (row["codex"], row["claude"]))
    con.execute(f"DELETE FROM pairs WHERE {key}=?", (row["codex"],))


def bind(side, other, cwd, replace_peer_of=None):
    variable = "CODEX_THREAD_ID" if side == "codex" else "CLAUDE_CODE_SESSION_ID"
    current = os.environ.get(variable)
    if not current:
        raise ValueError(f"当前客户端缺少 {variable}。请从该会话内调用 skill。")
    current, other = session_id(current), session_id(other)
    if current == other:
        raise ValueError("两个客户端的 ID 相同，本地索引无法区分，请选择不同的会话。")
    cid, aid = (current, other) if side == "codex" else (other, current)
    cwd = cwd.resolve()
    cpath = codex_transcript(cid, cwd)
    apath = claude_transcript(aid, cwd)
    peer = "claude" if side == "codex" else "codex"
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        key = host_column(con)
        if key == "host" and con.execute("""SELECT 1 FROM pairs WHERE host_kind!='codex'
                AND (host IN (?,?) OR claude IN (?,?))""", (cid, aid, cid, aid)).fetchone():
            raise ValueError("该会话已有其他类型的宿主配对。")
        if con.execute("SELECT 1 FROM codex_pairs WHERE codex=? OR claude=?", (aid, cid)).fetchone():
            raise ValueError("该 ID 还被另一种客户端使用，无法唯一识别。")
        target = con.execute(f"SELECT * FROM codex_pairs WHERE {peer}=?", (other,)).fetchone()
        if target and target[side] != current:
            if target[side] != replace_peer_of:
                raise ValueError(f"对方已绑定另一个 {side} 会话 {target[side]}。更换前需确认解除这一对。")
            remove_pair(con, target)
        own = con.execute(f"SELECT * FROM codex_pairs WHERE {side}=?", (current,)).fetchone()
        if own and own[peer] != other:
            remove_pair(con, own)
        if key == "host":
            con.execute("INSERT OR IGNORE INTO pairs(host,host_kind,claude,cwd) VALUES (?,'codex',?,?)",
                        (cid, aid, str(cwd)))
        else:
            con.execute("INSERT OR IGNORE INTO pairs VALUES (?,?,?)", (cid, aid, str(cwd)))
        register_stream(con, cid, cpath)
        if apath:
            register_stream(con, aid, apath)
    print(json.dumps({"codex": cid, "claude": aid, "workspace": str(cwd)}, ensure_ascii=False))


def create_peer(side, cwd):
    variable = "CODEX_THREAD_ID" if side == "codex" else "CLAUDE_CODE_SESSION_ID"
    current = os.environ.get(variable)
    if not current:
        raise ValueError(f"请从当前客户端调用，缺少 {variable}。")
    validate = codex_transcript if side == "codex" else claude_transcript
    validate(session_id(current), cwd)
    child_env = os.environ.copy()
    for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"):
        child_env.pop(key, None)

    peer = None
    prompt = "初始化 ccxp 配对会话。仅回复「就绪」，不调用工具，不修改文件。"
    if side == "codex":
        name = "ccxp-" + uuid.uuid4().hex
        args = ["claude", "--bg", "--name", name, prompt]
    else:
        args = ["codex", "exec", "--json", "--skip-git-repo-check", prompt]
    try:
        done = subprocess.run(args, env=child_env, cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"对端启动超时。请先核对已创建的会话再重试。{name if side == 'codex' else ''}") from exc
    if side == "claude":
        for line in done.stdout.splitlines():
            event = json.loads(line)
            if event.get("type") == "thread.started":
                peer = session_id(event["thread_id"])
                break
    if done.returncode or (side == "claude" and not peer):
        raise ValueError(f"对端初始化未完成。{peer or ''} {done.stderr.strip()[-400:]}")
    if side == "codex":
        # Background startup can return before the target is registered for SendMessage.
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
                        pass  # The transcript or live PID record may lag the CLI listing.
                    else:
                        break
            time.sleep(0.5)
        else:
            raise ValueError(f"Claude Code 尚未在当前工作区就绪。请核对 {name}（{peer or 'ID 待注册'}）再绑定。")
    try:
        bind(side, peer, cwd)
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


def compact_handoff(con, pair, side, text):
    raw = text.encode()
    if len(raw) <= HISTORY_BYTES:
        return text
    peer = "claude" if side == "codex" else "codex"
    digest = hashlib.sha256(raw).hexdigest()
    con.execute("INSERT OR IGNORE INTO handoffs VALUES (?,?,?,?,?)",
                (pair["codex"], pair["claude"], pair[peer], digest, text))
    if peer == "claude":
        # The Claude relay is a model. Give it a short reference so it cannot
        # accidentally paraphrase task constraints or reproduce lengthy logs.
        return f"Read the paired handoff excerpt now and act on it: {original_command(peer, digest)}"
    return handoff_excerpt(text, peer, digest)


def handoff_excerpt(text, peer, digest):
    raw = text.encode()
    head = raw[:1200].decode(errors="ignore")
    tail = raw[-1800:].decode(errors="ignore")
    command = original_command(peer, digest, len(head), len(text) - len(tail))
    return (f"[ccxp excerpt. The middle is omitted. If required instructions or evidence are missing, "
            f"retrieve them yourself before acting: {command}]\n{head}\n[…]\n{tail}")


def read_original(args):
    variable = "CODEX_THREAD_ID" if args.side == "codex" else "CLAUDE_CODE_SESSION_ID"
    con = database()
    row = con.execute(f"""SELECT h.body,p.cwd FROM handoffs h JOIN codex_pairs p
        ON p.codex=h.{host_column(con)} AND p.claude=h.claude WHERE p.{args.side}=? AND h.recipient=p.{args.side}
        AND h.digest=?""", (os.environ.get(variable), args.digest)).fetchone()
    if not in_paired_workspace(row):
        raise ValueError("当前配对会话没有这份交接原文。")
    if args.start is None and args.end is None:
        print(handoff_excerpt(row["body"], args.side, args.digest))
        return
    if args.start is None or args.end is None or not 0 <= args.start < args.end <= len(row["body"]):
        raise ValueError("原文区间无效。")
    stop = min(args.start + 1800, args.end)
    print(row["body"][args.start:stop])
    if stop < args.end:
        print("Next: " + original_command(args.side, args.digest, stop, args.end), file=sys.stderr)


def reply_socket(pair):
    # AF_UNIX has a short pathname limit on macOS.
    name = hashlib.sha256((pair["codex"] + pair["claude"]).encode()).hexdigest()[:20]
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
        # Once sent, a lost acknowledgment is ambiguous: never queue a second copy.
        sock.sendall(json.dumps(body, ensure_ascii=False).encode() + b"\n")
        sock.shutdown(socket.SHUT_WR)
        receipt = sock.recv(1)
        if receipt == b"0":
            return False  # The original turn ended before this message was consumed.
        if receipt != b"1":
            raise ValueError("本轮监听没有确认收件。请核对当前轮输出后再决定是否重发。")
    return True


def turn_ended(transcript):
    # Read only new, complete records; an interrupted tool process may outlive its Codex turn.
    while True:
        pos = transcript.tell()
        line = transcript.readline()
        if not line.endswith(b"\n"):
            transcript.seek(pos)
            return False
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
            return  # A missing status source must not disable the reply socket.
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
    row = con.execute(f"""SELECT r.unsent_reason FROM requests r JOIN codex_pairs p
                         ON r.{host_column(con)}=p.codex AND r.claude=p.claude
                         WHERE r.id=? AND p.codex=? AND r.claude=?""",
                      (request_id, pair["codex"], pair["claude"])).fetchone()
    if not row:
        raise ValueError("请求已失效或不属于当前配对，请核对是否已解绑或换绑。")
    if row["unsent_reason"]:
        raise ValueError(f"请求未发送：{row['unsent_reason']}")


def listen(request, timeout, resume=None):
    cid = os.environ.get("CODEX_THREAD_ID")
    with database() as con:
        pair = con.execute("""SELECT p.*,s.path,c.path AS claude_path FROM codex_pairs p JOIN streams s ON s.sid=p.codex
            LEFT JOIN streams c ON c.sid=p.claude WHERE p.codex=?""",
                           (cid,)).fetchone()
    if not in_paired_workspace(pair):
        raise ValueError("请从已配对的 Codex 会话和工作区开始监听。")
    if timeout < 1:
        raise ValueError("监听时长必须为正数。")
    path = reply_socket(pair)
    # Reserve the name while reclaiming a socket left behind by an interrupted turn.
    with open(pair["path"], "rb") as transcript, path.with_suffix(".lock").open("a") as lock, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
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
                if not request.strip():
                    raise ValueError("请求不能为空。")
                request_id = uuid.uuid4().hex
                with con:
                    inserted = con.execute(f"""INSERT INTO requests(id,{host_column(con)},claude,unsent_reason)
                        SELECT ?,codex,claude,? FROM codex_pairs WHERE codex=? AND claude=?""",
                                           (request_id, "中继尚未启动。", cid, pair["claude"])).rowcount
                    if not inserted:
                        raise ValueError("配对已更换，请核对后再派工。")
                print(f"[ccxp 请求 {request_id}] 请保留此 ID，以便核对投递状态和回信。", flush=True)
                cli = shlex.join([sys.executable, str(SCRIPT), "send", "--from", "claude"])
                instruction = (f"CCXP request {request_id}. Report progress using {cli} --progress-for {request_id} "
                               f"--message '<update>'. When the requested work is finished, return the actual result "
                               f"and evidence using {cli} --result-for {request_id} --message '<result>'.")
                try:
                    receipt = send("codex", instruction + "\n\n" + request, dispatch_id=request_id)
                except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    with con:
                        con.execute("UPDATE requests SET unsent_reason=? WHERE id=? AND unsent_reason IS NOT NULL",
                                    (str(exc), request_id))
                    check_request(con, request_id, pair)
                    raise ValueError(f"{exc} 请核对对端收件内容和请求 ID，确认后用 listen --resume {request_id} 读取回信。") from exc
                print(receipt, flush=True)
            elif resume is not None:
                check_request(con, resume, pair)
            print("本轮正在接收 Claude Code 回信。", flush=True)
            until = time.monotonic() + timeout
            last_seq = 0
            while time.monotonic() < until and not turn_ended(transcript):
                if request_id:
                    check_request(con, request_id, pair)
                    for reply in con.execute("SELECT * FROM request_replies WHERE request=? AND seq>? ORDER BY seq",
                                             (request_id, last_seq)):
                        label = "结果" if reply["final"] else "进度"
                        print(f"[ccxp {label} {request_id}] {reply['body']}", flush=True)
                        last_seq = reply["seq"]
                        if reply["final"]:
                            return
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
                    if turn_ended(transcript):
                        conn.sendall(b"0")
                        break
                    print(("[ccxp 其他消息] " if request_id else "") + message, flush=True)
                    conn.sendall(b"1")
            if request_id:
                check_request(con, request_id, pair)
                raise ValueError(f"尚未消费本请求的最终结果。请用 listen --resume {request_id} 继续等待。")
            if time.monotonic() >= until:
                raise ValueError("本次监听超时。如仍依赖对端工作，请检查 history 并继续 listen。")
        finally:
            path.unlink(missing_ok=True)


def send(side, text, *, result_for=None, progress_for=None, dispatch_id=None):
    """Deliver text into the paired session as a new turn, the way Claude Code sessions message each other."""
    variable = "CODEX_THREAD_ID" if side == "codex" else "CLAUDE_CODE_SESSION_ID"
    current = os.environ.get(variable)
    if not current:
        raise ValueError(f"当前客户端缺少 {variable}。请从该会话内调用。")
    if not text.strip():
        raise ValueError("消息不能为空。")
    with database() as con:
        con.execute("BEGIN IMMEDIATE")
        pair = con.execute(f"SELECT * FROM codex_pairs WHERE {side}=?", (session_id(current),)).fetchone()
        if not pair:
            raise ValueError("当前会话没有配对，请先用 ccxp 绑定。")
        if dispatch_id and not con.execute(f"SELECT 1 FROM requests WHERE id=? AND {host_column(con)}=? AND claude=?",
                                           (dispatch_id, pair["codex"], pair["claude"])).fetchone():
            raise ValueError("请求失效或配对已更换，请核对后再派工。")
        text = compact_handoff(con, pair, side, text)
        if result_for is not None or progress_for is not None:
            request_id = result_for if result_for is not None else progress_for
            if side != "claude" or not con.execute(f"SELECT 1 FROM requests WHERE id=? AND {host_column(con)}=? AND claude=? AND unsent_reason IS NULL",
                    (request_id, pair["codex"], pair["claude"])).fetchone():
                raise ValueError("当前 Claude 配对没有此请求。")
            if con.execute("SELECT 1 FROM request_replies WHERE request=? AND final=1", (request_id,)).fetchone():
                raise ValueError("该请求已有最终回信。")
            con.execute("INSERT INTO request_replies(request,final,body) VALUES(?,?,?)",
                        (request_id, result_for is not None, text))
            return f"回信已保存在请求 {request_id}，Codex 可在本轮读取。"
    if side == "claude":
        body = "[Claude Code → Codex] " + text
        if deliver_to_listener(pair, body):
            return "当前 Codex 轮的监听已收到回信。"
        done = subprocess.run(["codex", "queue", "--thread", pair["codex"], "--resume", "--message", body],
                              cwd=pair["cwd"], capture_output=True, text=True, timeout=120)
        if done.returncode or "Queued message" not in done.stdout + done.stderr:
            raise ValueError("投递到 Codex 失败：" + (done.stderr or done.stdout).strip()[-400:])
        return "已投递到 Codex，会话空闲时自动开始处理。"
    # The live CLI listing includes auto-assigned names even before the first saved turn.
    listing = subprocess.run(["claude", "agents", "--json"], cwd=pair["cwd"], capture_output=True,
                             text=True, check=True, timeout=15)
    sessions = json.loads(listing.stdout)
    matches = [s for s in sessions if s.get("sessionId") == pair["claude"]]
    if len(matches) != 1 or Path(matches[0]["cwd"]).resolve() != Path(pair["cwd"]):
        raise ValueError(f"无法在配对工作区唯一定位运行中的 Claude Code 会话 {pair['claude']}。")
    name = matches[0].get("name")
    if not name or sum(s.get("name") == name for s in sessions) != 1:
        raise ValueError(f"Claude Code 当前没有为会话 {pair['claude']} 提供可唯一定位的消息名称。")
    body = "[Codex → Claude Code] " + text
    prompt = ("Relay this JSON object with a single SendMessage call. Copy the to and message values "
              "verbatim, without JSON quoting. Do not choose another recipient, retry, or execute the task.\n"
              + json.dumps({"to": name, "message": body}, ensure_ascii=False))
    # stream-json exposes the SendMessage tool result itself; the relay's closing prose is not a reliable signal.
    if dispatch_id:
        with con:
            changed = con.execute(f"""UPDATE requests SET unsent_reason=NULL
                WHERE id=? AND {host_column(con)}=? AND claude=? AND unsent_reason IS NOT NULL""",
                                  (dispatch_id, pair["codex"], pair["claude"])).rowcount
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
            content = block.get("content", [])
            texts = [content] if isinstance(content, str) else [b.get("text", "") for b in content]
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
            if not con.execute("SELECT 1 FROM codex_pairs WHERE claude=?", (sid,)).fetchone():
                return
            row = con.execute("SELECT form,answers FROM questions WHERE id=? AND claude=?", (token[5:], sid)).fetchone()
            if (row and row["answers"] and result.get("questions") == json.loads(row["form"])
                    and result.get("answers") == json.loads(row["answers"])):
                con.execute("UPDATE questions SET receipt=? WHERE id=?", (event["tool_use_id"], token[5:]))
        return

    form = tool_input["questions"]
    token = uuid.uuid4().hex
    with con:
        con.execute("BEGIN IMMEDIATE")
        pair = con.execute("SELECT * FROM codex_pairs WHERE claude=? AND cwd=?",
                           (sid, str(Path(event["cwd"]).resolve()))).fetchone()
        if not pair:
            return
        con.execute("DELETE FROM questions WHERE claude=? AND seen < ?", (sid, time.time() - 3600))
        con.execute(f"INSERT INTO questions(id,{host_column(con)},claude,form,seen) VALUES(?,?,?,?,?)",
                    (token, pair["codex"], sid, json.dumps(form), time.time()))
    # Claude keeps its native dialog open and cancels this hook if the user answers locally.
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
    rows = con.execute(f"""SELECT id,form FROM questions WHERE {host_column(con)}=? AND claude=?
                          AND answers IS NULL AND seen>? ORDER BY rowid""",
                       (pair["codex"], pair["claude"], time.time() - 3))
    return [{"id": r["id"], "questions": json.loads(r["form"])} for r in rows]


def question_command(token=None, choices=None):
    con = database()
    with con:
        con.execute("BEGIN IMMEDIATE")
        pair = con.execute("SELECT * FROM codex_pairs WHERE codex=?",
                           (os.environ.get("CODEX_THREAD_ID"),)).fetchone()
        if not in_paired_workspace(pair):
            raise ValueError("当前 Codex 会话在此工作区没有配对。")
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
                argv = []  # Leave unrelated shell syntax intact.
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


def install(side):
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
    p.add_argument("--from", dest="side", choices=["codex", "claude"], required=True)
    p = cmds.add_parser("bind")
    p.add_argument("--from", dest="side", choices=["codex", "claude"], required=True)
    p.add_argument("--peer", required=True)
    p.add_argument("--replace-peer-of", metavar="PREVIOUS_SESSION_ID")
    cmds.add_parser("question-hook", help=argparse.SUPPRESS)
    cmds.add_parser("questions", help="List live questions from the paired Claude Code session")
    p = cmds.add_parser("answer", help="Answer a specific live form and wait for Claude’s tool result")
    p.add_argument("id")
    p.add_argument("--choice", action="append", required=True, help="1-based index, comma-separated for multi-select")
    p = cmds.add_parser("send")
    p.add_argument("--from", dest="side", choices=["codex", "claude"], required=True)
    p.add_argument("--message", required=True)
    reply = p.add_mutually_exclusive_group()
    reply.add_argument("--result-for", metavar="ID", help="Return the final result for this request")
    reply.add_argument("--progress-for", metavar="ID", help="Report progress on this request")
    p = cmds.add_parser("listen", help="Receive paired replies in this Codex turn until timeout or interruption")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--resume", metavar="ID", help="Read saved replies and continue waiting without resending")
    target.add_argument("--request", help="Send a request to Claude after opening the listener")
    p.add_argument("--timeout", type=int, default=1800)
    p = cmds.add_parser("original")
    p.add_argument("--for", dest="side", choices=["codex", "claude"], required=True)
    p.add_argument("digest")
    p.add_argument("--start", type=int)
    p.add_argument("--end", type=int)
    cmds.add_parser("hook").add_argument("side", choices=["codex", "claude"])
    cmds.add_parser("open-claude").add_argument("codex_id")
    p = cmds.add_parser("history")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("sid", nargs="?")
    target.add_argument("--peer-of", choices=["codex", "claude"], help="Read the current session's peer")
    p.add_argument("--after", type=int, default=0, help="Exclusive sequence number")
    p.add_argument("--through", type=int, help="Inclusive sequence number")
    p.add_argument("--limit", type=int, help="Return the last N matches in chronological order")
    cmds.add_parser("unlink").add_argument("codex_id")
    args = parser.parse_args()
    if args.cmd == "install":
        for side in ("codex", "claude"):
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
    elif args.cmd == "listen":
        try:
            listen(args.request, args.timeout, args.resume)
        except KeyboardInterrupt:
            parser.exit(130, "监听已中断。带 ID 的请求可用 listen --resume ID 继续。\n")
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "send":
        try:
            print(send(args.side, args.message, result_for=args.result_for, progress_for=args.progress_for))
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "create":
        try:
            create_peer(args.side, Path.cwd().resolve())
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            parser.exit(1, f"{exc}\n")
    elif args.cmd == "bind":
        try:
            bind(args.side, args.peer, Path.cwd(), args.replace_peer_of)
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.exit(1, f"{exc}\n")
    else:
        con = database()
        if args.cmd == "history":
            if args.peer_of:
                side = args.peer_of
                variable = "CODEX_THREAD_ID" if side == "codex" else "CLAUDE_CODE_SESSION_ID"
                pair = con.execute(f"SELECT * FROM codex_pairs WHERE {side}=?", (os.environ.get(variable),)).fetchone()
                if not in_paired_workspace(pair):
                    parser.error("No paired session in this workspace")
                args.sid = pair["claude" if side == "codex" else "codex"]
            r = con.execute("SELECT * FROM codex_pairs WHERE codex=? OR claude=?", (args.sid, args.sid)).fetchone()
            if not r:
                parser.error("No such paired session")
            with con:
                collect(con, "codex" if r["codex"] == args.sid else "claude", args.sid)
            if args.limit is not None and args.limit < 1:
                parser.error("--limit must be positive")
            # Keep the original unfiltered history format for existing callers.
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
        row = con.execute("SELECT * FROM codex_pairs WHERE codex=?", (args.codex_id,)).fetchone()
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
