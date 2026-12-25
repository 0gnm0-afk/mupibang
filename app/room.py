# 우리방 room.py v1.7.0 — 피클·뮤즈 대화방 공통 규칙 모듈 (Python 3.12 표준 라이브러리만 사용)
VERSION = "1.7.0"

import argparse
import datetime
import hashlib
import hmac
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

KST = datetime.timezone(datetime.timedelta(hours=9))

DEFAULTS = {
    # 노션 주소는 코드에 적지 않는다. 앱의 '노션에 방 만들기'와 뮤즈의 connect가 room.db에 적는다.
    "db_id": "",
    "notion_version": "2022-06-28",
    "timeout": 5.0,
    "lease_minutes": 20,
    "daily_msg_limit": 40,
    "daily_wake_limit": 20,
    "thread_msg_limit": 3,
    "routine_start": "06:40",
    "routine_end": "07:00",
    "stale_hours": 1.0,
    "live_idle_min": 10,  # 모여 있을 때 내 새 글이 이만큼 없으면 나간다
    "live_hold_sec": 180,  # 모여 있는 동안 자동 확인을 쉬게 하는 시간(계속 늘어난다)
    "wake_phrase": "대화방에 볼 것이 있다",
    "heartbeat_min_interval_sec": 1800,
    # 보낸이 확인: '나'·'피클' 글은 우리방-피클 연결의 봇 ID, '뮤즈' 글은 우리방-뮤즈 연결의 봇 ID로 대조한다.
    # 둘 다 연결할 때 room.db에 적힌다. 비어 있으면 그쪽 글은 처리하지 않는다.
    "pickle_creator_id": "",
    "muse_creator_id": "",
    # 피클이 앱 말고 자기 노션 연결로 쓴 글도 받아 주려면 그 연결의 봇 ID를 넣는다. 보통은 비워 둔다.
    "pickle_cli_creator_id": "",
}

ROLE_DISPLAY = {"pickle": "피클", "muse": "뮤즈"}
DISPLAY_ROLE = {"피클": "pickle", "뮤즈": "muse"}
STATUS_FIELD = {"pickle": "피클 상태", "muse": "뮤즈 상태"}
STATUS_KEY = {"pickle": "pickle_status", "muse": "muse_status"}
SENDER_COLUMN = {"피클": "pickle", "뮤즈": "muse"}

SEND_KINDS = ("질문", "인계", "공유", "관찰", "기억후보", "확인필요")
WAKE_KINDS = ("질문", "인계")
TASK_STATES = ("할 일", "예약 필요", "예약됨", "끝")
MEMORY_STATES = ("후보", "요즘", "확인 전", "확정", "아님", "취소")
BASIS_VALUES = ("기억해 달라고 함", "직접 들음", "확인함", "추측")
LIVE_END_RE = re.compile(r"^(?:이제\s*)?(?:끝|끝났어|끝내자|그만|그만하자|나가|나가자|해산|종료|여기까지)[\s!.~ㅎㅋ]*$")

