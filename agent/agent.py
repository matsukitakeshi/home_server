#!/usr/bin/env python3
"""Zulip → Claude Code の個人エージェント。

- Zulip の Real-time Events API で新着を受け取る（受信用の HTTP ポートは持たない）
- Bot への DM、またはチャンネルでの Bot メンションを依頼として SQLite に記録
- ワーカーが 1 件ずつ claude -p を実行し、元の DM / 同じトピックへ返信
- 会話キー（DM の参加者 / チャンネル+トピック）ごとに Claude のセッションを継続

コマンド（本文がこれだけのとき）:
  /new        この会話のセッションを捨てて新しく始める
  /cd <path>  この会話の作業ディレクトリを変更（セッションも新しくなる）
  /status     この会話のセッション情報とキューの状況
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

import requests
import zulip

# ---------------------------------------------------------------- 設定
ZULIPRC = os.environ.get("ZULIPRC", "/mnt/ssd/agent/zuliprc")
DB_PATH = os.environ.get("AGENT_DB", "/mnt/ssd/agent/agent.db")
DEFAULT_CWD = os.environ.get("AGENT_DEFAULT_CWD", "/mnt/ssd/agent/workspace")
ALLOWED_SENDERS = [s.strip() for s in os.environ.get("AGENT_ALLOWED_SENDERS", "").split(",") if s.strip()]
DM_IDLE_RESET_HOURS = float(os.environ.get("AGENT_DM_IDLE_RESET_HOURS", "6"))
JOB_TIMEOUT_SEC = int(os.environ.get("AGENT_JOB_TIMEOUT_SEC", "1800"))
PROGRESS_INTERVAL_SEC = float(os.environ.get("AGENT_PROGRESS_INTERVAL_SEC", "5"))
REQUIRE_MOUNT = os.environ.get("AGENT_REQUIRE_MOUNT", "/mnt/ssd")
RUN_CLAUDE = str(Path(__file__).resolve().parent / "run_claude.sh")
ZULIP_MAX_LEN = 9500  # Zulip の上限 10000 文字に余裕を持たせる
# 添付のやり取り用の一時フォルダ（依頼ごとに <message_id>/in と out を作る）
FILES_DIR = os.environ.get("AGENT_FILES_DIR", "/tmp/zulip-agent")
FILES_KEEP_DAYS = float(os.environ.get("AGENT_FILES_KEEP_DAYS", "3"))
MAX_OUT_FILES = 10
MAX_OUT_BYTES = 25 * 1024 * 1024  # Zulip の既定のアップロード上限

log = logging.getLogger("agent")


# ---------------------------------------------------------------- DB
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    message_id      INTEGER PRIMARY KEY,
    conv_key        TEXT NOT NULL,
    sender_id       INTEGER NOT NULL,
    body            TEXT NOT NULL,
    reply_to        TEXT NOT NULL,          -- JSON
    status          TEXT NOT NULL,          -- queued|running|done|failed|interrupted|ignored
    progress_msg_id INTEGER,
    session_id      TEXT,
    error           TEXT,
    created_at      REAL NOT NULL,
    started_at      REAL,
    finished_at     REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, message_id);
CREATE TABLE IF NOT EXISTS sessions (
    conv_key     TEXT PRIMARY KEY,
    session_id   TEXT,                      -- NULL = 次回は新規
    cwd          TEXT NOT NULL,
    last_used_at REAL NOT NULL
);
"""


def db_connect() -> sqlite3.Connection:
    # 接続はクラスごとに1つ作り、そのクラスを動かす1スレッドだけが使う
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