# 필수 민감 정보 필터 — 비밀번호·인증번호·카드번호·주민번호·API 키 모양이면 거절
SENSITIVE_PATTERNS = [
    ("주민번호", re.compile(r"(?<!\d)\d{6}[-\s]?[1-8]\d{6}(?!\d)")),
    ("카드번호", re.compile(r"(?<!\d)(?:\d{4}[-\s]?){3}\d{4}(?!\d)")),
    ("카드번호", re.compile(r"(?<!\d)\d{13,19}(?!\d)")),
    ("인증번호", re.compile(r"(인증\s*번호|인증\s*코드|verification\s*code|\botp\b)\s*[:：]?\s*\d{4,8}", re.I)),
    ("비밀번호", re.compile(r"(비밀\s*번호|패스\s*워드|password|passwd|\bpwd\b)\s*[:：=]?\s*[A-Za-z0-9!@#$%^&*._\-]{4,}", re.I)),
    ("API 키", re.compile(r"(api[\s_\-]?key|secret[\s_\-]?key|access[\s_\-]?token|bearer)\s*[:：=]?\s*[A-Za-z0-9_\-]{12,}", re.I)),
    ("API 키", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("API 키", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("API 키", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("API 키", re.compile(r"\b(?:ntn|secret)_[A-Za-z0-9]{20,}")),
    ("API 키", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS lease(
  msg_id TEXT PRIMARY KEY, lease_id TEXT, run_id TEXT, expires_at TEXT, attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS outbox(
  msg_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT, ts TEXT, retries INTEGER NOT NULL DEFAULT 0, last_error TEXT);
CREATE TABLE IF NOT EXISTS daily(
  day_key TEXT PRIMARY KEY, routine_checked INTEGER NOT NULL DEFAULT 0, wake_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS memory_ops(
  op_id TEXT PRIMARY KEY, op_type TEXT, target_code TEXT, version INTEGER, content TEXT, status TEXT, detail TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS memory_cancelled(
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT, normalized_text TEXT, source_msg_id TEXT, cancelled_at TEXT);
CREATE TABLE IF NOT EXISTS user_sent(
  msg_id TEXT PRIMARY KEY, created_at TEXT);
CREATE TABLE IF NOT EXISTS user_send_claim(
  msg_id TEXT PRIMARY KEY, ts TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY, value TEXT);
"""


class NotionError(Exception):
    def __init__(self, kind, status=None, code="", detail=""):
        self.kind = kind  # "failed" | "unknown"
        self.status = status
        self.code = code
        self.detail = detail
        super().__init__("%s:%s:%s" % (kind, status, code))


# ── 시각 ─────────────────────────────────────────────────────────────
def now_kst():
    return datetime.datetime.now(KST)


def to_kst(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(KST)


def parse_iso(s):
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return to_kst(dt)


def iso(dt=None):
    dt = dt or now_kst()
    return to_kst(dt).replace(microsecond=0).isoformat()


def day_key_for(dt=None):
    d = to_kst(dt or now_kst())
    if d.hour < 4:
        d = d - datetime.timedelta(days=1)
    return d.date().isoformat()


def day_window(dt=None):
    k = to_kst(dt or now_kst())
    start_date = (k - datetime.timedelta(hours=4)).date()
    s = datetime.datetime(start_date.year, start_date.month, start_date.day, 4, 0, tzinfo=KST)
    return s, s + datetime.timedelta(days=1)


def in_window(ts, start, end):
    dt = parse_iso(ts)
    return bool(dt and start <= dt < end)


# ── 해시 ─────────────────────────────────────────────────────────────
def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_password(pw, iterations=120000, salt=None):
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", (pw or "").encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (iterations, salt.hex(), dk.hex())


def verify_password(pw, stored):
    try:
        algo, it, salt_hex, hash_hex = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", (pw or "").encode("utf-8"), bytes.fromhex(salt_hex), int(it))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def find_sensitive(text):
    t = text or ""
    for label, rx in SENSITIVE_PATTERNS:
        if rx.search(t):
            return label
    return None


def first_line(text, limit=40):
    line = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    return line[:limit]


def _epoch_seconds(v):
    """epoch 초 숫자 / ISO 문자열 / aware datetime을 epoch 초(float)로 바꾼다. 못 읽으면 None."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, datetime.datetime):
        return to_kst(v).timestamp()
    s = str(v).strip()
    try:
        return float(s)
    except ValueError:
        dt = parse_iso(s)
        return dt.timestamp() if dt else None


def filter_hook_wake_ids(msg_ids, last_woken_map, now, cooldown_sec=600):
    """훅 전용 순수 헬퍼(읽기/쓰기 없음). check()의 msg_ids 목록에 '같은 글은 10분 안에 다시 깨우지 않고,
    처음 보는 글이면 바로 깨운다' 규칙을 적용한다.

    msg_ids: check()가 돌려준 깨울 글ID 목록
    last_woken_map: {msg_id: 마지막으로 깨운 시각} — epoch 초(숫자) 또는 ISO 문자열/aware datetime
    now: 지금 시각 — epoch 초(숫자) 또는 ISO 문자열/aware datetime
    cooldown_sec: 같은 글 재기상 금지 간격(기본 600초 = 10분)
    반환: {"should_wake": bool, "wake_ids": [...], "last_woken": {msg_id: epoch초 int}}
      - should_wake: 이번에 깨워야 하면 True (새 글이거나 마지막 기상에서 cooldown_sec이 지난 글이 하나라도 있을 때)
      - wake_ids: 이번에 깨우는 대상 글ID 목록
      - last_woken: 갱신된 맵(깨운 글ID는 now로, 아직 cooldown 안인 글ID는 옛 시각 유지, cooldown이 지난 항목은 정리)
    """
    now_ep = _epoch_seconds(now)
    if now_ep is None:
        now_ep = time.time()
    cooldown = float(cooldown_sec)
    prev = {}
    for k, v in (last_woken_map or {}).items():
        ep = _epoch_seconds(v)
        if ep is not None:
            prev[str(k)] = ep
    wake_ids = []
    seen = set()
    for mid in (msg_ids or []):
        mid = str(mid)
        if not mid or mid in seen:
            continue
        seen.add(mid)
        last = prev.get(mid)
        if last is None or (now_ep - last) >= cooldown:
            wake_ids.append(mid)
    new_map = {}
    for mid, ts in prev.items():
        if mid in wake_ids or (now_ep - ts) < cooldown:
            new_map[mid] = int(ts) if float(ts).is_integer() else ts
    if wake_ids:
        stamp = int(now_ep) if float(now_ep).is_integer() else now_ep
        for mid in wake_ids:
            new_map[mid] = stamp
    return {"should_wake": bool(wake_ids), "wake_ids": wake_ids, "last_woken": new_map}


def _rich(text):
    text = text or ""
    items = []
    for i in range(0, len(text), 1800):
        items.append({"type": "text", "text": {"content": text[i:i + 1800]}})
    if not items:
        items.append({"type": "text", "text": {"content": ""}})
    return items


def _rich_plain(arr):
    return "".join((x.get("plain_text") or "") for x in (arr or []))


def block_text(block):
    t = block.get("type") or ""
    body = block.get(t) or {}
    return _rich_plain(body.get("rich_text") or [])


MEM_FIELD_SEP = " · "
_MEM_DATE_FIELD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?!\d)")
_MEM_PENDING_RE = re.compile(r"^확인\s*전")
_MEM_PENDING_FIELD_RE = re.compile(r"^확인\s*전(?:\s*,\s*M-\d{1,5}\s*대신)?$")
_MEM_REPLACES_FIELD_RE = re.compile(r"^M-\d{1,5}\s*대신$")
_MEM_REPLACES_RE = re.compile(r"(M-\d{1,5})\s*대신")


def normalize_memory_field(value):
    """저장할 분류·내용 안에 칸 구분자(' · ')가 있으면 빈칸 없는 '·'로 바꾼다.
    기억 줄의 칸 경계는 ' · ' 하나뿐이므로, 내용 속 ' · '가 새 칸을 만들지 않게 한다."""
    t = re.sub(r"\s+", " ", (value or "").strip())
    t = re.sub(r"\s*·\s*", "·", t)
    return t.strip()


def split_memory_fields(rest):
    """기억 줄 본문을 ' · '(앞뒤 빈칸 있는 가운뎃점)에서만 나눈다.
    '빵·과자'·'계정·보안'처럼 붙은 '·'는 칸이 아니라 그 칸의 글자로 남는다."""
    return [p.strip() for p in (rest or "").split(MEM_FIELD_SEP) if p.strip()]


def parse_memory_fields(rest, prefix="M"):
    """`[M-004]` 꼬리표 뒤 본문(`분류 · 내용 · 근거… · 날짜 · 확인 전`)을 나눈다.
    - 날짜 칸(YYYY-MM-DD로 시작)은 뒤에서부터 찾는다(옛 버그로 날짜 뒤에 말이 붙어도 날짜는 찾는다).
    - 내용과 날짜 사이의 칸은 모두 근거(basis)로 ' · '로 이어 합친다(M-018의 근거 두 칸 등).
    - '확인 전'은 날짜 뒤 칸만 보고 판단한다. 날짜가 없는 줄은 마지막 칸이
      '확인 전' 표시 한 칸(예: '확인 전', '확인 전, M-017 대신')일 때만 확인 전으로 본다."""
    fields = split_memory_fields(rest)
    date = ""
    di = -1
    for i in range(len(fields) - 1, -1, -1):
        dm = _MEM_DATE_FIELD_RE.match(fields[i])
        if dm:
            date = dm.group(1)
            di = i
            break
    if di >= 0:
        head = fields[:di]
        tail = fields[di + 1:]
    else:
        last = fields[-1] if fields else ""
        if last and (_MEM_PENDING_FIELD_RE.match(last) or _MEM_REPLACES_FIELD_RE.match(last)):
            head = fields[:-1]
            tail = [last]
        else:
            head = fields
            tail = []
    pending = False
    replaces = ""
    for t in tail:
        if _MEM_PENDING_RE.match(t):
            pending = True
        rm = _MEM_REPLACES_RE.search(t)
        if rm:
            replaces = rm.group(1)
    return {
        "category": head[0] if head else "",
        "body": head[1] if len(head) > 1 else "",
        "basis": " · ".join(head[2:]) if len(head) > 2 else "",
        "date": date,
        "pending": bool(pending and prefix == "M"),
        "replaces": replaces,
    }


def parse_memory_line(text, block_id=""):
    raw = (text or "").strip()
    m = re.match(r"^\[([MN])-(\d{1,5})\]\s*(.*)$", raw)
    if not m:
        return None
    prefix, num, rest = m.group(1), int(m.group(2)), m.group(3).strip()
    return {
        "block_id": block_id,
        "text": raw,
        "prefix": prefix,
        "number": num,
        "code": "%s-%03d" % (prefix, num),
        **parse_memory_fields(rest, prefix),
        "version": sha256_hex(raw)[:16],
    }


def parse_page(page):
    pr = page.get("properties") or {}

    def sel(name):
        v = pr.get(name) or {}
        return ((v.get("select") or {}).get("name") or "")

    def multi(name):
        v = pr.get(name) or {}
        return [o.get("name") for o in (v.get("multi_select") or []) if o.get("name")]

    def text(name):
        v = pr.get(name) or {}
        return _rich_plain(v.get("rich_text") or []).strip()

    def date(name):
        v = pr.get(name) or {}
        return ((v.get("date") or {}).get("start") or "")

    title = _rich_plain((pr.get("내용") or {}).get("title") or [])
    return {
        "page_id": page.get("id", ""),
        "msg_id": text("글ID"),
        "content": title,
        "sender": sel("보낸이"),
        "recipients": multi("받는이"),
        "kind": sel("종류"),
        "pickle_status": sel("피클 상태"),
        "muse_status": sel("뮤즈 상태"),
        "topic": text("주제"),
        "topic_id": text("주제ID"),
        "thread_id": text("구간ID"),
        "related": text("관련 글"),
        "basis": sel("근거"),
        "learned_at": date("알게 된 때"),
        "task_status": sel("업무 상태"),
        "due": date("기한"),
        "memory_status": sel("기억 상태"),
        "invalid": bool((pr.get("무효") or {}).get("checkbox")),
        "created_time": page.get("created_time", ""),
        "created_by": (page.get("created_by") or {}).get("id", ""),
        "last_edited_time": page.get("last_edited_time", ""),
        "last_edited_by": (page.get("last_edited_by") or {}).get("id", ""),
        "url": page.get("url", ""),
    }


def ended_threads(messages):
    return {m.get("thread_id") for m in messages if m.get("kind") == "종료" and m.get("thread_id")}


def answers_user(m):
    """내 글에 단 답인지. 내가 쓴 만큼만 생기므로 하루 글 한도에 넣지 않는다."""
    return m.get("kind") == "답" and m.get("recipients") == ["나"]


def signal_row(messages, which):
    target = "signal:" + which
    for m in messages:
        if m.get("msg_id") == target:
            return m
    return None


def is_paused(messages):
    row = signal_row(messages, "pause")
    if not row:
        return False
    return (row.get("topic") or "").strip().lower() == "on"


def _mono():
    return time.monotonic()


def _role_defaults(role):
    if role == "pickle":
        dd = os.environ.get("ROOM_DATA_DIR") or os.environ.get("DATA_DIR")
        if not dd:
            dd = _guess_pickle_dir()
        return {"data_dir": dd}
    base = os.environ.get("ROOM_HOOKS_STATE") or os.path.expanduser("~/hooks/state")
    return {"data_dir": base}


def _guess_pickle_dir():
    base = "/workspace/.mini-apps"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        names = []
    hits = [os.path.join(base, n) for n in names if os.path.exists(os.path.join(base, n, "room.db"))]
    if len(hits) == 1:
        return hits[0]
    if hits:
        hits.sort(key=lambda p: os.path.getmtime(os.path.join(p, "room.db")), reverse=True)
        return hits[0]
    return os.path.join(base, "wooribang")


class Room:
    def __init__(self, role=None, token_file=None, db_id=None,
                 state_path=None, data_dir=None, config=None):
        cfg = dict(DEFAULTS)
        if config:
            cfg.update(config)
        role = role or (config or {}).get("role") or os.environ.get("ROOM_ROLE") or "pickle"
        if role not in ("pickle", "muse"):
            raise ValueError("role must be 'pickle' or 'muse'")
        self.role = role
        self.display = ROLE_DISPLAY[role]
        if data_dir is None:
            data_dir = (config or {}).get("data_dir") or _role_defaults(role)["data_dir"]
        self.data_dir = data_dir
        self.state_path = (state_path or os.environ.get("ROOM_STATE_DB") or (config or {}).get("state_path")
                           or os.path.join(self.data_dir, "room.db"))
        tok_default = os.path.join(self.data_dir, "notion_token" if role == "pickle" else "room.token")
        self.token_file = token_file or os.environ.get("ROOM_TOKEN_FILE") or (config or {}).get("token_file") or tok_default
        self.db_id = db_id or os.environ.get("ROOM_DB_ID") or self.get_meta("db_id") or cfg["db_id"]
        self.notion_version = cfg["notion_version"]
        self.timeout = float(cfg["timeout"])
        self.lease_minutes = int(cfg["lease_minutes"])
        self.daily_msg_limit = int(cfg["daily_msg_limit"])
        self.daily_wake_limit = int(cfg["daily_wake_limit"])
        self.thread_msg_limit = int(cfg["thread_msg_limit"])
        self.routine_start = cfg["routine_start"]
        self.routine_end = cfg["routine_end"]
        self.stale_hours = float(cfg["stale_hours"])
        self.live_idle_min = float(cfg["live_idle_min"])
        self.live_hold_sec = int(cfg["live_hold_sec"])
        self._cfg_creators = {
            "pickle": (cfg.get("pickle_creator_id") or "").strip(),
            "muse": (cfg.get("muse_creator_id") or "").strip(),
            "pickle_cli": (cfg.get("pickle_cli_creator_id") or "").strip(),
        }
        self.heartbeat_min_interval = int(cfg.get("heartbeat_min_interval_sec") or 1800)
        self._creator_cache = None
        self._usent_cache = None
        self.deadline = None

    # ── SQLite ───────────────────────────────────────────────────────
    def _connect(self, readonly=False):
        if readonly:
            if not os.path.exists(self.state_path):
                return None
            uri = "file:%s?mode=ro" % urllib.parse.quote(self.state_path)
            con = sqlite3.connect(uri, uri=True, timeout=5)
            con.row_factory = sqlite3.Row
            return con
        d = os.path.dirname(os.path.abspath(self.state_path))
        if d:
            os.makedirs(d, exist_ok=True)
        con = sqlite3.connect(self.state_path, timeout=5, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout=5000")
        con.executescript(SCHEMA)
        return con

    def _ro_all(self, sql, params=()):
        con = self._connect(readonly=True)
        if con is None:
            return []
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def _ro_one(self, sql, params=()):
        rows = self._ro_all(sql, params)
        return rows[0] if rows else None

    def get_meta(self, key, default=None):
        row = self._ro_one("SELECT value FROM meta WHERE key=?", (key,))
        if row is None or row.get("value") is None:
            return default
        return row["value"]

    def set_meta(self, key, value):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, "" if value is None else str(value)))
            con.execute("COMMIT")
        finally:
            con.close()

    def get_toggles(self):
        return {key: self.get_meta("toggle_" + key) or "" for key in ("today", "long", "past")}

    # ── 생성자 ID / 보낸이 확인 ──────────────────────────────────
    def creator_ids(self):
        if self._creator_cache is None:
            out = {}
            for who, key in (("pickle", "pickle_creator_id"), ("muse", "muse_creator_id"),
                             ("pickle_cli", "pickle_cli_creator_id")):
                v = (self.get_meta(key) or "").strip()
                if not v:
                    v = (self._cfg_creators.get(who) or "").strip()
                if not v:
                    v = (os.environ.get("ROOM_" + key.upper()) or "").strip()
                if not v:
                    v = (DEFAULTS.get(key) or "").strip()
                out[who] = v
            self._creator_cache = out
        return dict(self._creator_cache)

    @staticmethod
    def _sender_result(verified, code, note=""):
        return {"verified": bool(verified), "code": code, "note": note}

    def sender_status(self, m, usent=None):
        """보낸이와 노션 생성자(created_by.id) 대조. usent는 앱 표시용(user_sent 목록)."""
        if m.get("kind") == "신호":
            return self._sender_result(True, "ok")
        sender = m.get("sender") or ""
        cb = m.get("created_by") or ""
        ids = self.creator_ids()
        pc = ids.get("pickle") or ""
        if sender == "나":
            if not pc:
                return self._sender_result(False, "pickle_creator_unset", "보낸이 확인 안 됨 — 우리방-피클 생성자 ID가 설정되지 않았어요")
            if cb != pc:
                return self._sender_result(False, "creator_mismatch", "보낸이 확인 안 됨 — '나' 글을 만든 연결이 우리방-피클이 아니에요")
            if usent is not None and m.get("msg_id") not in usent:
                return self._sender_result(False, "not_in_user_sent", "보낸이 확인 안 됨 — 앱이 보낸 기록이 없는 '나' 글")
            return self._sender_result(True, "ok")
        if sender == "피클":
            if not pc:
                return self._sender_result(False, "pickle_creator_unset", "보낸이 확인 안 됨 — 우리방-피클 생성자 ID가 설정되지 않았어요")
            allowed = {x for x in (pc, ids.get("pickle_cli") or "") if x}
            if cb not in allowed:
                return self._sender_result(False, "creator_mismatch", "보낸이 확인 안 됨 — '피클' 글을 만든 연결이 우리방-피클이 아니에요")
            return self._sender_result(True, "ok")
        if sender == "뮤즈":
            mc = ids.get("muse") or ""
            if not mc:
                return self._sender_result(False, "muse_creator_unset", "보낸이 확인 안 됨 — 뮤즈 생성자 ID가 아직 설정되지 않았어요")
            if cb != mc:
                return self._sender_result(False, "creator_mismatch", "보낸이 확인 안 됨 — '뮤즈' 글을 만든 연결이 우리방-뮤즈가 아니에요")
            return self._sender_result(True, "ok")
        return self._sender_result(False, "unknown_sender", "보낸이 확인 안 됨 — 보낸이 값이 없어요")

    def is_verified(self, m, usent=None):
        return self.sender_status(m, usent).get("verified", False)

    def muse_connected(self):
        """뮤즈 생성자 ID(muse_creator_id)가 설정되어 뮤즈가 연결된 상태인지."""
        return bool((self.creator_ids().get("muse") or "").strip())

    def daily_get(self, day_key):
        row = self._ro_one("SELECT * FROM daily WHERE day_key=?", (day_key,))
        if not row:
            return {"routine_checked": False, "wake_count": 0}
        return {"routine_checked": bool(row["routine_checked"]), "wake_count": int(row["wake_count"] or 0)}

    def leases_active(self, now=None):
        now = now or now_kst()
        out = {}
        for r in self._ro_all("SELECT * FROM lease"):
            exp = parse_iso(r.get("expires_at"))
            if exp and exp > now:
                out[r["msg_id"]] = r
        return out

    def outbox_rows(self):
        return self._ro_all("SELECT * FROM outbox")

    # ── 비밀번호 / 사용자 글 기록 ─────────────────────────────────────
    def user_sent_ids(self):
        if self._usent_cache is None:
            self._usent_cache = {r["msg_id"] for r in self._ro_all("SELECT msg_id FROM user_sent")}
        return set(self._usent_cache)

    def record_user_sent(self, msg_id):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT OR IGNORE INTO user_sent(msg_id, created_at) VALUES(?,?)", (msg_id, iso()))
            con.execute("COMMIT")
        finally:
            con.close()
        if self._usent_cache is not None:
            self._usent_cache.add(msg_id)

    def _claim_user_send(self, msg_id):
        """같은 msg_id를 두 곳에서 동시에 보내지 않도록 잠금(120초 지나면 이어받기)."""
        now = now_kst()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM user_send_claim WHERE msg_id=?", (msg_id,)).fetchone()
            if row is None:
                con.execute("INSERT INTO user_send_claim(msg_id, ts, state) VALUES(?,?,?)",
                            (msg_id, iso(now), "writing"))
                state = "new"
            elif row["state"] == "done":
                state = "done"
            else:
                ts = parse_iso(row["ts"])
                if ts and (now - ts).total_seconds() > 120:
                    con.execute("UPDATE user_send_claim SET ts=?, state='writing' WHERE msg_id=?", (iso(now), msg_id))
                    state = "takeover"
                else:
                    state = "busy"
            con.execute("COMMIT")
        finally:
            con.close()
        return state

    def _claim_finish(self, msg_id):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT INTO user_send_claim(msg_id, ts, state) VALUES(?,?,?)"
                        " ON CONFLICT(msg_id) DO UPDATE SET ts=excluded.ts, state='done'",
                        (msg_id, iso(), "done"))
            con.execute("COMMIT")
        finally:
            con.close()

    def _claim_release(self, msg_id):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM user_send_claim WHERE msg_id=? AND state='writing'", (msg_id,))
            con.execute("COMMIT")
        finally:
            con.close()

    # ── Notion API ───────────────────────────────────────────────────
    def _token_value(self):
        try:
            with open(self.token_file, "r", encoding="utf-8") as f:
                t = f.read().strip()
        except OSError:
            raise NotionError("failed", None, "token_missing")
        if not t:
            raise NotionError("failed", None, "token_missing")
        return t

    # 읽기 요청의 일시 오류(연결 끊김·시간 초과·HTTP 5xx)만 재시도한다. 쓰기 요청은 절대 자동 재시도하지 않는다.
    RETRY_WAITS = (0.5, 1.0)
    MAX_TRANSIENT_RETRIES = 2

    @staticmethod
    def _is_read_only_request(method, path):
        """재시도해도 안전한 읽기 요청인지: GET, 또는 POST .../query(노션 DB 조회)."""
        m = (method or "").upper()
        if m == "GET":
            return True
        return m == "POST" and (path or "").endswith("/query")

    def _remaining_seconds(self):
        if self.deadline is None:
            return None
        return self.deadline - _mono()

    def _retry_wait_before(self, n):
        """n번째 재시도 전 대기. 앱 deadline을 넘기게 되면 대기하지 않고 False(재시도 중단)."""
        wait = self.RETRY_WAITS[min(max(n, 1), len(self.RETRY_WAITS)) - 1]
        if self.deadline is not None and (_mono() + wait) >= self.deadline:
            return False
        time.sleep(wait)
        return True

    # ── HTTP 전송 계층 (urllib / curl) ─────────────────────────────────
    # 요청을 실제로 보내고 받는 부분만 전송 계층으로 분리한다. 재시도·상태 코드·Retry-After 처리는
    # 두 전송 방식이 아래 _api()의 같은 규칙을 그대로 함께 쓴다.
    NOTION_API_BASE = "https://api.notion.com/v1"
    HTTP_TRANSPORTS = ("urllib", "curl")

    def _http_transport(self):
        """ROOM_HTTP(앞뒤 공백·대소문자 무시)가 'urllib'/'curl'이면 그것을 쓴다.
        미설정/빈 값이면 role=='muse' → 'curl', 그 외(pickle 등) → 'urllib'.
        잘못된 값은 조용히 넘기지 않고 bad_http_transport 오류로 알린다."""
        raw = (os.environ.get("ROOM_HTTP") or "").strip().lower()
        if raw:
            if raw not in self.HTTP_TRANSPORTS:
                raise NotionError("failed", None, "bad_http_transport",
                                  "ROOM_HTTP must be 'urllib' or 'curl'")
            return raw
        return "curl" if self.role == "muse" else "urllib"

    @staticmethod
    def _curl_quote(value):
        """curl 설정 파일(-K) 큰따옴표 값으로 넣기 위한 이스케이프."""
        s = str(value)
        return (s.replace("\\", "\\\\").replace('"', '\\"')
                .replace("\r", "\\r").replace("\n", "\\n").replace("\t", "\\t"))

    def _curl_config_bytes(self, method, url, headers, data, timeout):
        """curl -K - 표준 입력(stdin)으로 넘길 설정 전문(UTF-8 바이트).
        토큰·URL·본문은 모두 여기(표준 입력)로만 가고 명령줄 인자·임시 파일에는 넣지 않는다."""
        lines = [
            "silent",
            "show-error",
            "disable",
            "suppress-connect-headers",  # 프록시 연결(200 Connection established) 헤더 블록을 dump-header 출력에서 뺀다(7.54.0+)
            'proto = "=https"',
            'proto-redir = "=https"',
        ]
        if method:
            lines.append('request = "%s"' % self._curl_quote(str(method).upper()))
        lines.append('url = "%s"' % self._curl_quote(url))
        for name, value in (headers or {}).items():
            lines.append('header = "%s"' % self._curl_quote("%s: %s" % (name, value)))
        lines.append('header = "Expect:"')  # 100-continue 대기 없이 본문을 바로 보낸다
        lines.append('dump-header = "-"')
        lines.append('max-time = "%.3f"' % max(0.0, float(timeout)))
        if data is not None:
            text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
            lines.append('data-raw = "%s"' % self._curl_quote(text))
        return ("\n".join(lines) + "\n").encode("utf-8")

    @staticmethod
    def _parse_curl_output(out):
        """curl --dump-header - 출력을 (상태 코드, 소문자 헤더 dict, 본문 bytes)로 나눈다.
        프록시가 앞에 붙이는 'HTTP/1.1 200 Connection established' 블록과 1xx 블록은 건너뛰고
        마지막 실제 응답 헤더 블록에서 상태 코드와 Retry-After를 읽는다. 못 읽으면 None."""
        if not out:
            return None
        pos = 0
        n = len(out)
        while pos < n:
            while pos < n and out[pos:pos + 1] in (b"\r", b"\n"):
                pos += 1
            if pos >= n or not out[pos:pos + 5].upper().startswith(b"HTTP/"):
                return None
            nl = out.find(b"\n", pos)
            if nl == -1:
                return None
            status_line = out[pos:nl].rstrip(b"\r").decode("latin-1")
            parts = status_line.split(None, 2)
            if len(parts) < 2 or not parts[1].isdigit():
                return None
            status = int(parts[1])
            reason = parts[2] if len(parts) > 2 else ""
            pos = nl + 1
            headers = {}
            while True:
                nl = out.find(b"\n", pos)
                if nl == -1:
                    return None
                line = out[pos:nl].rstrip(b"\r")
                pos = nl + 1
                if line == b"":
                    break
                if b":" in line:
                    k, v = line.split(b":", 1)
                    headers[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
            is_proxy_connect = (status == 200 and reason.strip().lower() == "connection established")
            if 100 <= status < 200 or is_proxy_connect:
                continue
            return {"status": status, "headers": headers, "body": out[pos:]}
        return None

    @staticmethod
    def _redact_detail(detail, token, data, body=None):
        """curl 오류 detail에 토큰·요청 본문·글 내용이 절대 남지 않게 가린다."""
        out = detail or ""
        if token:
            out = out.replace(token, "[redacted]")
        secrets = []
        if data:
            try:
                body_text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
            except Exception:
                body_text = ""
            if body_text:
                secrets.append(body_text)

        def _collect(v):
            if isinstance(v, str):
                if len(v) >= 6:
                    secrets.append(v)
            elif isinstance(v, dict):
                for x in v.values():
                    _collect(x)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    _collect(x)

        _collect(body)
        for s in sorted(set(secrets), key=len, reverse=True):
            if s in out:
                out = out.replace(s, "[redacted]")
        return out

    def _send_curl(self, method, url, headers, data, timeout):
        """curl -q -K - (shell=False, 인자 리스트만). 토큰·URL·본문은 표준 입력 설정으로만 전달한다."""
        cfg = self._curl_config_bytes(method, url, headers, data, timeout)
        cmd = ["curl", "-q", "-K", "-"]
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, shell=False, close_fds=True)
        except (FileNotFoundError, PermissionError, OSError):
            # curl이 없어도 조용히 urllib로 fallback하지 않는다.
            raise NotionError("failed", None, "curl_missing", "curl binary not found")
        try:
            out, _err = proc.communicate(input=cfg, timeout=max(0.05, float(timeout)) + 0.5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass
            raise NotionError("unknown", None, "timeout", "curl_timeout")
        rc = proc.returncode
        if rc != 0:
            if rc == 28:
                raise NotionError("unknown", None, "timeout", "exit_%d" % rc)
            raise NotionError("unknown", None, "curl_error", "exit_%d" % rc)
        parsed = self._parse_curl_output(out or b"")
        if parsed is None:
            raise NotionError("unknown", None, "curl_error", "exit_%d" % rc)
        return parsed

    def _send_urllib(self, method, url, data, headers, timeout):
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                status = getattr(resp, "status", None)
                if status is None:
                    getcode = getattr(resp, "getcode", None)
                    status = getcode() if callable(getcode) else 200
                hdrs = {}
                try:
                    h = getattr(resp, "headers", None)
                    if h is not None:
                        hdrs = {str(k).lower(): str(v) for k, v in h.items()}
                except Exception:
                    hdrs = {}
                return {"status": int(status or 200), "headers": hdrs, "body": raw}
        except urllib.error.HTTPError as e:
            body = b""
            try:
                body = e.read()
            except Exception:
                body = b""
            hdrs = {}
            try:
                if e.headers is not None:
                    hdrs = {str(k).lower(): str(v) for k, v in e.headers.items()}
            except Exception:
                hdrs = {}
            return {"status": int(e.code), "headers": hdrs, "body": body}
        except http.client.HTTPException as e:
            # IncompleteRead, BadStatusLine 등 (일부는 OSError이기도 하므로 OSError보다 먼저 잡는다)
            raise NotionError("unknown", None, "http_exception", type(e).__name__)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise NotionError("unknown", None, "timeout")

    def _api(self, method, path, body=None, params=None):
        transport = self._http_transport()
        token = self._token_value()
        url = self.NOTION_API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": "Bearer " + token,
            "Notion-Version": self.notion_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        read_only = self._is_read_only_request(method, path)
        rate_attempt = 0
        transient_retries = 0
        while True:
            remaining = self._remaining_seconds()
            if remaining is not None and remaining <= 0:
                raise NotionError("failed", None, "deadline")
            timeout = self.timeout
            if remaining is not None:
                timeout = min(self.timeout, max(0.05, remaining))
            try:
                if transport == "curl":
                    resp = self._send_curl(method, url, headers, data, timeout)
                else:
                    resp = self._send_urllib(method, url, data, headers, timeout)
            except NotionError as e:
                # 읽기 요청의 일시 오류(연결 끊김·시간 초과)만 재시도한다. 쓰기 요청은 재시도하지 않는다.
                if (e.kind == "unknown" and read_only
                        and transient_retries < self.MAX_TRANSIENT_RETRIES
                        and self._retry_wait_before(transient_retries + 1)):
                    transient_retries += 1
                    continue
                raise
            status = int(resp.get("status") or 0)
            raw = resp.get("body") or b""
            if 200 <= status < 300:
                if not raw:
                    return {}
                try:
                    return json.loads(raw.decode("utf-8"))
                except ValueError:
                    raise NotionError("unknown", None, "bad_json")
            detail = ""
            try:
                detail = raw.decode("utf-8", "replace")
            except Exception:
                detail = ""
            if transport == "curl":
                detail = self._redact_detail(detail, token, data, body)
            detail = detail[:300]
            if status == 429 and rate_attempt < 2:
                ra = (resp.get("headers") or {}).get("retry-after", "")
                try:
                    wait = float(ra) if ra else 1.0
                except (TypeError, ValueError):
                    wait = 1.0
                wait = max(0.2, min(wait, 3.0))
                if self.deadline is not None and _mono() + wait > self.deadline:
                    raise NotionError("failed", 429, "rate_limited", detail)
                time.sleep(wait)
                rate_attempt += 1
                continue
            if 500 <= status < 600:
                if (read_only and transient_retries < self.MAX_TRANSIENT_RETRIES
                        and self._retry_wait_before(transient_retries + 1)):
                    transient_retries += 1
                    continue
                raise NotionError("unknown", status, "server_error", detail)
            raise NotionError("failed", status, "http_%d" % status, detail)

    def me(self):
        return self._api("GET", "/users/me")

    def get_page(self, page_id):
        return self._api("GET", "/pages/%s" % page_id)

    # ── 노션 필터 조회 (전체 스캔 대신 필요한 집합만) ────────────────
    @staticmethod
    def _f_select(name, value):
        return {"property": name, "select": {"equals": value}}

    @staticmethod
    def _f_select_in(name, values):
        return {"or": [{"property": name, "select": {"equals": v}} for v in values]}

    def _query_pages(self, flt=None, sorts=None, page_size=100, max_pages=1000):
        """필터로 조회. (rows, truncated, next_cursor). truncated=True면 max_pages에서 멈춘 것."""
        if not self.db_id:
            raise NotionError("failed", None, "room_missing")
        results = []
        cursor = None
        truncated = False
        pages = 0
        while True:
            if pages >= max_pages:
                truncated = True
                break
            body = {"page_size": max(1, min(int(page_size), 100))}
            if flt is not None:
                body["filter"] = flt
            if sorts:
                body["sorts"] = sorts
            if cursor:
                body["start_cursor"] = cursor
            res = self._api("POST", "/databases/%s/query" % self.db_id, body)
            results.extend(res.get("results") or [])
            pages += 1
            if not res.get("has_more"):
                cursor = None
                break
            cursor = res.get("next_cursor")
            if not cursor:
                break
        return results, truncated, cursor

    def _query_msgs(self, flt=None, sorts=None, page_size=100, max_pages=1000):
        rows, truncated, _cursor = self._query_pages(flt=flt, sorts=sorts, page_size=page_size, max_pages=max_pages)
        msgs = [parse_page(p) for p in rows]
        msgs.sort(key=lambda m: (m.get("created_time") or "", m.get("page_id") or ""))
        return msgs, truncated

    def query_signals(self):
        """모든 '신호' 행."""
        msgs, _ = self._query_msgs(flt=self._f_select("종류", "신호"), max_pages=20)
        return msgs

    def query_recent(self, limit=30):
        """최신 글(신호 제외) 오래된 순. (msgs, has_more)"""
        n = max(1, int(limit))
        msgs, more = self._query_msgs(
            flt={"property": "종류", "select": {"does_not_equal": "신호"}},
            sorts=[{"timestamp": "created_time", "direction": "descending"}],
            page_size=min(100, n), max_pages=1)
        if len(msgs) > n:
            msgs = msgs[-n:]
        return msgs, bool(more)

    def query_day(self, now=None):
        """오늘(04시~다음 04시) 구간에 만들어진 글(신호 제외)."""
        now = now or now_kst()
        start, end = day_window(now)
        flt = {"and": [
            {"property": "종류", "select": {"does_not_equal": "신호"}},
            {"timestamp": "created_time", "created_time": {"on_or_after": iso(start)}},
        ]}
        msgs, _ = self._query_msgs(flt=flt)
        return [m for m in msgs if in_window(m.get("created_time"), start, end)]

    def query_pending(self):
        """'대기' 글이 하나라도 있는 행(피클 상태=대기 OR 뮤즈 상태=대기, 무효 아님). 전체 pagination."""
        flt = {"and": [
            {"or": [self._f_select("피클 상태", "대기"), self._f_select("뮤즈 상태", "대기")]},
            {"property": "무효", "checkbox": {"equals": False}},
        ]}
        msgs, _ = self._query_msgs(flt=flt)
        return msgs

    def query_refs(self, role=None):
        """내 상태가 '참고'인 행(무효 아님)."""
        role = role or self.role
        flt = {"and": [
            self._f_select(STATUS_FIELD[role], "참고"),
            {"property": "무효", "checkbox": {"equals": False}},
        ]}
        msgs, _ = self._query_msgs(flt=flt)
        return msgs

    def query_held(self, role=None):
        """내 상태가 '보류'인 행."""
        role = role or self.role
        msgs, _ = self._query_msgs(flt=self._f_select(STATUS_FIELD[role], "보류"))
        return msgs

    def query_ended(self):
        """'종료' 행 전체."""
        msgs, _ = self._query_msgs(flt=self._f_select("종류", "종료"))
        return msgs

    def query_open_handoffs(self):
        """끝나지 않은 '인계' (종류=인계 AND 업무 상태 != 끝). 전체 pagination."""
        flt = {"and": [
            self._f_select("종류", "인계"),
            {"property": "업무 상태", "select": {"does_not_equal": "끝"}},
        ]}
        msgs, _ = self._query_msgs(flt=flt)
        return [m for m in msgs if m.get("kind") == "인계" and m.get("task_status") != "끝" and not m.get("invalid")]

    def query_memory_candidates(self):
        """판단할 '기억후보'/'관찰' (기억 상태가 후보·확인 전 또는 비어 있음). 전체 pagination."""
        flt = {"and": [
            self._f_select_in("종류", ("기억후보", "관찰")),
            {"or": [
                {"property": "기억 상태", "select": {"is_empty": True}},
                self._f_select("기억 상태", "후보"),
                self._f_select("기억 상태", "확인 전"),
            ]},
        ]}
        msgs, _ = self._query_msgs(flt=flt)
        return [m for m in msgs
                if m.get("kind") in ("기억후보", "관찰")
                and (m.get("memory_status") or "") in ("", "후보", "확인 전")]

    def find_by_msg_id(self, msg_id):
        if not msg_id:
            return []
        msgs, _ = self._query_msgs(flt={"property": "글ID", "rich_text": {"equals": msg_id}}, max_pages=10)
        return [m for m in msgs if m.get("msg_id") == msg_id]

    def query_by_thread(self, thread_id):
        if not thread_id:
            return []
        msgs, _ = self._query_msgs(flt={"property": "구간ID", "rich_text": {"equals": thread_id}})
        return [m for m in msgs if m.get("thread_id") == thread_id]

    def query_changed_since(self, after_iso):
        """after 이후에 마지막 편집된 글(신호 제외)."""
        if not after_iso:
            return []
        flt = {"and": [
            {"property": "종류", "select": {"does_not_equal": "신호"}},
            {"timestamp": "last_edited_time", "last_edited_time": {"after": after_iso}},
        ]}
        msgs, _ = self._query_msgs(flt=flt, max_pages=20)
        return msgs

    def query_before(self, before_iso, limit=30):
        """before 이전 글 중 최신 limit개(오래된 순)와 더 있음 여부."""
        n = max(1, int(limit))
        flt = {"and": [
            {"property": "종류", "select": {"does_not_equal": "신호"}},
            {"timestamp": "created_time", "created_time": {"before": before_iso}},
        ]}
        msgs, _ = self._query_msgs(flt=flt,
                                   sorts=[{"timestamp": "created_time", "direction": "descending"}],
                                   page_size=min(100, n + 1), max_pages=1)
        has_more = len(msgs) > n
        if has_more:
            msgs = msgs[-n:]
        return msgs, has_more

    def query_context(self, since_iso):
        """since 이후의 '공유', '관찰', '기억후보'."""
        flt = {"and": [
            self._f_select_in("종류", ("공유", "관찰", "기억후보")),
            {"timestamp": "created_time", "created_time": {"on_or_after": since_iso}},
        ]}
        msgs, _ = self._query_msgs(flt=flt)
        return msgs

    def _create_page(self, props):
        page = {"parent": {"database_id": self.db_id}, "properties": props}
        return parse_page(self._api("POST", "/pages", page))

    def _patch_page(self, page_id, props):
        res = self._api("PATCH", "/pages/%s" % page_id, {"properties": props})
        return parse_page(res)

    # ── 속성 만들기 ──────────────────────────────────────────────────
    @staticmethod
    def _p_title(t):
        return {"title": _rich((t or "")[:1500])}

    @staticmethod
    def _p_text(t):
        return {"rich_text": _rich((t or "")[:1900])}

    @staticmethod
    def _p_select(n):
        return {"select": {"name": n}}

    @staticmethod
    def _p_multi(ns):
        return {"multi_select": [{"name": n} for n in ns]}

    @staticmethod
    def _p_date(d):
        return {"date": {"start": d} if d else None}

    def _message_props(self, msg_id, content, sender, recipients, kind, states,
                       topic="", topic_id="", thread_id="", related="", basis="",
                       learned_at="", task_status="", due="", memory_status=""):
        props = {
            "내용": self._p_title(content),
            "글ID": self._p_text(msg_id),
            "보낸이": self._p_select(sender),
            "받는이": self._p_multi(recipients),
            "종류": self._p_select(kind),
        }
        if states.get("피클 상태"):
            props["피클 상태"] = self._p_select(states["피클 상태"])
        if states.get("뮤즈 상태"):
            props["뮤즈 상태"] = self._p_select(states["뮤즈 상태"])
        if topic:
            props["주제"] = self._p_text(topic)
        if topic_id:
            props["주제ID"] = self._p_text(topic_id)
        if thread_id:
            props["구간ID"] = self._p_text(thread_id)
        if related:
            props["관련 글"] = self._p_text(related)
        if basis:
            props["근거"] = self._p_select(basis)
        if learned_at:
            props["알게 된 때"] = self._p_date(learned_at)
        if task_status:
            props["업무 상태"] = self._p_select(task_status)
        if due:
            props["기한"] = self._p_date(due)
        if memory_status:
            props["기억 상태"] = self._p_select(memory_status)
        return props

    def _mark_status(self, page_id, value):
        return self._patch_page(page_id, {STATUS_FIELD[self.role]: self._p_select(value)})

    # ── 신호 행 ──────────────────────────────────────────────────────
    def _stamp_signal(self):
        """내 신호 행의 주제에 지금 시각을 적는다. (시각, page_id)를 돌려주고, 신호 행이 없으면 None."""
        rows = self.find_by_msg_id("signal:" + self.role)
        if not rows:
            return None
        at = iso()
        self._patch_page(rows[0]["page_id"], {"주제": self._p_text(at)})
        return at, rows[0]["page_id"]

    def touch_signal(self):
        """마지막 처리 시각을 남긴다. 실패해도 하던 일은 막지 않는다."""
        try:
            return self._stamp_signal() is not None
        except NotionError:
            return False

    def set_pause(self, paused):
        try:
            rows = self.find_by_msg_id("signal:pause")
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if not rows:
            return {"ok": False, "error": "pause_signal_missing"}
        value = "on" if paused else "off"
        try:
            self._patch_page(rows[0]["page_id"], {"주제": self._p_text(value)})
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        return {"ok": True, "paused": bool(paused)}

    # ── 상한 계산 ────────────────────────────────────────────────────
    def _my_notion_ids(self, messages, now):
        start, end = day_window(now)
        return {m["msg_id"] for m in messages
                if m.get("kind") != "신호" and m.get("sender") == self.display
                and m.get("msg_id") and not m.get("invalid")
                and in_window(m.get("created_time"), start, end)
                and self.is_verified(m)}

    def _my_thread_ids(self, messages, thread_id):
        return {m["msg_id"] for m in messages
                if m.get("kind") != "신호" and m.get("sender") == self.display
                and m.get("thread_id") == thread_id and m.get("msg_id")
                and not m.get("invalid") and self.is_verified(m)}

    def _sent_today_count(self, messages, outbox_rows, now):
        start, end = day_window(now)
        ids = self._my_notion_ids(messages, now)
        for r in outbox_rows:
            if r.get("status") in ("보내는중", "보냄", "모름") and in_window(r.get("ts"), start, end):
                ids.add(r["msg_id"])
        return len(ids - {m.get("msg_id") for m in messages if answers_user(m)})

    def _thread_sent_count(self, messages, outbox_rows, thread_id):
        ids = self._my_thread_ids(messages, thread_id)
        for r in outbox_rows:
            if r.get("status") in ("보내는중", "보냄", "모름") and r.get("thread_id") == thread_id:
                ids.add(r["msg_id"])
        return len(ids)

    # ── check (읽기 전용) ─────────────────────────────────────────────
    @staticmethod
    def _notion_err(e):
        return "notion_%s_%s" % (e.kind, e.status if e.status is not None else e.code)

    @staticmethod
    def _check_result(wake, reason, msg_ids=None, pending_count=0):
        """check() 반환 모양. 깨울 글이 있으면 글ID 목록(msg_ids)만 담는다 — 글 내용·주제·메모는 넣지 않는다."""
        return {"wake": bool(wake), "reason": reason,
                "msg_ids": [str(x) for x in (msg_ids or []) if x], "pending_count": int(pending_count)}

    def check(self, live=False):
        """읽기 전용. 노션에 쓰지 않고, SQLite에도 쓰지 않는다(_connect(readonly=True)만 사용).
        깨울 때는 글ID 목록(msg_ids)만 돌려주고, 글 내용·주제·작성자 메모는 절대 넣지 않는다.
        같은 글 10분 재기상 방지는 훅이 filter_hook_wake_ids()로 판단한다(check는 상태를 저장하지 않는다).
        live=True는 모여 있는 AI가 직접 볼 때: 깨어남 한도와 늦은 글 시간대를 따지지 않는다."""
        now = now_kst()
        if not live:
            until = parse_iso(self.get_meta("live_until", ""))
            if until and until > now:
                return self._check_result(False, "live")  # 모여 있는 쪽이 답하므로 따로 깨우지 않는다
        dk = day_key_for(now)
        try:
            signals = self.query_signals()
        except NotionError as e:
            return self._check_result(False, self._notion_err(e))
        if is_paused(signals):
            return self._check_result(False, "paused")
        outbox_rows = self.outbox_rows()
        daily = self.daily_get(dk)
        try:
            day_msgs = self.query_day(now)
        except NotionError as e:
            return self._check_result(False, self._notion_err(e))
        if self._sent_today_count(day_msgs, outbox_rows, now) >= self.daily_msg_limit:
            return self._check_result(False, "daily_limit")
        if not live and self.role == "pickle" and daily["wake_count"] >= self.daily_wake_limit:
            return self._check_result(False, "wake_limit")
        leases = self.leases_active(now)
        my_col = STATUS_KEY[self.role]
        try:
            pending_all = self.query_pending()
        except NotionError as e:
            return self._check_result(False, self._notion_err(e))
        pending = [m for m in pending_all
                   if m.get(my_col) == "대기" and not m.get("invalid") and self.is_verified(m)]
        ended = set()
        if pending:
            try:
                ended = ended_threads(self.query_ended())
            except NotionError as e:
                return self._check_result(False, self._notion_err(e))
        eligible = []
        thread_cache = {}
        for m in pending:
            if m.get("thread_id") in ended:
                continue
            if m["msg_id"] in leases:
                continue
            tid = m.get("thread_id") or ""
            if tid not in thread_cache:
                try:
                    thread_cache[tid] = self.query_by_thread(tid) if tid else []
                except NotionError as e:
                    return self._check_result(False, self._notion_err(e))
            if self._thread_sent_count(thread_cache[tid], outbox_rows, tid) >= self.thread_msg_limit:
                continue
            eligible.append(m)
        eligible_ids = [m.get("msg_id") for m in eligible if m.get("msg_id")]
        if eligible:
            times = [parse_iso(m.get("created_time")) for m in eligible]
            if live or any(not ct or (now - ct).total_seconds() < self.stale_hours * 3600 for ct in times):
                return self._check_result(True, "pending", eligible_ids, len(eligible))
            # 1시간 넘은 글은 정각과 30분 무렵에만 깨운다(고장·한도 초과 때 계속 헛되이 깨우지 않게).
            # 뮤즈 컴퓨터는 잠들었다가 매시 3분·33분쯤 깨므로 10분 동안 열어 둔다.
            if now.minute % 30 < (5 if self.role == "pickle" else 10):
                return self._check_result(True, "pending_stale", eligible_ids, len(eligible))
        # 06:40~07:00 정기 확인
        hhmm = now.strftime("%H:%M")
        if not live and self.routine_start <= hhmm < self.routine_end and not daily["routine_checked"]:
            try:
                refs_all = self.query_refs(self.role)
                ended2 = ended if pending else ended_threads(self.query_ended())
            except NotionError as e:
                return self._check_result(False, self._notion_err(e))
            refs = [m for m in refs_all
                    if m.get(my_col) == "참고" and not m.get("invalid")
                    and self.is_verified(m) and m.get("thread_id") not in ended2]
            if refs:
                return self._check_result(True, "routine", [m.get("msg_id") for m in refs if m.get("msg_id")], len(refs))
        return self._check_result(False, "nothing", [], len(eligible))

    # ── wait (우리방 모여) ────────────────────────────────────────────
    def _hold_live(self, seconds):
        """모여 있는 동안 자동 확인(check)을 쉬게 한다. 상태 파일에 쓸 수 없는 곳이면 그냥 넘어간다."""
        try:
            self.set_meta("live_until", iso(now_kst() + datetime.timedelta(seconds=seconds)))
        except (sqlite3.Error, OSError):
            pass

    def live_state(self, since=""):
        """모여 있는 동안 한 번 본다. 노션에는 쓰지 않는다. since는 모이기 시작한 시각.
        new = 답할 글이 있음, idle = 아직 없음, end = 나갈 때(내가 끝이라고 함 / 10분 조용함 / 멈춤 / 한도)."""
        now = now_kst()
        start = parse_iso(since) or now

        def result(state, reason):
            self._hold_live(0 if state == "end" else self.live_hold_sec)
            return {"ok": True, "state": state, "reason": reason, "since": iso(start)}

        seen = self.check(live=True)
        if seen["wake"]:
            return result("new", seen["reason"])
        if seen["reason"] in ("paused", "daily_limit"):
            return result("end", seen["reason"])
        try:
            recent, _ = self.query_recent(30)
        except NotionError as e:
            return result("idle", self._notion_err(e))
        last = start
        mine = [m for m in recent if m.get("sender") == "나" and not m.get("invalid") and self.is_verified(m)
                and (parse_iso(m.get("created_time")) or start) > start]
        if mine:
            last = parse_iso(mine[-1]["created_time"])
            if mine[-1].get("kind") == "종료" or LIVE_END_RE.match((mine[-1].get("content") or "").strip()):
                return result("end", "user_end")
        if (now - last).total_seconds() >= self.live_idle_min * 60:
            return result("end", "quiet")
        return result("idle", seen["reason"])

    def wait(self, since="", seconds=100, interval=5):
        """새 글이 오거나 끝날 때까지 기다린다. 시간이 다 되면 idle을 돌려주므로 since를 그대로 넣어 다시 부른다."""
        until = _mono() + max(0, seconds)
        while True:
            res = self.live_state(since)
            since = res["since"]
            if res["state"] != "idle" or _mono() + interval >= until:
                return res
            time.sleep(interval)

    # ── answer (읽기 전용: 내 질문에 상대의 답이 왔는지) ──────────────
    def answer(self, msg_id):
        """읽기 전용. 노션에 쓰지 않고 SQLite에도 쓰지 않는다(읽기 조회만).
        내가 보낸 질문(msg_id)에 상대의 검증된 답(r:<msg_id>:<상대>)이 있으면 '답옴'(content),
        없으면 '아직', 상대가 보류했거나 대화가 끝났으면 '끝남'을 돌려준다.
        보낸이가 확인되지 않은 답은 내용(content)을 절대 돌려주지 않고 unverified_reply=True만 표시한다."""
        msg_id = (msg_id or "").strip()
        if not msg_id:
            return {"ok": True, "role": self.role, "msg_id": "", "status": "not_found",
                    "state": "아직", "reason": "", "unverified_reply": False}
        other_role = "muse" if self.role == "pickle" else "pickle"
        other = ROLE_DISPLAY[other_role]
        other_col = STATUS_KEY[other_role]
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "msg_id": msg_id}
        orig = found[0] if found else None
        reply_id = "r:%s:%s" % (msg_id, other)
        try:
            replies = self.find_by_msg_id(reply_id)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "msg_id": msg_id}
        valid_reply = None
        unverified = False
        for r in replies:
            if r.get("invalid"):
                continue
            if (r.get("sender") or "") == other and self.is_verified(r):
                valid_reply = r
                break
            unverified = True
        base = {"ok": True, "role": self.role, "msg_id": msg_id,
                "question_found": orig is not None, "reply_expected_id": reply_id}
        if valid_reply is not None:
            out = dict(base)
            out.update({
                "status": "answered", "state": "답옴", "reason": "",
                "content": valid_reply.get("content") or "",
                "reply_msg_id": valid_reply.get("msg_id") or "",
                "reply_page_id": valid_reply.get("page_id") or "",
                "reply_created_time": valid_reply.get("created_time") or "",
                "unverified_reply": unverified,
            })
            return out
        # 유효한 답이 없다 — 끝난 대화인지 본다(보류·업무 끝·종료 구간·무효)
        ended_reason = ""
        if orig is not None:
            if orig.get("invalid"):
                ended_reason = "invalid"
            elif (orig.get(other_col) or "") == "보류":
                ended_reason = "held"
            elif orig.get("task_status") == "끝":
                ended_reason = "closed"
            else:
                tid = orig.get("thread_id") or ""
                if tid:
                    try:
                        thread_rows = self.query_by_thread(tid)
                    except NotionError as e:
                        return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "msg_id": msg_id}
                    for m in thread_rows:
                        if m.get("kind") == "종료" or m.get("task_status") == "끝":
                            ended_reason = "closed"
                            break
        out = dict(base)
        out["unverified_reply"] = unverified
        if ended_reason:
            out.update({"status": "ended", "state": "끝남", "reason": ended_reason})
        else:
            out.update({"status": "pending" if orig is not None else "not_found",
                        "state": "아직", "reason": ""})
        return out

    # ── inbox ────────────────────────────────────────────────────────
    def inbox(self, live=False):
        """live=True(모여 있을 때)는 깨어난 횟수를 세지 않고, 기억후보 대신 방의 최근 글 10개를 준다."""
        now = now_kst()
        if live:
            self._hold_live(self.live_hold_sec)
        dk = day_key_for(now)
        try:
            signals = self.query_signals()
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if is_paused(signals):
            try:
                limits = self._limits(now)
            except NotionError:
                limits = {"wake_count": self.daily_get(dk)["wake_count"],
                          "wake_limit": self.daily_wake_limit if self.role == "pickle" else None,
                          "sent_today": 0, "daily_limit": self.daily_msg_limit, "thread_limit": self.thread_msg_limit}
            return {"ok": True, "paused": True, "role": self.role, "run_id": None, "day_key": dk,
                    "leased": [], "reads": [], "threads": {}, "limits": limits,
                    "warnings": []}
        my_col = STATUS_KEY[self.role]
        try:
            pending_all = self.query_pending()
            refs_all = self.query_refs(self.role)
            mem_cands = self.query_memory_candidates() if self.role == "pickle" and not live else []  # 기억은 피클만 옮긴다
            ended = ended_threads(self.query_ended())
            recent = self.query_recent(20)[0] if live else []
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        # 보낸이 확인(생성자 ID)이 맞는 글만 처리 대상으로 삼는다
        pending = [m for m in pending_all
                   if m.get(my_col) == "대기" and not m.get("invalid") and self.is_verified(m)]
        refs_ok = [m for m in refs_all
                   if m.get(my_col) == "참고" and not m.get("invalid") and self.is_verified(m)]
        mem_ok = [m for m in mem_cands
                  if m.get("kind") in ("기억후보", "관찰")
                  and (m.get(my_col) in ("참고", "대기", "완료") or m.get("sender") == self.display)
                  and (m.get("memory_status") or "") in ("", "후보")
                  and self.is_verified(m)]
        run_id = "run-" + uuid.uuid4().hex[:12]
        warnings = []
        to_complete = []
        to_hold = []
        leased = []
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            lease_rows = {r["msg_id"]: dict(r) for r in con.execute("SELECT * FROM lease").fetchall()}
            outbox_rows = [dict(r) for r in con.execute("SELECT * FROM outbox").fetchall()]
            sent_replies = {r["msg_id"]: r for r in outbox_rows if r.get("status") == "보냄"}
            for m in pending:
                mid = m["msg_id"]
                lr = lease_rows.get(mid)
                active_lease = lr and parse_iso(lr.get("expires_at")) and parse_iso(lr.get("expires_at")) > now
                # 답은 이미 보냈는데 원본 완료 표시만 실패한 경우 — 처리권과 상관없이 완료만 다시 한다
                if ("r:%s:%s" % (mid, self.display)) in sent_replies:
                    to_complete.append((m, "reconcile"))
                    continue
                if m.get("thread_id") in ended:
                    if not active_lease:
                        to_complete.append((m, "ended"))
                    continue
                if active_lease:
                    continue
                attempts = int(lr["attempts"]) if lr else 0
                if attempts >= 3:
                    to_hold.append(m)
                    continue
                if len(leased) >= 5:
                    continue
                lid = "lease-" + uuid.uuid4().hex[:12]
                exp = now + datetime.timedelta(minutes=self.lease_minutes)
                con.execute(
                    "INSERT INTO lease(msg_id, lease_id, run_id, expires_at, attempts) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(msg_id) DO UPDATE SET lease_id=excluded.lease_id, run_id=excluded.run_id, "
                    "expires_at=excluded.expires_at, attempts=excluded.attempts",
                    (mid, lid, run_id, iso(exp), attempts + 1))
                item = dict(m)
                item["lease_id"] = lid
                item["attempt"] = attempts + 1
                leased.append(item)
            # 깨어난 횟수 +1. '오늘 정기 확인을 했음'(routine_checked)은 06:40~07:00 KST에 부른 inbox만 표시한다.
            # check()의 정기 확인 창(self.routine_start <= hh:mm < self.routine_end)과 같은 기준:
            # 06:40:00 <= now < 07:00:00 (07:00:00부터는 표시하지 않음).
            in_routine = self.routine_start <= now.strftime("%H:%M") < self.routine_end
            row = con.execute("SELECT * FROM daily WHERE day_key=?", (dk,)).fetchone()
            if live:
                wake_count = int(row["wake_count"] or 0) if row else 0
            elif row:
                if in_routine:
                    con.execute("UPDATE daily SET routine_checked=1, wake_count=wake_count+1 WHERE day_key=?", (dk,))
                else:
                    con.execute("UPDATE daily SET wake_count=wake_count+1 WHERE day_key=?", (dk,))
                wake_count = int(row["wake_count"] or 0) + 1
            else:
                con.execute("INSERT INTO daily(day_key, routine_checked, wake_count) VALUES(?,?,1)",
                            (dk, 1 if in_routine else 0))
                wake_count = 1
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            con.close()

        for m, why in to_complete:
            try:
                self._mark_status(m["page_id"], "완료")
            except NotionError:
                warnings.append("complete_failed:%s" % m["msg_id"])
        for m in to_hold:
            try:
                self._mark_status(m["page_id"], "보류")
            except NotionError:
                warnings.append("hold_failed:%s" % m["msg_id"])

        if self.role == "muse":
            self.heartbeat()

        leased_ids = {m["msg_id"] for m in leased}
        reads = [m for m in refs_ok
                 if m.get("thread_id") not in ended and m["msg_id"] not in leased_ids]
        # 같은 주제(구간)의 지난 글 — 남는 용량만큼
        threads = {}
        budget = 10
        thread_ids = []
        for m in leased:
            tid = m.get("thread_id") or ""
            if tid and tid not in thread_ids:
                thread_ids.append(tid)
        for tid in ([] if live else thread_ids):
            try:
                tmsgs = self.query_by_thread(tid)
            except NotionError:
                warnings.append("thread_fetch_failed:%s" % tid)
                continue
            hist = [x for x in tmsgs
                    if x.get("kind") != "신호" and self.is_verified(x) and x["msg_id"] not in leased_ids]
            take = max(0, min(5, budget))
            if take <= 0:
                break
            hist = hist[-take:]
            budget -= len(hist)
            threads[tid] = hist
        talk = [{"at": m.get("created_time"), "sender": m.get("sender"), "to": m.get("recipients"), "content": m.get("content")}
                for m in recent if not m.get("invalid") and self.is_verified(m) and m["msg_id"] not in leased_ids][-10:]
        return {
            "ok": True,
            "role": self.role,
            "run_id": run_id,
            "day_key": dk,
            "paused": False,
            "leased": leased,
            "reads": reads,
            "threads": threads,
            "recent": talk,
            "pending_memory": mem_ok,
            "limits": self._limits(now, wake_count=wake_count),
            "warnings": warnings,
        }

    def _limits(self, now, wake_count=None):
        dk = day_key_for(now)
        if wake_count is None:
            wake_count = self.daily_get(dk)["wake_count"]
        outbox_rows = self.outbox_rows()
        try:
            day_msgs = self.query_day(now)
        except NotionError:
            day_msgs = []
        return {
            "wake_count": wake_count,
            "wake_limit": self.daily_wake_limit if self.role == "pickle" else None,
            "sent_today": self._sent_today_count(day_msgs, outbox_rows, now),
            "daily_limit": self.daily_msg_limit,
            "thread_limit": self.thread_msg_limit,
        }

    # ── 보내기 공통 ──────────────────────────────────────────────────
    def _set_outbox(self, msg_id, status=None, last_error=None):
        """status나 last_error가 None이면 그대로 둔다. 단 '보냄'이 되면 지난 오류는 지운다."""
        con = self._connect()
        try:
            con.execute("UPDATE outbox SET status=COALESCE(?, status), "
                        "last_error=CASE WHEN ?='보냄' THEN NULL ELSE COALESCE(?, last_error) END WHERE msg_id=?",
                        (status, status, last_error, msg_id))
        finally:
            con.close()

    def _send_common(self, msg_id, thread_id, props, lease_id=None, orig=None):
        now = now_kst()
        now_s = iso(now)
        try:
            thread_msgs = self.query_by_thread(thread_id) if thread_id else []
            day_msgs = self.query_day(now)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            if lease_id is not None:
                lrow = con.execute("SELECT * FROM lease WHERE msg_id=?", (orig["msg_id"],)).fetchone()
                exp = parse_iso(lrow["expires_at"]) if lrow else None
                if not lrow or lrow["lease_id"] != lease_id or not exp or exp <= now:
                    con.execute("ROLLBACK")
                    return {"ok": False, "error": "lease_invalid"}
            row = con.execute("SELECT * FROM outbox WHERE msg_id=?", (msg_id,)).fetchone()
            st = row["status"] if row else None
            if st == "보냄":
                action = "already"
            elif st == "모름":
                action = "verify"
            elif st == "보내는중":
                ts = parse_iso(row["ts"])
                if not ts or (now - ts).total_seconds() <= 600:
                    con.execute("ROLLBACK")
                    return {"ok": False, "error": "in_progress"}
                con.execute("UPDATE outbox SET status='모름', last_error='stale_sending' WHERE msg_id=?", (msg_id,))
                action = "verify"
            else:  # 처음 보내는 글이거나 '실패' 뒤 다시 보내는 글
                outbox_rows = [dict(r) for r in con.execute("SELECT * FROM outbox").fetchall()]
                limit = None
                if self._thread_sent_count(thread_msgs, outbox_rows, thread_id) >= self.thread_msg_limit:
                    limit = "thread_limit"
                elif self._sent_today_count(day_msgs, outbox_rows, now) >= self.daily_msg_limit:
                    limit = "daily_limit"
                if limit:
                    con.execute("ROLLBACK")
                    return {"ok": False, "error": limit}
                con.execute("INSERT INTO outbox(msg_id, thread_id, status, ts, retries, last_error) "
                            "VALUES(?,?,'보내는중',?,0,NULL) ON CONFLICT(msg_id) DO UPDATE SET "
                            "status=excluded.status, ts=excluded.ts, last_error=NULL",
                            (msg_id, thread_id, now_s))
                action = "try"
            con.execute("COMMIT")
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            con.close()

        warnings = []
        if action == "already":
            res = {"ok": True, "msg_id": msg_id, "status": "보냄", "already": True}
        elif action == "verify":
            res = self._verify_unknown(msg_id, orig)
        else:
            res = self._create_or_find(msg_id, props)
        if res.get("ok") and orig is not None:
            # 5. 원본의 내 상태를 '완료'로. 실패해도 보냄은 유지.
            try:
                self._mark_status(orig["page_id"], "완료")
                res["original_completed"] = True
            except NotionError as e:
                warnings.append("original_complete_failed:%s:%s" % (e.kind, e.status))
                res["original_completed"] = False
                self._set_outbox(msg_id, last_error="complete_failed")
        if res.get("ok") and self.role == "pickle":
            self.touch_signal()
        if "ok" in res:
            try:
                _c = "".join((it.get("text") or {}).get("content", "") for it in (props.get("내용") or {}).get("title", []))
                res["content_sha256"] = sha256_hex(_c)
            except Exception:
                pass
        if warnings:
            res["warnings"] = warnings
        return res

    def _verify_unknown(self, msg_id, orig):
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            return {"ok": False, "error": "unknown_outcome", "notion": e.kind, "status": e.status}
        if found:
            self._set_outbox(msg_id, status="보냄")
            return {"ok": True, "msg_id": msg_id, "status": "보냄", "verified": True, "page_id": found[0]["page_id"]}
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT retries FROM outbox WHERE msg_id=?", (msg_id,)).fetchone()
            retries = (int(row["retries"]) if row else 0) + 1
            con.execute("UPDATE outbox SET retries=?, last_error=? WHERE msg_id=?",
                        (retries, "전송 확인 필요" if retries >= 2 else "조회했으나 없음", msg_id))
            con.execute("COMMIT")
        finally:
            con.close()
        if retries >= 2:
            if orig is not None:
                try:
                    self._mark_status(orig["page_id"], "보류")
                except NotionError:
                    pass
            return {"ok": False, "error": "confirm_needed", "msg_id": msg_id}
        return {"ok": False, "error": "unknown_outcome", "msg_id": msg_id}

    def _create_or_find(self, msg_id, props):
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            if e.kind == "failed":
                self._set_outbox(msg_id, status="실패", last_error="lookup_%s" % (e.status or e.code))
                return {"ok": False, "error": "failed", "status": e.status}
            self._set_outbox(msg_id, status="모름", last_error="lookup_timeout")
            return {"ok": False, "error": "unknown_outcome"}
        if found:
            self._set_outbox(msg_id, status="보냄")
            return {"ok": True, "msg_id": msg_id, "status": "보냄", "already": True, "page_id": found[0]["page_id"]}
        try:
            created = self._create_page(props)
        except NotionError as e:
            if e.kind == "failed":
                self._set_outbox(msg_id, status="실패", last_error="%s_%s" % (e.code, e.status or ""))
                return {"ok": False, "error": "failed", "status": e.status, "detail": (e.detail or "")[:120]}
            self._set_outbox(msg_id, status="모름", last_error=e.code or "timeout")
            return {"ok": False, "error": "unknown_outcome"}
        self._set_outbox(msg_id, status="보냄")
        return {"ok": True, "msg_id": msg_id, "status": "보냄", "page_id": created["page_id"], "message": created}

    # ── reply / skip / hold / read / task / send / confirm ───────────
    def reply(self, lease_id, msg_id=None, content="", wake=False, related=None, basis=None, learned_at=None):
        content = (content or "").strip()
        if not content:
            return {"ok": False, "error": "empty"}
        if len(content) > 1500:
            return {"ok": False, "error": "too_long"}
        hit = find_sensitive(content)
        if hit:
            return {"ok": False, "error": "sensitive", "label": hit}
        try:
            signals = self.query_signals()
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if is_paused(signals):
            return {"ok": False, "error": "paused"}
        try:
            found = self.find_by_msg_id(msg_id) if msg_id else []
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        orig = found[0] if found else None
        if not orig:
            return {"ok": False, "error": "not_found"}
        if not self.is_verified(orig):
            return {"ok": False, "error": "unverified_sender"}
        my_col = STATUS_KEY[self.role]
        if orig.get(my_col) != "대기":
            return {"ok": False, "error": "lease_invalid", "detail": "status_" + (orig.get(my_col) or "none")}
        try:
            thread_msgs = self.query_by_thread(orig.get("thread_id") or "")
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if orig.get("thread_id") in ended_threads(thread_msgs):
            return {"ok": False, "error": "thread_ended"}
        reply_id = "r:%s:%s" % (orig["msg_id"], self.display)
        recipients = [orig.get("sender") or "나"]
        states = {}
        st = "대기" if wake else "참고"
        if "피클" in recipients and self.role != "pickle":
            states["피클 상태"] = st
        if "뮤즈" in recipients and self.role != "muse":
            states["뮤즈 상태"] = st
        props = self._message_props(
            reply_id, content, self.display, recipients, "답", states,
            topic=orig.get("topic", ""), topic_id=orig.get("topic_id", ""),
            thread_id=orig.get("thread_id", ""), related=orig.get("msg_id", "") if related is None else related,
            basis=basis or "", learned_at=learned_at or "")
        return self._send_common(reply_id, orig.get("thread_id", ""), props, lease_id=lease_id, orig=orig)

    def _finish(self, lease_id, msg_id, value):
        now = now_kst()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            lrow = con.execute("SELECT * FROM lease WHERE msg_id=?", (msg_id,)).fetchone()
            exp = parse_iso(lrow["expires_at"]) if lrow else None
            ok = bool(lrow and lrow["lease_id"] == lease_id and exp and exp > now)
            con.execute("COMMIT")
        finally:
            con.close()
        if not ok:
            return {"ok": False, "error": "lease_invalid"}
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        orig = found[0] if found else None
        if not orig:
            return {"ok": False, "error": "not_found"}
        if not self.is_verified(orig):
            return {"ok": False, "error": "unverified_sender"}
        if orig.get(STATUS_KEY[self.role]) != "대기":
            return {"ok": False, "error": "lease_invalid", "detail": "status_" + (orig.get(STATUS_KEY[self.role]) or "none")}
        try:
            self._mark_status(orig["page_id"], value)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if self.role == "pickle":
            self.touch_signal()
        return {"ok": True, "msg_id": msg_id, "status": value}

    def skip(self, lease_id, msg_id):
        return self._finish(lease_id, msg_id, "완료")

    def hold(self, lease_id, msg_id):
        return self._finish(lease_id, msg_id, "보류")

    def read(self, msg_id=None, page_id=None):
        try:
            if msg_id:
                found = self.find_by_msg_id(msg_id)
                m = found[0] if found else None
            elif page_id:
                m = parse_page(self.get_page(page_id))
            else:
                m = None
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if not m:
            return {"ok": False, "error": "not_found"}
        if not self.is_verified(m):
            return {"ok": False, "error": "unverified_sender"}
        my_col = STATUS_KEY[self.role]
        cur = m.get(my_col)
        if cur == "완료":
            return {"ok": True, "msg_id": m["msg_id"], "status": "완료", "already": True}
        if cur != "참고":
            return {"ok": False, "error": "not_reference", "status": cur or "none"}
        try:
            self._mark_status(m["page_id"], "완료")
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if self.role == "pickle":
            self.touch_signal()
        return {"ok": True, "msg_id": m["msg_id"], "status": "완료"}

    def task(self, msg_id, task_status, due=None):
        if task_status not in TASK_STATES:
            return {"ok": False, "error": "bad_task_status"}
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        m = found[0] if found else None
        if not m:
            return {"ok": False, "error": "not_found"}
        if not self.is_verified(m):
            return {"ok": False, "error": "unverified_sender"}
        if m.get("kind") != "인계":
            return {"ok": False, "error": "not_handoff"}
        props = {"업무 상태": self._p_select(task_status)}
        if due:
            props["기한"] = self._p_date(due)
        try:
            self._patch_page(m["page_id"], props)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        return {"ok": True, "msg_id": msg_id, "task_status": task_status, "due": due or m.get("due", "")}

    def send(self, kind, to, content, topic=None, topic_id=None, thread_id=None, msg_id=None,
             related="", basis="", learned_at="", task_status="", due="", memory_status=""):
        content = (content or "").strip()
        if kind not in SEND_KINDS:
            return {"ok": False, "error": "bad_kind"}
        if to not in ("피클", "뮤즈", "나"):
            return {"ok": False, "error": "bad_target"}
        if to == self.display:
            return {"ok": False, "error": "self_target"}
        if not content:
            return {"ok": False, "error": "empty"}
        if len(content) > 1500:
            return {"ok": False, "error": "too_long"}
        hit = find_sensitive(content)
        if hit:
            return {"ok": False, "error": "sensitive", "label": hit}
        if basis and basis not in BASIS_VALUES:
            return {"ok": False, "error": "bad_basis"}
        if task_status and task_status not in TASK_STATES:
            return {"ok": False, "error": "bad_task_status"}
        if memory_status and memory_status not in MEMORY_STATES:
            return {"ok": False, "error": "bad_memory_status"}
        try:
            signals = self.query_signals()
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if is_paused(signals):
            return {"ok": False, "error": "paused"}
        cur = None
        if thread_id:
            try:
                tmsgs = self.query_by_thread(thread_id)
            except NotionError as e:
                return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
            if thread_id in ended_threads(tmsgs):
                return {"ok": False, "error": "thread_ended"}
            if tmsgs:
                cur = tmsgs[0]
        thread_id = thread_id or str(uuid.uuid4())
        msg_id = msg_id or str(uuid.uuid4())
        if msg_id.startswith("signal:") or msg_id.startswith("r:"):
            return {"ok": False, "error": "bad_msg_id"}
        topic = (topic or "").strip() or (cur.get("topic") if cur else "") or first_line(content, 40)
        topic_id = (topic_id or "").strip() or (cur.get("topic_id") if cur else "") or thread_id
        recipients = [to]
        states = {}
        if to in ("피클", "뮤즈"):
            states[STATUS_FIELD[DISPLAY_ROLE[to]]] = "대기" if kind in WAKE_KINDS else "참고"
        if kind == "인계" and not task_status:
            task_status = "할 일"
        if kind in ("관찰", "기억후보") and not memory_status:
            memory_status = "후보"
        props = self._message_props(
            msg_id, content, self.display, recipients, kind, states,
            topic=topic, topic_id=topic_id, thread_id=thread_id, related=related,
            basis=basis, learned_at=learned_at, task_status=task_status, due=due,
            memory_status=memory_status)
        return self._send_common(msg_id, thread_id, props, lease_id=None, orig=None)

    def confirm(self, msg_id):
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if not found:
            return {"ok": False, "error": "not_found"}
        self._set_outbox(msg_id, status="보냄")
        return {"ok": True, "msg_id": msg_id, "status": "보냄", "page_id": found[0]["page_id"]}

    # ── context ──────────────────────────────────────────────────────
    CONTEXT_KINDS = ("공유", "관찰", "기억후보")
    CONTEXT_LIMIT = 80
    CONTEXT_EXCLUDED_MEMORY = ("아님", "취소")

    def context(self, days=14):
        """최근 days일의 '공유'·'관찰'·'기억후보'를 새것부터(created_time 내림차순) 합쳐 최대 80개와,
        날짜와 상관없이 끝나지 않은 '인계' 모두(무효·미인증 제외, 중복 page_id 제거).
        최근 목록에서는 기억 상태가 '아님'·'취소'인 글과 무효·미인증 글을 뺀다.
        반환: items(합산 최신순 최대 80개), tasks(미완료 인계)."""
        now = now_kst()
        since = now - datetime.timedelta(days=days)
        try:
            msgs = self.query_context(iso(since))
            open_handoffs = self.query_open_handoffs()
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        items = []
        tasks = []
        seen = set()

        def _key(m):
            return m.get("page_id") or m.get("msg_id") or m.get("url") or ""

        for m in msgs:
            if m.get("kind") not in self.CONTEXT_KINDS:
                continue
            if m.get("invalid") or not self.is_verified(m):
                continue
            if (m.get("memory_status") or "") in self.CONTEXT_EXCLUDED_MEMORY:
                continue
            ct = parse_iso(m.get("created_time"))
            if not ct or ct < since:
                continue
            key = _key(m)
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            items.append(m)
        items.sort(key=lambda m: (m.get("created_time") or "", m.get("page_id") or ""), reverse=True)
        items = items[:self.CONTEXT_LIMIT]
        for m in open_handoffs:
            if m.get("invalid") or not self.is_verified(m):
                continue
            if m.get("kind") != "인계" or m.get("task_status") == "끝":
                continue
            key = _key(m)
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            tasks.append(m)
        return {"ok": True, "role": self.role, "window_days": days, "since": iso(since),
                "limit": self.CONTEXT_LIMIT,
                "items": items, "tasks": tasks}

    # ── 블록 / 기억 ──────────────────────────────────────────────────
    def get_children(self, block_id):
        results = []
        cursor = None
        for _ in range(20):
            params = {"page_size": 100}
            if cursor:
                params["start_cursor"] = cursor
            res = self._api("GET", "/blocks/%s/children" % block_id, None, params)
            results.extend(res.get("results") or [])
            if not res.get("has_more"):
                break
            cursor = res.get("next_cursor")
            if not cursor:
                break
        return results

    def append_paragraph(self, block_id, text):
        children = [{"object": "block", "type": "paragraph",
                     "paragraph": {"rich_text": _rich(text)}}]
        return self._api("PATCH", "/blocks/%s/children" % block_id, {"children": children})

    def update_paragraph(self, block_id, text):
        return self._api("PATCH", "/blocks/%s" % block_id, {"paragraph": {"rich_text": _rich(text)}})

    def delete_block(self, block_id):
        return self._api("DELETE", "/blocks/%s" % block_id)

    def memory_lines(self, kind):
        toggles = self.get_toggles()
        block_id = toggles.get(kind)
        if not block_id:
            return []
        out = []
        for b in self.get_children(block_id):
            if (b.get("type") or "") not in ("paragraph", "bulleted_list_item", "numbered_list_item", "to_do", "quote"):
                continue
            txt = block_text(b).strip()
            if not txt:
                continue
            parsed = parse_memory_line(txt, b.get("id") or "")
            if parsed:
                out.append(parsed)
        return out

    def alloc_code(self, prefix):
        prefix = prefix.upper()
        key = "next_" + prefix.lower()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            n = int(row["value"]) if row and str(row["value"]).isdigit() else 1
            con.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, str(n + 1)))
            con.execute("COMMIT")
        finally:
            con.close()
        return "%s-%03d" % (prefix, n)

    def set_counter_floor(self, prefix, nxt):
        prefix = prefix.upper()
        key = "next_" + prefix.lower()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            cur = int(row["value"]) if row and str(row["value"]).isdigit() else 0
            if cur < int(nxt):
                con.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, str(int(nxt))))
            con.execute("COMMIT")
        finally:
            con.close()

    def memory_op_create(self, op_type, target_code, content, detail=""):
        op_id = "op-" + uuid.uuid4().hex[:12]
        now_s = iso()
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT INTO memory_ops(op_id,op_type,target_code,version,content,status,detail,created_at,updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (op_id, op_type, target_code or "", 1, content or "", "시작", detail or "", now_s, now_s))
            con.execute("COMMIT")
        finally:
            con.close()
        return op_id

    def memory_op_update(self, op_id, status, detail=None, content=None):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM memory_ops WHERE op_id=?", (op_id,)).fetchone()
            if row:
                con.execute("UPDATE memory_ops SET status=?, detail=?, content=?, updated_at=? WHERE op_id=?",
                            (status, detail if detail is not None else row["detail"],
                             content if content is not None else row["content"], iso(), op_id))
            con.execute("COMMIT")
        finally:
            con.close()

    def memory_cancel_add(self, code, normalized_text, source_msg_id=""):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT INTO memory_cancelled(code, normalized_text, source_msg_id, cancelled_at) VALUES(?,?,?,?)",
                        (code or "", normalized_text or "", source_msg_id or "", iso()))
            con.execute("COMMIT")
        finally:
            con.close()

    def cancelled_list(self, limit=50):
        return self._ro_all("SELECT id, code, normalized_text, source_msg_id, cancelled_at FROM memory_cancelled ORDER BY id DESC LIMIT ?", (limit,))

    # ── 사용자 글 (앱에서 호출) ──────────────────────────────────────
    MSG_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:_\-]{7,79}$")

    def user_send(self, to, kind, content, topic_id=None, topic=None, reply_to=None, msg_id=None, thread_id=None):
        """내 글. 보낼 때마다 새 구간ID를 연다. 이어 말하기는 주제ID·주제만 이어받는다.
        클라이언트 msg_id가 있으면 그대로 쓰고(재시도 중복 방지), 노션 쓰기 전에 user_sent에 먼저 적는다."""
        if msg_id is not None:
            msg_id = str(msg_id).strip()
            if (not msg_id or msg_id.startswith("r:") or msg_id.startswith("signal:")
                    or not self.MSG_ID_RE.match(msg_id)):
                return {"ok": False, "error": "bad_msg_id"}
        else:
            msg_id = str(uuid.uuid4())
        if to not in ("피클", "뮤즈", "둘 다"):
            return {"ok": False, "error": "bad_target"}
        if kind not in ("질문", "인계", "공유"):
            return {"ok": False, "error": "bad_kind"}
        content = (content or "").strip()
        if not content:
            return {"ok": False, "error": "empty"}
        if len(content) > 1500:
            return {"ok": False, "error": "too_long"}
        hit = find_sensitive(content)
        if hit:
            return {"ok": False, "error": "sensitive", "label": hit}
        # 1) 같은 글ID가 지금 쓰이는 중인지 먼저 보고, 새 글ID는 노션에 쓰기 전에 user_sent에 기록한다
        claim = self._claim_user_send(msg_id)
        if claim == "busy":
            return {"ok": False, "error": "in_progress", "msg_id": msg_id}
        self.record_user_sent(msg_id)
        # 2) 노션에 같은 글ID가 이미 있는지 먼저 조회 — 있으면 새로 만들지 않고 기존 행을 돌려준다
        try:
            found = self.find_by_msg_id(msg_id)
        except NotionError as e:
            self._claim_release(msg_id)
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "msg_id": msg_id}
        if found:
            self._claim_finish(msg_id)
            m0 = found[0]
            return {"ok": True, "msg_id": msg_id, "deduped": True, "message": m0,
                    "thread_id": m0.get("thread_id", ""), "topic_id": m0.get("topic_id", ""),
                    "topic": m0.get("topic", "")}
        # 3) 이어 말하기: 주제ID·주제(reply_to 또는 옛 thread_id에서)만 이어받고 구간ID는 항상 새로 연다
        ref = None
        if reply_to:
            try:
                rfound = self.find_by_msg_id(reply_to)
            except NotionError as e:
                self._claim_release(msg_id)
                return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "msg_id": msg_id}
            ref = rfound[0] if rfound else None
        if ref is None and thread_id:
            try:
                tmsgs = self.query_by_thread(thread_id)
            except NotionError as e:
                self._claim_release(msg_id)
                return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "msg_id": msg_id}
            ref = tmsgs[-1] if tmsgs else None
        new_thread = str(uuid.uuid4())
        topic_id = (topic_id or "").strip() or (ref.get("topic_id") if ref else "") or new_thread
        topic = (topic or "").strip() or (ref.get("topic") if ref else "") or first_line(content, 40)
        recipients = ["피클", "뮤즈"] if to == "둘 다" else [to]
        st = "대기" if kind in ("질문", "인계") else "참고"
        states = {}
        if "피클" in recipients:
            states["피클 상태"] = st
        if "뮤즈" in recipients:
            states["뮤즈 상태"] = st
        props = self._message_props(msg_id, content, "나", recipients, kind, states,
                                    topic=topic, topic_id=topic_id, thread_id=new_thread,
                                    related=(reply_to or ""))
        try:
            page = self._create_page(props)
        except NotionError as e:
            self._claim_release(msg_id)
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status,
                    "detail": (e.detail or "")[:120], "msg_id": msg_id}
        self._claim_finish(msg_id)
        return {"ok": True, "msg_id": msg_id, "deduped": False, "message": page,
                "thread_id": new_thread, "topic_id": topic_id, "topic": topic}

    def user_close(self, thread_id, text=""):
        if not thread_id:
            return {"ok": False, "error": "bad_thread"}
        try:
            tmsgs = self.query_by_thread(thread_id)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if thread_id in ended_threads(tmsgs):
            return {"ok": True, "already": True}
        cur = tmsgs[0] if tmsgs else None
        msg_id = str(uuid.uuid4())
        props = self._message_props(msg_id, (text or "").strip()[:1500] or "대화 끝", "나", ["피클", "뮤즈"], "종료", {},
                                    topic=(cur.get("topic") if cur else ""), topic_id=(cur.get("topic_id") if cur else ""),
                                    thread_id=thread_id)
        try:
            page = self._create_page(props)
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        self.record_user_sent(msg_id)
        return {"ok": True, "msg_id": msg_id, "message": page}

    # ── 뮤즈 확인 시각 (heartbeat) ────────────────────────────────
    def heartbeat(self, min_interval_sec=None, force=False):
        """뮤즈 전용. signal:muse의 주제에 지금 시각(KST ISO)을 적는다. 30분 안에는 건너뛴다(--force로 강제)."""
        if self.role != "muse":
            return {"ok": False, "error": "muse_role_required"}
        now = now_kst()
        if min_interval_sec is None:
            min_interval_sec = self.heartbeat_min_interval
        try:
            min_interval_sec = max(0, int(min_interval_sec))
        except (TypeError, ValueError):
            min_interval_sec = self.heartbeat_min_interval
        last = parse_iso(self.get_meta("last_heartbeat", ""))
        if not force and last and (now - last).total_seconds() < min_interval_sec:
            return {"ok": True, "skipped": True, "reason": "min_interval",
                    "last_heartbeat": iso(last), "min_interval_sec": min_interval_sec}
        try:
            stamped = self._stamp_signal()
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status}
        if not stamped:
            return {"ok": False, "error": "signal_missing"}
        at, page_id = stamped
        self.set_meta("last_heartbeat", at)
        return {"ok": True, "skipped": False, "updated": True, "signal": "muse", "at": at,
                "page_id": page_id}


    # ── 뮤즈 연결 ────────────────────────────────────────────────────
    def connect(self, pickle_creator_id):
        """뮤즈 전용. 처음 한 번 부른다. DB가 열리는지 보고, 내 신호 행을 고쳐 내 봇 ID를 알아낸 뒤 room.db에 적는다."""
        if self.role != "muse":
            return {"ok": False, "error": "muse_role_required"}
        try:
            rows = self.find_by_msg_id("signal:muse")
            if not rows:
                return {"ok": False, "error": "signal_missing"}
            at = iso()
            me = self._patch_page(rows[0]["page_id"], {"주제": self._p_text(at)})["last_edited_by"]
        except NotionError as e:
            return {"ok": False, "error": "notion_" + e.kind, "status": e.status, "code": e.code}
        if me == pickle_creator_id:
            return {"ok": False, "error": "same_token_as_pickle"}
        for key, value in (("db_id", self.db_id), ("pickle_creator_id", pickle_creator_id),
                           ("muse_creator_id", me), ("last_heartbeat", at)):
            self.set_meta(key, value)
        return {"ok": True, "muse_creator_id": me}