# ---------------------------------------------------------------- Zulip ヘルパー
class Zulip:
    def __init__(self) -> None:
        self.client = zulip.Client(config_file=ZULIPRC, client="home-agent")
        profile = self.client.get_profile()
        if profile.get("result") != "success":
            raise RuntimeError(f"get_profile failed: {profile}")
        self.bot_id: int = profile["user_id"]
        self.bot_name: str = profile["full_name"]
        self.allowed_ids = self._resolve_allowed(ALLOWED_SENDERS)
        log.info("bot=%s(%d) allowed=%s", self.bot_name, self.bot_id, sorted(self.allowed_ids))

    def _resolve_allowed(self, entries: list[str]) -> set[int]:
        ids: set[int] = set()
        for e in entries:
            if e.isdigit():
                ids.add(int(e))
                continue
            r = self.client.call_endpoint(url=f"users/{e}", method="GET")
            if r.get("result") != "success":
                raise RuntimeError(f"許可ユーザー {e} が見つかりません: {r.get('msg')}")
            ids.add(r["user"]["user_id"])
        if not ids:
            raise RuntimeError("AGENT_ALLOWED_SENDERS が空です")
        return ids

    def send(self, reply_to: dict, content: str) -> int | None:
        req = dict(reply_to, content=content)
        r = self.client.send_message(req)
        if r.get("result") != "success":
            log.error("send failed: %s", r)
            return None
        return r["id"]

    def edit(self, message_id: int, content: str) -> bool:
        r = self.client.update_message({"message_id": message_id, "content": content})
        if r.get("result") != "success":
            log.warning("edit failed: %s", r)
            return False
        return True

    def site(self) -> str:
        return self.client.base_url.rstrip("/").removesuffix("/api")

    def download_upload(self, path: str, dest_dir: Path) -> Path:
        """/user_uploads/<realm>/<...>/<name> を Bot の認証で取得して保存する。"""
        rel = path.removeprefix("/user_uploads/")
        auth = (self.client.email, self.client.api_key)
        r = requests.get(f"{self.client.base_url}v1/user_uploads/{rel}", auth=auth, timeout=30)
        r.raise_for_status()
        temp_url = r.json()["url"]  # 一時的なダウンロード URL
        r = requests.get(self.site() + temp_url, timeout=120)
        r.raise_for_status()
        name = safe_filename(urllib.parse.unquote(rel.rsplit("/", 1)[-1]))
        dest = unique_path(dest_dir / name)
        dest.write_bytes(r.content)
        return dest

    def upload(self, path: Path) -> str | None:
        with open(path, "rb") as f:
            r = self.client.upload_file(f)
        if r.get("result") != "success":
            log.error("upload failed for %s: %s", path, r)
            return None
        return r.get("url") or r.get("uri")

    def react(self, message_id: int, emoji: str) -> None:
        self.client.add_reaction({"message_id": message_id, "emoji_name": emoji})

    def unreact(self, message_id: int, emoji: str) -> None:
        self.client.remove_reaction({"message_id": message_id, "emoji_name": emoji})


def safe_filename(name: str) -> str:
    name = re.sub(r"[^\w.\-]+", "_", name).strip("._") or "file"
    return name[:120]


def unique_path(p: Path) -> Path:
    i = 1
    out = p
    while out.exists():
        out = p.with_name(f"{p.stem}_{i}{p.suffix}")
        i += 1
    return out


def job_dirs(message_id: int) -> tuple[Path, Path]:
    base = Path(FILES_DIR) / str(message_id)
    inbox, outbox = base / "in", base / "out"
    for d in (Path(FILES_DIR), base, inbox, outbox):
        d.mkdir(mode=0o700, exist_ok=True)
    return inbox, outbox


def cleanup_files(max_age_days: float) -> None:
    root = Path(FILES_DIR)
    if not root.is_dir():
        return
    limit = time.time() - max_age_days * 86400
    for d in root.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < limit:
                shutil.rmtree(d)
        except OSError:
            log.exception("cleanup failed: %s", d)


UPLOAD_LINK_RE = re.compile(r"\[([^\]]*)\]\((/user_uploads/[^)\s]+)\)|(?<![\w(])(/user_uploads/\S+)")


def split_message(text: str, limit: int = ZULIP_MAX_LEN) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks


# ---------------------------------------------------------------- 受信
class Listener:
    def __init__(self, z: Zulip, wake: threading.Event) -> None:
        self.z = z
        self.wake = wake
        self.db = db_connect()
        mention = re.escape(z.bot_name)
        self.mention_re = re.compile(rf"@_?\*\*{mention}(\|\d+)?\*\*")

    # 会話キーと返信先
    def conv_of(self, msg: dict) -> tuple[str, dict]:
        if msg["type"] == "private":
            ids = sorted({u["id"] for u in msg["display_recipient"]})
            others = [i for i in ids if i != self.z.bot_id] or ids
            return "dm:" + ",".join(map(str, ids)), {"type": "private", "to": others}
        topic = msg["subject"]
        return (f"stream:{msg['stream_id']}:{topic}",
                {"type": "stream", "to": msg["stream_id"], "topic": topic})

    def is_request(self, msg: dict, flags: list[str]) -> bool:
        if msg["sender_id"] == self.z.bot_id:
            return False
        if msg["type"] == "private":
            return True
        return "mentioned" in flags

    def handle(self, msg: dict, flags: list[str]) -> None:
        if not self.is_request(msg, flags):
            return
        mid = msg["id"]
        if msg["sender_id"] not in self.z.allowed_ids:
            log.info("ignore message %d from unauthorized sender %d", mid, msg["sender_id"])
            self.db.execute(
                "INSERT OR IGNORE INTO jobs(message_id, conv_key, sender_id, body, reply_to, status, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (mid, "-", msg["sender_id"], "", "{}", "ignored", time.time()))
            return
        conv_key, reply_to = self.conv_of(msg)
        body = self.mention_re.sub("", msg["content"]).strip()
        cur = self.db.execute(
            "INSERT OR IGNORE INTO jobs(message_id, conv_key, sender_id, body, reply_to, status, created_at)"
            " VALUES (?,?,?,?,?, 'queued', ?)",
            (mid, conv_key, msg["sender_id"], body, json.dumps(reply_to, ensure_ascii=False), time.time()))
        if cur.rowcount:
            log.info("queued message %d conv=%s", mid, conv_key)
            try:
                self.z.react(mid, "eyes")
            except Exception:  # noqa: BLE001
                log.exception("react failed")
            self.wake.set()

    def catch_up(self) -> None:
        """停止中に届いた依頼を拾う。初回起動（jobs が空）は過去分を処理しない。"""
        row = self.db.execute("SELECT MAX(message_id) FROM jobs").fetchone()
        last = row[0]
        if last is None:
            log.info("first start: skip catch-up")
            return
        for narrow in ([{"operator": "is", "operand": "dm"}],
                       [{"operator": "is", "operand": "mentioned"}]):
            r = self.z.client.get_messages({
                "anchor": last, "num_before": 0, "num_after": 200,
                "narrow": narrow, "apply_markdown": False})
            if r.get("result") != "success":
                log.error("catch-up failed: %s", r)
                continue
            for m in r["messages"]:
                if m["id"] > last:
                    self.handle(m, m.get("flags", []))

    def run(self) -> None:
        while True:
            try:
                reg = self.z.client.register(event_types=["message"], apply_markdown=False)
                if reg.get("result") != "success":
                    raise RuntimeError(f"register failed: {reg}")
                queue_id, last_event_id = reg["queue_id"], reg["last_event_id"]
                log.info("event queue registered")
                self.catch_up()
                while True:
                    r = self.z.client.get_events(queue_id=queue_id, last_event_id=last_event_id)
                    if r.get("result") != "success":
                        if r.get("code") == "BAD_EVENT_QUEUE_ID":
                            log.info("event queue expired; re-register")
                            break
                        raise RuntimeError(f"get_events failed: {r}")
                    for ev in r["events"]:
                        last_event_id = max(last_event_id, ev["id"])
                        if ev["type"] == "message":
                            self.handle(ev["message"], ev.get("flags", []))
            except Exception:  # noqa: BLE001
                log.exception("listener error; retry in 10s")
                time.sleep(10)


# ---------------------------------------------------------------- 実行
class Worker:
    def __init__(self, z: Zulip, wake: threading.Event) -> None:
        self.z = z
        self.wake = wake
        self.db = db_connect()

    def recover(self) -> None:
        """前回 running のまま落ちたジョブは再実行せず通知だけする（書き込みの二重実行防止）。"""
        rows = self.db.execute("SELECT * FROM jobs WHERE status='running'").fetchall()
        for job in rows:
            self.db.execute("UPDATE jobs SET status='interrupted', finished_at=? WHERE message_id=?",
                            (time.time(), job["message_id"]))
            text = ("⚠️ 前回の作業はエージェントの再起動で中断されました。自動では再実行しません。\n"
                    "続ける場合は「続けて」などと送ってください（会話の履歴は残っています）。")
            if job["progress_msg_id"]:
                self.z.edit(job["progress_msg_id"], text)
            else:
                self.z.send(json.loads(job["reply_to"]), text)

    def run(self) -> None:
        self.recover()
        while True:
            job = self.db.execute(
                "SELECT * FROM jobs WHERE status='queued' ORDER BY message_id LIMIT 1").fetchone()
            if job is None:
                self.wake.wait(timeout=30)
                self.wake.clear()
                continue
            try:
                self.process(job)
            except Exception as e:  # noqa: BLE001
                log.exception("job %d failed", job["message_id"])
                self.db.execute("UPDATE jobs SET status='failed', error=?, finished_at=? WHERE message_id=?",
                                (repr(e), time.time(), job["message_id"]))
                self.z.send(json.loads(job["reply_to"]), f"❌ エージェント内部エラー: `{e!r}`")

    # ---- セッション
    def get_session(self, conv_key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM sessions WHERE conv_key=?", (conv_key,)).fetchone()

    def set_session(self, conv_key: str, session_id: str | None, cwd: str) -> None:
        self.db.execute(
            "INSERT INTO sessions(conv_key, session_id, cwd, last_used_at) VALUES (?,?,?,?)"
            " ON CONFLICT(conv_key) DO UPDATE SET session_id=excluded.session_id, cwd=excluded.cwd,"
            " last_used_at=excluded.last_used_at",
            (conv_key, session_id, cwd, time.time()))

    # ---- コマンド
    def command(self, job: sqlite3.Row, reply_to: dict) -> str | None:
        body = job["body"].strip()
        conv_key = job["conv_key"]
        sess = self.get_session(conv_key)
        cwd = sess["cwd"] if sess else DEFAULT_CWD
        if body == "/new":
            self.set_session(conv_key, None, cwd)
            return f"🆕 新しい会話を始めます（作業ディレクトリ: `{cwd}`）"
        if body.startswith("/cd"):
            path = os.path.expanduser(body[3:].strip() or DEFAULT_CWD)
            if not os.path.isdir(path):
                return f"❌ ディレクトリがありません: `{path}`"
            path = os.path.realpath(path)
            self.set_session(conv_key, None, path)
            return f"📁 作業ディレクトリを `{path}` にしました。次の発言から新しい会話になります"
        if body == "/restart":
            # 返信・記録を済ませてから終了し、systemd（Restart=always）に起動し直してもらう
            self.z.send(reply_to, "🔄 エージェントを再起動します（10秒ほどで戻ります）")
            self.db.execute("UPDATE jobs SET status='done', finished_at=? WHERE message_id=?",
                            (time.time(), job["message_id"]))
            self._done_reaction(job["message_id"])
            log.info("restart requested")
            os._exit(0)
        if body == "/status":
            queued = self.db.execute("SELECT COUNT(*) FROM jobs WHERE status='queued'").fetchone()[0]
            sid = sess["session_id"] if sess else None
            return (f"会話キー: `{conv_key}`\nセッション: `{sid or '(なし: 次回新規)'}`\n"
                    f"作業ディレクトリ: `{cwd}`\n待ち: {queued} 件")
        return None

    # ---- 1 件処理
    def process(self, job: sqlite3.Row) -> None:
        mid = job["message_id"]
        reply_to = json.loads(job["reply_to"])
        conv_key = job["conv_key"]

        if job["body"].startswith("/"):
            text = self.command(job, reply_to)
            if text is not None:
                self.z.send(reply_to, text)
                self.db.execute("UPDATE jobs SET status='done', finished_at=? WHERE message_id=?",
                                (time.time(), mid))
                self._done_reaction(mid)
                return

        sess = self.get_session(conv_key)
        cwd = sess["cwd"] if sess else DEFAULT_CWD
        session_id = sess["session_id"] if sess else None
        if session_id and conv_key.startswith("dm:") and DM_IDLE_RESET_HOURS > 0:
            if time.time() - sess["last_used_at"] > DM_IDLE_RESET_HOURS * 3600:
                log.info("conv %s idle; new session", conv_key)
                session_id = None
        mode = "resume" if session_id else "new"
        if not session_id:
            session_id = str(uuid.uuid4())
            # クラッシュしても対応が残るよう、起動前に保存する
            self.set_session(conv_key, session_id, cwd)
            mode = "new"

        progress_id = self.z.send(reply_to, "⏳ 作業中…")
        self.db.execute(
            "UPDATE jobs SET status='running', started_at=?, progress_msg_id=?, session_id=? WHERE message_id=?",
            (time.time(), progress_id, session_id, mid))

        inbox, outbox = job_dirs(mid)
        prompt = self.prepare_prompt(job["body"], inbox, outbox)

        result = self.run_claude(prompt, cwd, mode, session_id, progress_id)
        if (mode == "resume" and result["result"] is None
                and "No conversation found" in result["stderr"]):
            log.warning("session %s not found in %s; starting new", session_id, cwd)
            session_id = str(uuid.uuid4())
            self.set_session(conv_key, session_id, cwd)
            result = self.run_claude(prompt, cwd, "new", session_id, progress_id)

        final_sid = result["session_id"] or session_id
        self.set_session(conv_key, final_sid, cwd)

        if result["result"] is not None and not result["is_error"]:
            text, status, err = result["result"] or "（空の応答）", "done", None
        else:
            detail = result["result"] or result["stderr"][-1500:] or f"exit={result['returncode']}"
            text, status, err = f"❌ 失敗しました\n```\n{detail}\n```", "failed", detail
        text += self.attach_outbox(outbox)
        chunks = split_message(text)
        if progress_id:
            self.z.edit(progress_id, chunks[0])
        else:
            self.z.send(reply_to, chunks[0])
        for c in chunks[1:]:
            self.z.send(reply_to, c)

        self.db.execute(
            "UPDATE jobs SET status=?, error=?, session_id=?, finished_at=? WHERE message_id=?",
            (status, err, final_sid, time.time(), mid))
        self._done_reaction(mid, ok=(status == "done"))
        cleanup_files(FILES_KEEP_DAYS)

    # ---- 添付ファイル
    def prepare_prompt(self, body: str, inbox: Path, outbox: Path) -> str:
        """添付リンクをダウンロードしてローカルパスに置き換え、送信用フォルダを案内する。"""
        def repl(m: re.Match) -> str:
            label, path = (m.group(1), m.group(2)) if m.group(2) else ("", m.group(3))
            try:
                local = self.z.download_upload(path, inbox)
            except Exception as e:  # noqa: BLE001
                log.exception("download failed: %s", path)
                return f"{m.group(0)}（添付の取得に失敗: {e!r}）"
            log.info("downloaded %s -> %s", path, local)
            return f"{label}（添付ファイル: {local}）" if label else f"（添付ファイル: {local}）"

        text = UPLOAD_LINK_RE.sub(repl, body)
        return (f"{text}\n\n---\n[エージェントより] 添付ファイルは上記のパスに保存済み（Read で開ける）。"
                f"ユーザーに画像・PDF などのファイルを返す場合は {outbox}/ に保存すること"
                "（返信に自動で添付される。本文でファイル名に触れればよく、パスを書く必要はない）。")

    def attach_outbox(self, outbox: Path) -> str:
        files = sorted(p for p in outbox.iterdir() if p.is_file())
        if not files:
            return ""
        lines, skipped = [], []
        for p in files[:MAX_OUT_FILES]:
            if p.stat().st_size > MAX_OUT_BYTES:
                skipped.append(f"{p.name}（25MB 超）")
                continue
            url = self.z.upload(p)
            if url:
                lines.append(f"[{p.name}]({url})")
            else:
                skipped.append(f"{p.name}（アップロード失敗）")
        skipped += [f"{p.name}（{MAX_OUT_FILES}件超）" for p in files[MAX_OUT_FILES:]]
        out = ""
        if lines:
            out += "\n\n📎 " + "\n📎 ".join(lines)
        if skipped:
            out += "\n\n⚠️ 添付できなかったファイル: " + "、".join(skipped)
        return out

    def _done_reaction(self, mid: int, ok: bool = True) -> None:
        try:
            self.z.unreact(mid, "eyes")
            self.z.react(mid, "check" if ok else "cross_mark")
        except Exception:  # noqa: BLE001
            log.exception("reaction failed")

    def run_claude(self, body: str, cwd: str, mode: str, session_id: str,
                   progress_id: int | None) -> dict:
        out = {"result": None, "is_error": False, "session_id": None,
               "stderr": "", "returncode": None, "meta": ""}
        log.info("claude %s session=%s cwd=%s", mode, session_id, cwd)
        proc = subprocess.Popen(
            [RUN_CLAUDE, mode, session_id], cwd=cwd, text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=True)
        stderr_buf: list[str] = []
        t_err = threading.Thread(target=lambda: stderr_buf.extend(proc.stderr), daemon=True)
        t_err.start()
        proc.stdin.write(body)
        proc.stdin.close()

        started = time.time()
        last_update = 0.0
        last_action = ""

        def kill_on_timeout() -> None:
            if proc.poll() is None:
                log.warning("timeout; killing claude")
                os.killpg(proc.pid, signal.SIGTERM)
        timer = threading.Timer(JOB_TIMEOUT_SEC, kill_on_timeout)
        timer.start()
        try:
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                et = ev.get("type")
                if et == "system" and ev.get("subtype") == "init":
                    out["session_id"] = ev.get("session_id") or out["session_id"]
                elif et == "assistant":
                    for block in ev.get("message", {}).get("content", []):
                        if block.get("type") == "tool_use":
                            last_action = describe_tool(block)
                elif et == "result":
                    out["result"] = ev.get("result")
                    out["is_error"] = bool(ev.get("is_error"))
                    out["session_id"] = ev.get("session_id") or out["session_id"]
                    dur = ev.get("duration_ms")
                    out["meta"] = f"{dur/1000:.0f}s" if dur else ""
                now = time.time()
                if progress_id and now - last_update >= PROGRESS_INTERVAL_SEC:
                    last_update = now
                    msg = f"⏳ 作業中…（{now - started:.0f}秒）"
                    if last_action:
                        msg += f"\n直近: {last_action}"
                    self.z.edit(progress_id, msg)
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        t_err.join(timeout=5)
        out["stderr"] = "".join(stderr_buf)
        out["returncode"] = proc.returncode
        if time.time() - started >= JOB_TIMEOUT_SEC and out["result"] is None:
            out["result"] = f"タイムアウト（{JOB_TIMEOUT_SEC}秒）で中断しました"
            out["is_error"] = True
        return out


def describe_tool(block: dict) -> str:
    name = block.get("name", "?")
    inp = block.get("input", {}) or {}
    detail = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
    detail = str(detail).replace("\n", " ").replace("`", "'")
    if len(detail) > 80:
        detail = detail[:77] + "..."
    return f"🔧 {name} `{detail}`" if detail else f"🔧 {name}"


# ---------------------------------------------------------------- main
def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    if REQUIRE_MOUNT and not os.path.ismount(REQUIRE_MOUNT):
        log.error("%s がマウントされていません。終了します", REQUIRE_MOUNT)
        sys.exit(1)
    os.makedirs(DEFAULT_CWD, exist_ok=True)
    with db_connect() as conn:
        conn.executescript(SCHEMA)

    # 受信の long-poll と送信が同じ HTTP セッションを取り合わないよう、クライアントを分ける
    wake = threading.Event()
    listener = Listener(Zulip(), wake)
    worker = Worker(Zulip(), wake)
    threading.Thread(target=listener.run, name="listener", daemon=True).start()
    worker.run()


if __name__ == "__main__":
    main()