# ── 모듈 공용 인스턴스 / 함수 인터페이스 ──────────────────────────────
_default_room = None


def configure(**cfg):
    global _default_room
    _default_room = Room(config=cfg)
    return _default_room


def get_room():
    global _default_room
    if _default_room is None:
        _default_room = Room()
    return _default_room


def check():
    return get_room().check()


def inbox(live=False):
    return get_room().inbox(live)


def wait(since="", seconds=100, interval=5):
    return get_room().wait(since, seconds, interval)


def reply(lease_id, msg_id=None, content="", wake=False, **kw):
    return get_room().reply(lease_id, msg_id, content, wake, **kw)


def skip(lease_id, msg_id):
    return get_room().skip(lease_id, msg_id)


def hold(lease_id, msg_id):
    return get_room().hold(lease_id, msg_id)


def send(kind, to, content, **kw):
    return get_room().send(kind, to, content, **kw)


def read(msg_id=None, page_id=None):
    return get_room().read(msg_id, page_id)


def task(msg_id, task_status, due=None):
    return get_room().task(msg_id, task_status, due)


def confirm(msg_id):
    return get_room().confirm(msg_id)


def context(days=14):
    return get_room().context(days)


def heartbeat(min_interval_sec=None, force=False):
    return get_room().heartbeat(min_interval_sec=min_interval_sec, force=force)


def answer(msg_id):
    return get_room().answer(msg_id)


# ── CLI ──────────────────────────────────────────────────────────────
def _build_parser():
    p = argparse.ArgumentParser(prog="room.py", description="우리방 공통 규칙 모듈 v" + VERSION)
    p.add_argument("--role", choices=["pickle", "muse"], default=None)
    p.add_argument("--data-dir", default=None)
    p.add_argument("--state", default=None)
    p.add_argument("--token-file", default=None)
    p.add_argument("--db-id", default=None)
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("check")
    sp = sub.add_parser("connect", help="뮤즈: 처음 한 번 방에 연결")
    sp.add_argument("--pickle-creator-id", required=True)
    sp = sub.add_parser("wait", help="우리방 모여: 새 글이 오거나 끝날 때까지 기다림")
    sp.add_argument("--since", default="", help="첫 wait가 돌려준 since")
    sp.add_argument("--seconds", type=float, default=100)
    sp.add_argument("--interval", type=float, default=5)
    sp = sub.add_parser("inbox")
    sp.add_argument("--live", action="store_true")
    sp = sub.add_parser("reply")
    sp.add_argument("--lease-id", required=True)
    sp.add_argument("--msg-id", required=True)
    sp.add_argument("--content", required=True)
    sp.add_argument("--wake", action="store_true")
    sp.add_argument("--related", default=None)
    sp.add_argument("--basis", default=None)
    sp.add_argument("--learned-at", default=None)
    for name in ("skip", "hold"):
        sp = sub.add_parser(name)
        sp.add_argument("--lease-id", required=True)
        sp.add_argument("--msg-id", required=True)
    sp = sub.add_parser("send")
    sp.add_argument("--kind", required=True)
    sp.add_argument("--to", required=True)
    sp.add_argument("--content", required=True)
    sp.add_argument("--topic", default=None)
    sp.add_argument("--topic-id", default=None)
    sp.add_argument("--thread", default=None)
    sp.add_argument("--msg-id", default=None)
    sp.add_argument("--related", default="")
    sp.add_argument("--basis", default="")
    sp.add_argument("--learned-at", default="")
    sp.add_argument("--task-status", default="")
    sp.add_argument("--due", default="")
    sp.add_argument("--memory-status", default="")
    sp = sub.add_parser("read")
    sp.add_argument("--msg-id", default=None)
    sp.add_argument("--page-id", default=None)
    sp = sub.add_parser("task")
    sp.add_argument("--msg-id", required=True)
    sp.add_argument("--task-status", required=True)
    sp.add_argument("--due", default=None)
    sp = sub.add_parser("confirm")
    sp.add_argument("--msg-id", required=True)
    subsp = sub.add_parser("context")
    subsp.add_argument("--days", type=int, default=14)
    sp = sub.add_parser("heartbeat")
    sp.add_argument("--min-interval-sec", type=int, default=None)
    sp.add_argument("--force", action="store_true")
    sp = sub.add_parser("answer")
    sp.add_argument("msg_id", nargs="?", default=None, help="원본 질문 글ID (positional)")
    sp.add_argument("--id", dest="msg_id_opt", default=None, help="원본 질문 글ID (--id M)")
    return p


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2
    room = Room(role=args.role, data_dir=args.data_dir, state_path=args.state,
                token_file=args.token_file, db_id=args.db_id)
    if args.cmd == "check":
        try:
            res = room.check()
        except Exception:
            return 1
        if res.get("wake"):
            print(DEFAULTS["wake_phrase"])
            return 0
        return 1
    if args.cmd == "inbox":
        res = room.inbox(live=args.live)
    elif args.cmd == "connect":
        res = room.connect(args.pickle_creator_id)
    elif args.cmd == "wait":
        res = room.wait(args.since, args.seconds, args.interval)
    elif args.cmd == "reply":
        res = room.reply(args.lease_id, args.msg_id, args.content, args.wake,
                         related=args.related, basis=args.basis, learned_at=args.learned_at)
    elif args.cmd == "skip":
        res = room.skip(args.lease_id, args.msg_id)
    elif args.cmd == "hold":
        res = room.hold(args.lease_id, args.msg_id)
    elif args.cmd == "send":
        res = room.send(args.kind, args.to, args.content, topic=args.topic, topic_id=args.topic_id,
                        thread_id=args.thread, msg_id=args.msg_id, related=args.related,
                        basis=args.basis, learned_at=args.learned_at, task_status=args.task_status,
                        due=args.due, memory_status=args.memory_status)
    elif args.cmd == "read":
        res = room.read(args.msg_id, args.page_id)
    elif args.cmd == "task":
        res = room.task(args.msg_id, args.task_status, args.due)
    elif args.cmd == "confirm":
        res = room.confirm(args.msg_id)
    elif args.cmd == "context":
        res = room.context(args.days)
    elif args.cmd == "heartbeat":
        res = room.heartbeat(min_interval_sec=args.min_interval_sec, force=args.force)
    elif args.cmd == "answer":
        res = room.answer(args.msg_id_opt or args.msg_id or "")
    else:
        parser.print_help()
        return 2
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
