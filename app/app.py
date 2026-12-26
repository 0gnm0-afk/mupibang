# 뮤피방 app.py — 피클·뮤즈 대화방 미니앱 백엔드 (room.py 공통 모듈 재사용)
import hmac
import json
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import Flask, jsonify, request

import notion_setup
import room

app = Flask(__name__)

DATA_DIR = os.environ.get("DATA_DIR", ".")
STATE_DB = os.path.join(DATA_DIR, "room.db")
TOKEN_FILE = os.path.join(DATA_DIR, "notion_token")

REPO_URL = "https://github.com/0gnm0-afk/mupibang"
RAW_URL = "https://raw.githubusercontent.com/0gnm0-afk/mupibang"

WAKE_LIMIT = room.DEFAULTS["daily_wake_limit"]
DAILY_MSG_LIMIT = room.DEFAULTS["daily_msg_limit"]
MUSE_STALE_MIN = 70
PENDING_STALE_MIN = 60
MAX_BYTES = 126 * 1024
MAX_LIST = 30


# ── 기본 도우미 ──────────────────────────────────────────────────────
def get_room(total_seconds=7.5):
    r = room.Room(role="pickle", data_dir=DATA_DIR, state_path=STATE_DB, token_file=TOKEN_FILE)
    r.deadline = time.monotonic() + total_seconds
    return r


def _token_value():
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _token_set():
    return bool(_token_value())


def _token_last4():
    t = _token_value()
    return t[-4:] if t else ""


def _session_token(r, create=True):
    tok = r.get_meta("session_token")
    if tok:
        return tok
    if not create:
        return None
    tok = "sess-" + uuid.uuid4().hex
    try:
        r.set_meta("session_token", tok)
    except Exception:
        pass
    return tok


def _session_ok(r):
    want = r.get_meta("session_token")
    got = request.headers.get("X-Room-Session", "")
    return bool(want and got and hmac.compare_digest(str(want), str(got)))


def _pass_ok(r):
    stored = r.get_meta("app_pass_hash")
    if not stored:
        return False
    got = (request.headers.get("X-Room-Pass") or "").strip()
    return room.verify_password(got, stored)


def _pass_set(r):
    return bool(r.get_meta("app_pass_hash"))


def _fmt_kst(s):
    dt = room.parse_iso(s)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


# ── 호출 기록 (시각·경로·방식·성공 여부만) ─────────────────────────────
def _log_api(path, method, ok):
    try:
        r = room.Room(role="pickle", data_dir=DATA_DIR, state_path=STATE_DB, token_file=TOKEN_FILE)
        con = r._connect()
        try:
            con.execute("CREATE TABLE IF NOT EXISTS api_log(id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "ts TEXT, path TEXT, method TEXT, ok INTEGER)")
            con.execute("INSERT INTO api_log(ts, path, method, ok) VALUES(?,?,?,?)",
                        (room.iso(), path[:80], method[:8], 1 if ok else 0))
            con.execute("DELETE FROM api_log WHERE id NOT IN (SELECT id FROM api_log ORDER BY id DESC LIMIT 200)")
        finally:
            con.close()
    except Exception:
        pass


def _recent_log(r, limit=20):
    rows = r._ro_all("SELECT ts, path, method, ok FROM api_log ORDER BY id DESC LIMIT ?", (limit,))
    return [{"ts": room.iso(room.parse_iso(x["ts"])) if room.parse_iso(x["ts"]) else x["ts"],
             "kst": _fmt_kst(x["ts"]), "path": x["path"], "method": x["method"], "ok": bool(x["ok"])} for x in rows]


@app.after_request
def _after(resp):
    if request.path.startswith("/api/"):
        _log_api(request.path, request.method, resp.status_code < 400)
    return resp


# ── 메시지/상태 모양 ─────────────────────────────────────────────────
def _sent_at(r, msg_id):
    """이 앱이 보낸 글(나·피클)의 초 단위 시각. 노션은 만든 시각을 분까지만 알려 줘서 순서를 맞출 때 쓴다."""
    if r is None:
        return ""
    if not hasattr(r, "sent_times"):
        r.sent_times = {x["msg_id"]: x["at"] for x in r._ro_all(
            "SELECT msg_id, ts AS at FROM outbox UNION ALL SELECT msg_id, created_at FROM user_sent")}
    return r.sent_times.get(msg_id) or ""


def format_msg(m, r=None, usent=None):
    sender = m.get("sender") or ""
    if r is not None and m.get("kind") != "신호":
        st = r.sender_status(m, usent)
    else:
        st = {"verified": True, "code": "ok", "note": ""}
    verified = bool(st.get("verified"))
    note = st.get("note") or ""
    return {
        "page_id": m.get("page_id", ""),
        "msg_id": m.get("msg_id", ""),
        "content": m.get("content", ""),
        "sender": sender,
        "recipients": m.get("recipients") or [],
        "kind": m.get("kind") or "",
        "pickle_status": m.get("pickle_status") or "",
        "muse_status": m.get("muse_status") or "",
        "topic": m.get("topic") or "",
        "topic_id": m.get("topic_id") or "",
        "thread_id": m.get("thread_id") or "",
        "related": m.get("related") or "",
        "basis": m.get("basis") or "",
        "learned_at": m.get("learned_at") or "",
        "task_status": m.get("task_status") or "",
        "due": m.get("due") or "",
        "memory_status": m.get("memory_status") or "",
        "invalid": bool(m.get("invalid")),
        "created_time": m.get("created_time") or "",
        "created_kst": _fmt_kst(m.get("created_time")),
        "sent_at": _sent_at(r, m.get("msg_id")),
        "last_edited_time": m.get("last_edited_time") or "",
        "verified": verified,
        "unverified": (not verified),
        "badge": "" if verified else "미인증",
        "verify_code": st.get("code") or "",
        "note": note,
        "url": m.get("url") or "",
    }


def _sig_time(row):
    if not row:
        return ""
    t = row.get("topic") or ""
    dt = room.parse_iso(t)
    if dt:
        return room.iso(dt)
    return row.get("last_edited_time") or ""


def _msg_identity(m):
    return m.get("page_id") or m.get("msg_id") or ""


def collect_unverified(r, usent, groups):
    seen = set()
    out = []
    for group in groups:
        for m in group:
            if m.get("kind") == "신호" or m.get("invalid"):
                continue
            key = _msg_identity(m)
            if key in seen:
                continue
            seen.add(key)
            st = r.sender_status(m, usent)
            if not st.get("verified"):
                out.append({"msg_id": m.get("msg_id", ""), "sender": m.get("sender", ""),
                            "code": st.get("code", ""), "note": st.get("note", "")})
    return out


def _status_ctx(r, extra_changed=None, with_recent=True):
    signals = r.query_signals()
    recent = []
    if with_recent:
        recent, _ = r.query_recent(MAX_LIST + 1)
    day_msgs = r.query_day()
    pending = r.query_pending()
    ended_rows = r.query_ended() if pending else []
    held_rows = r.query_held("pickle")
    usent = r.user_sent_ids()
    groups = [recent, pending, held_rows]
    if extra_changed:
        groups.append(extra_changed)
    unverified = collect_unverified(r, usent, groups)
    return {"signals": signals, "recent": recent, "day_msgs": day_msgs, "pending": pending,
            "ended_rows": ended_rows, "held_rows": held_rows, "usent": usent, "unverified": unverified}


def build_status(r, ctx):
    now = room.now_kst()
    dk = room.day_key_for(now)
    signals = ctx.get("signals") or []
    day_msgs = ctx.get("day_msgs") or []
    pending = ctx.get("pending") or []
    ended_rows = ctx.get("ended_rows") or []
    held_rows = ctx.get("held_rows") or []
    unverified = ctx.get("unverified") or []
    sig_p = room.signal_row(signals, "pickle")
    sig_m = room.signal_row(signals, "muse")
    last_muse = _sig_time(sig_m)
    last_pickle = _sig_time(sig_p)
    paused = room.is_paused(signals)
    daily = r.daily_get(dk)
    start, end = room.day_window(now)
    sent_today = sum(1 for m in day_msgs if m.get("sender") in ("피클", "뮤즈")
                     and not m.get("invalid") and not room.answers_user(m)
                     and room.in_window(m.get("created_time"), start, end)
                     and r.is_verified(m))
    ended = room.ended_threads(ended_rows)
    muse_connected = r.muse_connected()
    attention = []
    if muse_connected:
        mm = room.parse_iso(last_muse)
        if mm and (now - mm).total_seconds() > MUSE_STALE_MIN * 60:
            attention.append({"code": "muse_stale", "text": "뮤즈의 마지막 확인 시각이 70분 넘게 그대로예요."})
        if sig_m is None:
            attention.append({"code": "muse_signal_missing", "text": "뮤즈 신호 행을 찾지 못했어요."})
    for m in pending:
        if m.get("pickle_status") == "대기" and not m.get("invalid") and m.get("thread_id") not in ended:
            ct = room.parse_iso(m.get("created_time"))
            if ct and (now - ct).total_seconds() > PENDING_STALE_MIN * 60:
                attention.append({"code": "pickle_pending_stale", "text": "피클에게 온 '대기' 글이 1시간 넘게 남아 있어요.",
                                  "msg_id": m.get("msg_id", "")})
    outbox = r.outbox_rows()
    held = []
    for m in held_rows:
        if m.get("pickle_status") == "보류":
            reason = "처리권 3회 초과로 보류"
            for ob in outbox:
                if ob.get("msg_id") == "r:%s:피클" % m.get("msg_id") and ob.get("last_error") == "전송 확인 필요":
                    reason = "전송 확인 필요"
            held.append({"page_id": m.get("page_id", ""), "msg_id": m.get("msg_id", ""),
                         "content": m.get("content", "")[:200], "kind": m.get("kind", ""),
                         "sender": m.get("sender", ""), "recipients": m.get("recipients") or [],
                         "topic": m.get("topic", ""), "thread_id": m.get("thread_id", ""),
                         "reason": reason, "created_kst": _fmt_kst(m.get("created_time"))})
    for ob in outbox:
        if ob.get("status") == "모름" and int(ob.get("retries") or 0) >= 1:
            attention.append({"code": "send_unknown", "text": "전송이 확인되지 않은 글이 있어요(전송 확인 필요).",
                              "msg_id": ob.get("msg_id", "")})
    if unverified:
        attention.append({"code": "unverified_sender",
                          "text": "보낸이 확인 안 된(미인증) 글이 %d개 있어요." % len(unverified)})
    return {
        "muse_connected": muse_connected,
        "last_muse_check": last_muse,
        "last_muse_check_kst": _fmt_kst(last_muse),
        "last_pickle_processed": last_pickle,
        "last_pickle_processed_kst": _fmt_kst(last_pickle),
        "wake_today": daily["wake_count"],
        "wake_limit": WAKE_LIMIT,
        "daily_limit": DAILY_MSG_LIMIT,
        "routine_checked": daily["routine_checked"],
        "sent_today": sent_today,
        "paused": paused,
        "needs_attention": attention,
        "held": held,
        "day_key": dk,
        "unverified_count": len(unverified),
    }


def _cached_memory_counts(r):
    raw = r.get_meta("memory_counts")
    if not raw:
        return {"confirm_pending": 0, "today": 0, "confirmed": 0}
    try:
        d = json.loads(raw)
        return {"confirm_pending": int(d.get("confirm_pending", 0)),
                "today": int(d.get("today", 0)),
                "confirmed": int(d.get("confirmed", 0))}
    except Exception:
        return {"confirm_pending": 0, "today": 0, "confirmed": 0}


def _set_memory_counts(r, view):
    try:
        r.set_meta("memory_counts", json.dumps(view.get("counts") or {}, ensure_ascii=False))
    except Exception:
        pass


# ── 기억(노션 토글 하위 블록) ────────────────────────────────────────
def _memory_lines_parallel(r):
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {k: ex.submit(r.memory_lines, k) for k in ("today", "long", "past")}
        return {k: f.result() for k, f in futs.items()}


def load_memory_view(r):
    try:
        lines = _memory_lines_parallel(r)
    except room.NotionError as e:
        return {"ok": False, "error": "notion_" + e.kind, "status": e.status,
                "confirm_pending": [], "confirmed": [], "today": [], "past_count": 0,
                "counts": _cached_memory_counts(r)}
    return _shape_memory_view(r, lines)


def _sync_counters(r, lines):
    """다음 번호가 노션에 이미 있는 M-/N- 번호보다 항상 크게 한다."""
    for prefix, kind in (("M", "long"), ("N", "today")):
        top = max([l["number"] for l in lines[kind] + lines["past"] if l["prefix"] == prefix] or [0])
        r.set_counter_floor(prefix, top + 1)


def _shape_memory_view(r, lines):
    pending = [l for l in lines["long"] if l["pending"]]
    confirmed = [l for l in lines["long"] if not l["pending"]]
    view = {
        "ok": True,
        "confirm_pending": pending,
        "confirmed": confirmed,
        "today": lines["today"],
        "past_count": len(lines["past"]),
        "past": lines["past"][-30:][::-1],  # 최근에 옮긴 30건, 새것부터
        "counts": {"confirm_pending": len(pending), "today": len(lines["today"]),
                   "confirmed": len(confirmed)},
        "toggles": r.get_toggles(),
        "memo_url": r.get_meta("memo_url") or "",
    }
    _sync_counters(r, lines)
    _set_memory_counts(r, view)
    return view


def _find_line(lines, block_id=None, code=None):
    for kind in ("long", "today", "past"):
        for l in lines.get(kind, []):
            if block_id and l["block_id"] == block_id:
                return kind, l
            if code and l["code"] == code:
                return kind, l
    return None, None


_GUESS_PREFIX_RE = re.compile(r"^\s*추측\s*[:：]\s*")
_GUESS_END_RE = re.compile(r"\s*(?:듯함|듯하다|듯|것\s*같음|것\s*같다)$")


def _batchim(ch):
    """한글 글자의 받침 번호(없음 0, ㄴ 4, ㄹ 8). 한글이 아니면 -1."""
    n = ord(ch) - 0xAC00
    return n % 28 if 0 <= n < 11172 else -1


def _memory_line_text(code, category="", body="", basis="", date="", pending=False, replaces=""):
    """room.parse_memory_line이 나눈 칸(분류·내용·근거·날짜·확인 전·대신)에서 기억 줄 한 줄을 만든다."""
    fields = [x for x in (category, body, basis, date) if x]
    out = ("[%s] %s" % (code, " · ".join(fields))) if fields else ("[%s]" % code)
    if pending:
        out += " · 확인 전" + (", %s 대신" % replaces if replaces else "")
    elif replaces:
        out += " · %s 대신" % replaces
    return out


def _strip_pending(text):
    """줄 끝(날짜 뒤)의 '확인 전' 표시만 뗀다. 내용 안의 '확인 전'이라는 말은 그대로 둔다.
    'M-xxx 대신'은 남긴다."""
    p = room.parse_memory_line(text)
    if not p:
        return re.sub(r"\s+", " ", (text or "")).strip()
    return _memory_line_text(p["code"], p["category"], p["body"], p["basis"], p["date"],
                             pending=False, replaces=p["replaces"])


def _clean_guess_text(text):
    """'추측:' 접두어를 떼고, 끝의 '듯함'·'것 같음'을 사실 서술로 바꾼다.
    좋아하는 듯함→좋아함, 먹는 듯함→먹음, 자는 듯함→자는 편, 아침형인 듯함→아침형임, 있을 듯함→있을 것임, 어려운 듯함→어려운 편."""
    t = re.sub(r"\s+", " ", _GUESS_PREFIX_RE.sub("", text or "")).strip()
    stem = _GUESS_END_RE.sub("", t)
    if stem == t or not stem:
        return t
    if stem.endswith("선호하는"):
        return stem[:-2]
    if stem.endswith("하는"):
        return stem[:-2] + "함"
    if stem.endswith("는") and len(stem) > 1 and _batchim(stem[-2]) > 0:
        return stem[:-1] + "음"
    if stem.endswith("인"):
        return stem[:-1] + "임"
    if stem.endswith("던") or _batchim(stem[-1]) == 8:
        return stem + " 것임"
    return stem + " 편"


def _rewrite_memory_line(line, new_text, today):
    """기존 줄에서 내용만 바꾼다. 분류·근거는 두고 날짜는 today로, '확인 전'은 뺀다.
    new_text가 `[M-xxx] …` 전체 줄이면 그 줄의 내용만 꺼내 쓴다. 내용이 비면 빈 문자열."""
    body = (new_text or "").strip()
    whole = room.parse_memory_line(body)
    if whole:
        body = whole["body"] or whole["category"]
    body = room.normalize_memory_field(body)
    if not body:
        return ""
    p = room.parse_memory_line(line["text"])
    return _memory_line_text(p["code"], p["category"], body, p["basis"], today, replaces=p["replaces"])


def _append_memory(r, kind, op_type, code, text, detail):
    """줄을 더하고 다시 읽어 확인한 뒤 작업 번호를 돌려준다. 적히지 않았으면 None."""
    op = r.memory_op_create(op_type, code, text, json.dumps(detail, ensure_ascii=False))
    try:
        try:
            r.append_paragraph(r.get_toggles()[kind], text)
        except room.NotionError as e:
            if e.kind != "unknown":
                raise
            # 응답만 끊기고 실제로는 적혔을 수 있다. 다시 보내지 않고 아래에서 읽어 확인한다.
        written = any(x["code"] == code and x["text"] == text for x in r.memory_lines(kind))
    except room.NotionError as e:
        r.memory_op_update(op, "실패", "notion_%s_%s" % (e.kind, e.status))
        raise
    if not written:
        r.memory_op_update(op, "실패", "추가 재조회 불일치")
        return None
    return op


def _retire_replaced(r, line, long_lines):
    """'M-xxx 대신' 줄이 확정되면 옛 줄을 '지난 기억'으로 옮긴다."""
    old = next((x for x in long_lines if x["code"] == line["replaces"]), None)
    if old:
        r.append_paragraph(r.get_toggles()["past"], old["text"])
        r.delete_block(old["block_id"])


def _op_sources(r, code):
    ids = []
    for op in r._ro_all("SELECT detail FROM memory_ops WHERE target_code=?", (code,)):
        try:
            d = json.loads(op.get("detail") or "{}")
        except Exception:
            continue
        for x in d.get("source_msg_ids", []) if isinstance(d, dict) else []:
            if x and x not in ids:
                ids.append(x)
    return ids


def _mark_source_messages(r, msgs_by_id, ids, memory_status, invalid=None):
    patched = []
    for mid in ids:
        m = msgs_by_id.get(mid)
        if not m:
            continue
        props = {}
        if memory_status:
            props["기억 상태"] = r._p_select(memory_status)
        if invalid is not None:
            props["무효"] = {"checkbox": bool(invalid)}
        if not props:
            continue
        try:
            r._patch_page(m["page_id"], props)
            patched.append(mid)
        except room.NotionError:
            pass
    return patched


def _memory_maintenance(r, lines):
    """30일 동안 다시 보이지 않은 '요즘의 나' 줄을 '지난 기억'으로 옮긴다."""
    moved = []
    cutoff = (room.now_kst() - timedelta(days=30)).strftime("%Y-%m-%d")
    toggles = r.get_toggles()
    for l in lines.get("today", []):
        if l.get("date") and l["date"] < cutoff:
            try:
                r.append_paragraph(toggles["past"], l["text"])
                r.delete_block(l["block_id"])
                moved.append(l["code"])
            except room.NotionError:
                pass
    return moved


def _user_memory_action(r, body):
    action = (body.get("action") or "").strip()
    block_id = body.get("block_id") or ""
    code = body.get("code") or ""
    seen_text = (body.get("text") or "").strip()
    new_text = (body.get("new_text") or "").strip()
    if action not in ("맞아요", "고치기", "아니에요", "기억하기", "되돌리기"):
        return {"ok": False, "error": "bad_action"}, 400
    try:
        lines = _memory_lines_parallel(r)
    except room.NotionError as e:
        return {"ok": False, "error": "notion_" + e.kind, "status": e.status}, 502
    kind, line = _find_line(lines, block_id=block_id, code=code)
    if not line or line["text"] != seen_text:
        return {"ok": False, "error": "stale", "memory": _shape_memory_view(r, lines)}, 409
    source_ids = _op_sources(r, line["code"])
    msgs_by_id = {}
    for mid in source_ids:
        try:
            found = r.find_by_msg_id(mid)
        except room.NotionError:
            found = []
        if found:
            msgs_by_id[mid] = found[0]
    op = None
    try:
        if action == "맞아요":
            if line["prefix"] != "M" or not line["pending"]:
                return {"ok": True, "already": True, "memory": _shape_memory_view(r, lines)}, 200
            final = _strip_pending(line["text"])
            op = r.memory_op_create("확정", line["code"], final, json.dumps({"source_msg_ids": source_ids}))
            r.update_paragraph(line["block_id"], final)
            after = r.memory_lines("long")
            ok = any(x["block_id"] == line["block_id"] and x["text"] == final for x in after)
            if not ok:
                r.memory_op_update(op, "실패", "재조회 불일치")
                return {"ok": False, "error": "verify_failed"}, 502
            _retire_replaced(r, line, after)
            _mark_source_messages(r, msgs_by_id, source_ids, "확정")
            r.memory_op_update(op, "완료")
            r.touch_signal()
        elif action == "고치기":
            if not new_text:
                return {"ok": False, "error": "empty_new_text"}, 400
            hit = room.find_sensitive(new_text)
            if hit:
                return {"ok": False, "error": "sensitive", "label": hit}, 400
            if len(new_text) > 1500:
                return {"ok": False, "error": "too_long"}, 400
            final = _rewrite_memory_line(line, new_text, room.now_kst().strftime("%Y-%m-%d"))
            if not final:
                return {"ok": False, "error": "empty_new_text"}, 400
            op = r.memory_op_create("확정", line["code"], final, json.dumps({"source_msg_ids": source_ids, "how": "고치기"}))
            r.update_paragraph(line["block_id"], final)
            after = r.memory_lines(kind)
            ok = any(x["block_id"] == line["block_id"] and x["text"] == final for x in after)
            if not ok:
                r.memory_op_update(op, "실패", "재조회 불일치")
                return {"ok": False, "error": "verify_failed"}, 502
            if kind == "long":
                _retire_replaced(r, line, after)
            _mark_source_messages(r, msgs_by_id, source_ids, "확정" if kind == "long" else "요즘")
            r.memory_op_update(op, "완료")
            r.touch_signal()
        elif action in ("아니에요", "되돌리기"):
            # 확정된 M- 줄은 '되돌리기'로만, 확인 전 M- 줄과 N- 줄은 '아니에요'로 지운다
            if action == "되돌리기" and line["prefix"] != "M":
                return {"ok": False, "error": "not_cancellable"}, 400
            if action == "아니에요" and line["prefix"] == "M" and not line["pending"]:
                return {"ok": False, "error": "not_cancellable"}, 400
            op = r.memory_op_create("취소", line["code"], line["text"],
                                    json.dumps({"source_msg_ids": source_ids, "how": action}, ensure_ascii=False))
            r.delete_block(line["block_id"])
            after = r.memory_lines(kind)
            if any(x["block_id"] == line["block_id"] for x in after):
                r.memory_op_update(op, "실패", "삭제 재조회 불일치")
                return {"ok": False, "error": "verify_failed"}, 502
            r.memory_cancel_add(line["code"], line["body"] or line["text"], source_ids[0] if source_ids else "")
            _mark_source_messages(r, msgs_by_id, source_ids, "취소", invalid=True)
            r.memory_op_update(op, "완료")
            r.touch_signal()
        elif action == "기억하기":
            if line["prefix"] != "N":
                return {"ok": False, "error": "not_today_line"}, 400
            code_new = r.alloc_code("M")
            basis = " · ".join(c for c in map(_clean_guess_text, line["basis"].split(" · ")) if c)
            final = _memory_line_text(code_new, room.normalize_memory_field(_clean_guess_text(line["category"])),
                                      room.normalize_memory_field(_clean_guess_text(line["body"])), basis,
                                      line["date"] or room.now_kst().strftime("%Y-%m-%d"))
            op = _append_memory(r, "long", "새로", code_new, final,
                                {"source_msg_ids": source_ids, "how": "요즘의나에서 기억하기", "from": line["code"]})
            if not op:
                return {"ok": False, "error": "verify_failed"}, 502
            # 추가가 확인된 뒤에만 '요즘의 나' 원본 블록을 지우고, 지워졌는지 다시 본다
            r.delete_block(line["block_id"])
            after_today = r.memory_lines("today")
            if any(x["block_id"] == line["block_id"] for x in after_today):
                r.memory_op_update(op, "실패", "원본 삭제 재조회 불일치")
                return {"ok": False, "error": "verify_failed", "stage": "delete", "added": code_new}, 502
            r.memory_op_update(op, "완료")
            r.touch_signal()
    except room.NotionError as e:
        try:
            if op:
                r.memory_op_update(op, "실패", "notion_%s_%s" % (e.kind, e.status))
        except Exception:
            pass
        return {"ok": False, "error": "notion_" + e.kind, "status": e.status}, 502

    try:
        fresh_lines = _memory_lines_parallel(r)
        if _memory_maintenance(r, fresh_lines):
            fresh_lines = _memory_lines_parallel(r)
        view = _shape_memory_view(r, fresh_lines)
    except room.NotionError as e:
        view = {"ok": False, "error": "notion_" + e.kind, "counts": _cached_memory_counts(r)}
    return {"ok": True, "action": action, "memory": view}, 200


def _read_new_line(code, line, basis):
    """새로 적을 줄을 칸으로 나눈다. 줄바꿈은 빈칸으로 바꾸고, 문장 하나만 오면 분류를 '기타'로 둔다.
    근거와 날짜가 없으면 basis와 오늘로 채운다. 내용이 없으면 None."""
    p = room.parse_memory_line("[%s] %s" % (code, re.sub(r"\s+", " ", line or "").strip()))
    if not p["body"]:
        p["category"], p["body"] = "기타", p["category"]
    p["category"] = room.normalize_memory_field(p["category"])
    p["body"] = room.normalize_memory_field(p["body"])
    p["basis"] = p["basis"] or basis
    p["date"] = p["date"] or room.now_kst().strftime("%Y-%m-%d")
    return p if p["body"] else None


def _refresh_counts(r):
    """화면 배지에 쓰는 기억 개수를 새로 센다. 이미 적은 뒤라 실패해도 결과를 바꾸지 않는다."""
    try:
        return _shape_memory_view(r, _memory_lines_parallel(r))["counts"]
    except room.NotionError:
        return _cached_memory_counts(r)


def _agent_memory(r, body):
    """피클이 기억을 적는 곳. 노션 오류는 500이 아니라 ok: false로 알린다."""
    try:
        lines = _memory_lines_parallel(r)
        _sync_counters(r, lines)
        if body.get("direct"):
            return _agent_memory_direct(r, body)
        return _agent_memory_decide(r, body, lines)
    except room.NotionError as e:
        return {"ok": False, "error": "notion_" + e.kind, "status": e.status}


def _agent_memory_direct(r, body):
    """내가 피클에게 직접 말한 사실."""
    basis = body.get("basis") or "직접 들음"
    if basis not in ("기억해 달라고 함", "직접 들음"):
        return {"ok": False, "error": "bad_basis"}
    code = r.alloc_code("M")
    cat = room.normalize_memory_field(body.get("category"))
    bod = room.normalize_memory_field(body.get("body"))
    if cat or bod:
        raw = " · ".join(x for x in (cat or "기타", bod, basis + "(피클)", (body.get("learned_at") or "").strip()) if x)
    else:
        raw = body.get("line")
    p = _read_new_line(code, raw, basis + "(피클)")
    if not p:
        return {"ok": False, "error": "empty_line"}
    final = _memory_line_text(code, p["category"], p["body"], p["basis"], p["date"],
                              pending=p["pending"] or basis == "직접 들음", replaces=p["replaces"])
    if room.find_sensitive(final):
        return {"ok": False, "error": "sensitive"}
    op = _append_memory(r, "long", "새로", code, final, {"how": "직접 들음", "basis": basis})
    if not op:
        return {"ok": False, "error": "verify_failed"}
    r.memory_op_update(op, "완료")
    return {"ok": True, "direct": True, "code": code, "line": final, "counts": _refresh_counts(r)}


def _agent_memory_decide(r, body, lines):
    """방에 올라온 '기억후보'·'관찰' 하나를 판단한다."""
    msg_id = body.get("msg_id") or ""
    decision = body.get("decision") or ""
    found = r.find_by_msg_id(msg_id)
    if not found:
        return {"ok": False, "error": "not_found"}
    msg = found[0]
    if not r.is_verified(msg):
        return {"ok": False, "error": "unverified_sender"}
    if (msg.get("memory_status") or "") not in ("", "후보"):
        return {"ok": True, "already": True, "msg_id": msg_id, "memory_status": msg.get("memory_status")}

    detail = {"source_msg_ids": [msg_id], "how": "기억후보 판단:" + decision}
    default_basis = "%s(%s)" % (msg.get("basis") or ("관찰" if msg.get("kind") == "관찰" else "직접 들음"), msg.get("sender"))
    op, final = None, ""
    if decision in ("새로", "요즘", "M-번호 대신"):
        replaces = ""
        if decision == "M-번호 대신":
            replaces = body.get("code") or ""
            _, old = _find_line(lines, code=replaces)
            if not old or old["prefix"] != "M":
                return {"ok": False, "error": "old_code_not_found"}
            if not (body.get("line") or "").strip():
                return {"ok": False, "error": "empty_line"}
        target = "today" if decision == "요즘" or (decision == "새로" and body.get("target") == "today") else "long"
        code = r.alloc_code("M" if target == "long" else "N")
        p = _read_new_line(code, body.get("line") or msg.get("content"), default_basis)
        if not p:
            return {"ok": False, "error": "empty_line"}
        replaces = replaces or (p["replaces"] if target == "long" else "")
        # 내가 기억해 달라고 한 것만 바로 확정으로 적는다(근거 칸만 본다)
        pending = target == "long" and (p["pending"] or bool(replaces)
                                        or not re.search("기억해 달라고|확정", p["basis"]))
        final = _memory_line_text(code, p["category"], p["body"], p["basis"], p["date"], pending=pending, replaces=replaces)
        if room.find_sensitive(final):
            return {"ok": False, "error": "sensitive"}
        op = _append_memory(r, target, "새로", code, final, detail)
        if not op:
            return {"ok": False, "error": "verify_failed"}
        memory_status = "요즘" if target == "today" else ("확인 전" if pending else "확정")
    elif decision == "날짜 고치기":
        kind, line = _find_line(lines, code=body.get("code") or "")
        if not line:
            return {"ok": False, "error": "line_not_found"}
        code = line["code"]
        final = _memory_line_text(code, line["category"], line["body"], line["basis"],
                                  room.now_kst().strftime("%Y-%m-%d"), pending=line["pending"], replaces=line["replaces"])
        op = r.memory_op_create("날짜 고치기", code, final, json.dumps(detail, ensure_ascii=False))
        try:
            r.update_paragraph(line["block_id"], final)
            written = any(x["block_id"] == line["block_id"] and x["text"] == final for x in r.memory_lines(kind))
        except room.NotionError as e:
            r.memory_op_update(op, "실패", "notion_%s_%s" % (e.kind, e.status))
            raise
        if not written:
            r.memory_op_update(op, "실패", "수정 재조회 불일치")
            return {"ok": False, "error": "verify_failed"}
        memory_status = "요즘" if line["prefix"] == "N" else ("확인 전" if line["pending"] else "확정")
    elif decision in ("이미 있음", "아님"):
        code, memory_status = "", "아님"
    else:
        return {"ok": False, "error": "bad_decision"}

    props = {"기억 상태": r._p_select(memory_status)}
    if msg.get("pickle_status") in ("대기", "참고"):
        props["피클 상태"] = r._p_select("완료")
    try:
        r._patch_page(msg["page_id"], props)
    except room.NotionError as e:
        if op:
            r.memory_op_update(op, "실패", "메시지 상태 갱신 실패")
        # 기억 줄은 이미 적혔다. 같은 후보를 다시 '새로'로 적지 않도록 코드와 줄을 함께 알린다.
        return {"ok": False, "error": "status_update_failed", "notion": e.kind, "code": code, "line": final}
    if op:
        r.memory_op_update(op, "완료")
    r.touch_signal()
    return {"ok": True, "msg_id": msg_id, "decision": decision, "memory_status": memory_status,
            "code": code, "line": final, "counts": _refresh_counts(r)}


# ── 설정 도우미 ──────────────────────────────────────────────────────
def _parse_page_id(value):
    v = (value or "").strip()
    if not v:
        return ""
    # 주소 끝의 32자리가 페이지 ID다. 앞의 제목이 a~f로 끝나도 섞이지 않게 뒤에서부터 맞춘다
    m = re.search(r"([0-9a-fA-F]{32})/?$", re.split(r"[?#]", v)[0].replace("-", ""))
    if not m:
        return ""
    h = m.group(1).lower()
    return "%s-%s-%s-%s-%s" % (h[0:8], h[8:12], h[12:16], h[16:20], h[20:32])


def _muse_message(r):
    ids = r.creator_ids()
    if not r.db_id or not ids["pickle"]:
        return ""
    sha = room.file_sha256(os.path.join(BASE_DIR, "room.py"))
    return (
        "뮤즈야, 피클과 함께 쓰는 대화방 '뮤피방'에 들어와 줘. 못 하는 것이 있으면 다른 방법으로 바꾸지 말고 무엇이 안 되는지 말해 줘.\n"
        "\n"
        "1. 먼저 읽기: " + REPO_URL + "/blob/v" + room.VERSION + "/docs/muse.md 를 읽고, 무엇을 설치하는지 나에게 짧게 설명해. 내가 좋다고 하면 그 문서의 순서대로 해.\n"
        "2. 받을 파일: " + RAW_URL + "/v" + room.VERSION + "/app/room.py\n"
        "   SHA-256: " + sha + "\n"
        "   값이 다르면 설치하지 말고 멈춰.\n"
        "3. 연결 값\n"
        "   - 대화 DB ID: " + r.db_id + "\n"
        "   - 피클 연결 ID: " + ids["pickle"] + "\n"
        "4. 노션 토큰은 이 글에 없어. 문서의 '토큰 넣기'대로 나에게 받아. 받은 토큰은 다시 출력하지 마.\n"
        "5. connect가 성공하면 나에게 '뮤피방 앱의 관리 탭에서 뮤즈 연결을 눌러 주세요'라고 말해."
    )


def _setup_info(r):
    ids = r.creator_ids()
    toggles = r.get_toggles()
    return {
        "memo_page_url": r.get_meta("memo_url") or "",
        "db_id": r.db_id,
        "room_ready": bool(r.db_id and ids["pickle"] and all(toggles.values())),
        "toggles": toggles,
        "room_py_version": room.VERSION,
        "room_py_sha256": room.file_sha256(os.path.join(BASE_DIR, "room.py")),
        "creator_ids": ids,
        "muse_message": _muse_message(r),
        "guide_url": REPO_URL,
    }


def _token_missing_connection():
    return {"state": "token_missing",
            "text": "노션 토큰이 아직 저장되지 않았어요. 관리 탭의 노션 연결 설정에서 '뮤피방-피클' 토큰을 넣어 주세요."}


def _conn_error(e):
    if e.kind == "failed" and e.code == "token_missing":
        return _token_missing_connection()
    if e.code == "room_missing":
        return {"state": "room_missing", "text": "노션에 방이 아직 없어요. 관리 탭에서 '저장하고 방 만들기'를 눌러 주세요."}
    if e.status == 404:
        return {"state": "not_shared", "text": "노션 페이지를 찾지 못했어요. 그 페이지에 '뮤피방-피클' 연결을 추가했는지 확인해 주세요."}
    if e.kind == "unknown":
        return {"state": "timeout", "text": "노션 응답이 없어요(시간 초과). 잠시 뒤 다시 확인해 주세요."}
    if e.status in (401, 403):
        return {"state": "unauthorized", "text": "노션 토큰이 거부됐어요. 노션 설정에서 연결을 확인해 주세요."}
    return {"state": "error", "status": e.status, "text": "노션을 불러오지 못했어요."}


def _fit_payload(out, messages, max_bytes=MAX_BYTES):
    while True:
        raw = json.dumps(out, ensure_ascii=False)
        if len(raw.encode("utf-8")) <= max_bytes:
            return out
        if not messages:
            out["messages"] = []
            out["truncated"] = True
            return out
        messages.pop(0)
        out["truncated"] = True


# ── API: 읽기 ────────────────────────────────────────────────────────
@app.get("/api/load")
def api_load():
    r = get_room(7.5)
    csrf = _session_token(r, create=True)
    token_set = _token_set()
    info = _setup_info(r)
    out = {
        "ok": True,
        "csrf": csrf,
        "token_set": token_set,
        "token_last4": _token_last4(),
        "app_password_set": _pass_set(r),
        "paused": False,
        "connection": {"state": "ok"},
        "messages": [],
        "has_more": False,
        "oldest_cursor": "",
        "status": None,
        "memory": {"confirm_pending": [], "confirmed": [], "today": [], "counts": _cached_memory_counts(r)},
        "setup_info": info,
        "truncated": False,
    }
    if not token_set:
        out["connection"] = _token_missing_connection()
        return jsonify(out)
    try:
        ctx = _status_ctx(r)
    except room.NotionError as e:
        out["connection"] = _conn_error(e)
        return jsonify(out)
    out["connection"] = {"state": "ok"}
    out["status"] = build_status(r, ctx)
    out["muse_candidate"] = notion_setup.muse_candidate(r, ctx["signals"])
    out["paused"] = out["status"]["paused"]
    usent = ctx["usent"]
    recent = ctx["recent"]
    shown = recent[-MAX_LIST:]
    out["has_more"] = len(recent) > MAX_LIST
    out["oldest_cursor"] = shown[0].get("created_time", "") if shown else ""
    out["messages"] = [format_msg(m, r, usent) for m in shown]
    out["memory"] = load_memory_view(r)
    _fit_payload(out, out["messages"])
    return jsonify(out)


@app.get("/api/updates")
def api_updates():
    after = request.args.get("after", "")
    r = get_room(7.5)
    out = {"ok": True, "cursor": after, "changed": [], "status": None, "paused": None,
           "memory_counts": _cached_memory_counts(r), "connection": {"state": "ok"},
           "api_log": _recent_log(r), "changes": False}
    if not _token_set():
        out["ok"] = False
        out["connection"] = _token_missing_connection()
        return jsonify(out)
    try:
        changed = r.query_changed_since(after) if after else []
        ctx = _status_ctx(r, extra_changed=changed)
    except room.NotionError as e:
        out["ok"] = False
        out["connection"] = _conn_error(e)
        return jsonify(out)
    status = build_status(r, ctx)
    out["status"] = status
    out["paused"] = status["paused"]
    usent = ctx["usent"]
    if not after:
        changed = ctx["recent"][-MAX_LIST:]
    times = [m.get("last_edited_time") or "" for m in
             (ctx["signals"] + ctx["recent"] + ctx["pending"] + ctx["held_rows"] + ctx["ended_rows"] + changed)]
    times = [t for t in times if t]
    cursor = max(times) if times else ""
    out["cursor"] = cursor if cursor else after
    out["changed"] = [format_msg(m, r, usent) for m in changed]
    out["changes"] = bool(changed) or (after != out["cursor"])
    _fit_changed(out)
    return jsonify(out)


def _fit_changed(out, max_bytes=MAX_BYTES):
    while out.get("changed"):
        raw = json.dumps(out, ensure_ascii=False)
        if len(raw.encode("utf-8")) <= max_bytes:
            return
        out["changed"].pop(0)
        out["truncated"] = True


@app.get("/api/history")
def api_history():
    before = request.args.get("before", "")
    r = get_room(7.5)
    out = {"ok": True, "messages": [], "next_before": "", "has_more": False, "connection": {"state": "ok"}}
    if not _token_set():
        out["ok"] = False
        out["connection"] = _token_missing_connection()
        return jsonify(out)
    try:
        if before:
            take, has_more = r.query_before(before, MAX_LIST)
        else:
            recent, _ = r.query_recent(MAX_LIST * 2 + 1)
            older = recent[:-MAX_LIST] if len(recent) > MAX_LIST else []
            take = older[-MAX_LIST:]
            has_more = len(older) > len(take)
    except room.NotionError as e:
        out["ok"] = False
        out["connection"] = _conn_error(e)
        return jsonify(out)
    usent = r.user_sent_ids()
    out["messages"] = [format_msg(m, r, usent) for m in take]
    out["has_more"] = bool(has_more)
    out["next_before"] = take[0].get("created_time", "") if take else ""
    _fit_payload(out, out["messages"])
    return jsonify(out)


# ── API: 사용자 동작 ─────────────────────────────────────────────────
@app.post("/api/user/send")
def api_user_send():
    r = get_room(7.5)
    if not _session_ok(r):
        return jsonify(ok=False, error="session_invalid"), 403
    body = request.get_json(silent=True) or {}
    res = r.user_send(body.get("to") or "둘 다", body.get("kind") or "질문",
                      body.get("content") or "",
                      topic_id=body.get("topic_id"), topic=body.get("topic"),
                      reply_to=body.get("reply_to"), msg_id=body.get("msg_id"),
                      thread_id=body.get("thread_id") or None)
    if res.get("ok"):
        if res.get("message") is not None:
            res["message"] = format_msg(res["message"], r, r.user_sent_ids())
        return jsonify(res), 200
    if res.get("error") == "in_progress":
        return jsonify(res), 409
    code = 400 if res.get("error") in ("empty", "too_long", "sensitive", "bad_target", "bad_kind", "bad_msg_id", "thread_ended") else 502
    return jsonify(res), code


@app.post("/api/user/close")
def api_user_close():
    r = get_room(7.5)
    if not _session_ok(r):
        return jsonify(ok=False, error="session_invalid"), 403
    body = request.get_json(silent=True) or {}
    res = r.user_close(body.get("thread_id") or "", body.get("text") or "")
    if res.get("ok") and res.get("message"):
        res["message"] = format_msg(res["message"], r, r.user_sent_ids())
    return jsonify(res), (200 if res.get("ok") else 502)


@app.post("/api/user/pause")
def api_user_pause():
    r = get_room(7.5)
    if not _session_ok(r):
        return jsonify(ok=False, error="session_invalid"), 403
    body = request.get_json(silent=True) or {}
    res = r.set_pause(bool(body.get("paused")))
    return jsonify(res), (200 if res.get("ok") else 502)


@app.post("/api/user/memory")
def api_user_memory():
    r = get_room(7.5)
    if not _session_ok(r):
        return jsonify(ok=False, error="session_invalid"), 403
    if not _pass_set(r):
        return jsonify(ok=False, error="app_password_required"), 403
    if not _pass_ok(r):
        return jsonify(ok=False, error="app_password_invalid"), 403
    body = request.get_json(silent=True) or {}
    res, code = _user_memory_action(r, body)
    return jsonify(res), code


@app.post("/api/user/setup")
def api_user_setup():
    r = get_room(7.5)
    if not _session_ok(r):
        return jsonify(ok=False, error="session_invalid"), 403
    if _pass_set(r) and not _pass_ok(r):
        return jsonify(ok=False, error="app_password_invalid"), 403
    body = request.get_json(silent=True) or {}
    warnings = []
    # 1) 앱 비밀번호 (6자리 숫자)
    newpw = (body.get("app_password") or "").strip()
    if newpw:
        if not re.match(r"^\d{6}$", newpw):
            return jsonify(ok=False, error="bad_app_password"), 400
        r.set_meta("app_pass_hash", room.hash_password(newpw))
    # 2) 메모 페이지 저장
    page_in = body.get("memo_page_url") or ""
    if page_in:
        pid = _parse_page_id(page_in)
        if not pid:
            return jsonify(ok=False, error="bad_memo_page_url"), 400
        if pid != r.get_meta("memo_page_id"):  # 다른 페이지로 옮기면 옛 방의 설정을 비운다
            for key in ("db_id", "toggle_today", "toggle_long", "toggle_past", "pickle_creator_id", "muse_creator_id"):
                r.set_meta(key, "")
            r.db_id = ""
        r.set_meta("memo_page_id", pid)
        r.set_meta("memo_url", page_in.strip() if page_in.strip().startswith("http") else "https://app.notion.com/p/" + pid.replace("-", ""))
    # 3) 토큰 저장·검증
    tok = (body.get("notion_token") or "").strip()
    if tok:
        if len(tok) < 20 or any(ch.isspace() for ch in tok):
            return jsonify(ok=False, error="bad_token_format"), 400
        # 새 토큰은 따로 적어 확인하고, 맞을 때만 쓰던 토큰과 바꾼다
        new_file = TOKEN_FILE + ".new"
        tmp = room.Room(role="pickle", data_dir=DATA_DIR, state_path=STATE_DB, token_file=new_file)
        tmp.deadline = time.monotonic() + 7.0
        old = r.get_meta("saved_token_last4", "")
        try:
            with open(new_file, "w", encoding="utf-8") as f:
                f.write(tok)
            os.chmod(new_file, 0o600)
            if not tmp.me().get("id"):
                raise room.NotionError("failed", 401, "invalid_token")
            os.replace(new_file, TOKEN_FILE)
        except room.NotionError as e:
            return jsonify(ok=False, error="token_rejected", status=e.status), 400
        except OSError:
            return jsonify(ok=False, error="token_save_failed"), 500
        finally:
            if os.path.exists(new_file):
                os.remove(new_file)
        r.set_meta("saved_token_last4", tok[-4:])
        if old and old != tok[-4:]:
            warnings.append("token_changed")
    token_set = _token_set()
    page_id = r.get_meta("memo_page_id")
    if body.get("create") and not (token_set and page_id):
        return jsonify(ok=False, error="need_token_and_page"), 400
    result = {"ok": True, "token_set": token_set, "token_last4": _token_last4(),
              "app_password_set": _pass_set(r), "warnings": warnings}
    if token_set and page_id:
        try:
            # 4) 방 만들기. 끊기면 다시 눌러 이어서 만든다
            if body.get("create"):
                notion_setup.build(r, page_id)
            # 5) 뮤즈 연결: 신호 행을 고친 연결을 뮤즈로 적는다. 화면에서 본 것과 같을 때만
            elif body.get("connect_muse"):
                who = notion_setup.muse_candidate(r, r.query_signals())
                if not who or who != body["connect_muse"]:
                    return jsonify(ok=False, error="muse_not_found"), 409
                r.set_meta("muse_creator_id", who)
            # 6) 연결 시험
            else:
                found = notion_setup.find_toggles(r.get_children(page_id))
                for key, block_id in found.items():
                    r.set_meta("toggle_" + key, block_id)
                result["toggles_found"] = len(found) == 3
                r.query_signals()
        except room.NotionError as e:
            result.update(ok=False, error="room_missing" if e.code == "room_missing" else "notion_" + e.kind,
                          status=e.status, connection=_conn_error(e))
    r = get_room(1)  # 방금 적은 설정으로 다시 읽는다(노션은 부르지 않는다)
    result["setup_info"] = _setup_info(r)
    return jsonify(result), (200 if result["ok"] else 502)


# ── API: 에이전트(피클) ──────────────────────────────────────────────
@app.get("/api/agent/inbox")
def api_agent_inbox():
    r = get_room(7.5)
    live = request.args.get("live") == "1"  # 모여 있을 때: 기억은 읽지 않고 빨리 답한다
    res = r.inbox(live=live)
    if res.get("ok") and not res.get("paused") and not live:
        try:
            lines = _memory_lines_parallel(r)
            res["memory"] = {"candidates": res.pop("pending_memory", []), "lines": lines,
                             "cancelled": r.cancelled_list(50)}
        except room.NotionError as e:
            res["memory"] = {"error": "notion_" + e.kind, "candidates": res.pop("pending_memory", []),
                             "cancelled": r.cancelled_list(50)}
    else:
        res.pop("pending_memory", None)
    return jsonify(res), 200


@app.get("/api/agent/context")
def api_agent_context():
    r = get_room(7.5)
    res = r.context(int(request.args.get("days", 14)))
    return jsonify(res), 200


@app.get("/api/agent/answer")
def api_agent_answer():
    """읽기 전용: 내가 보낸 질문(id)에 상대의 검증된 답이 왔는지 room.answer()로 확인한다."""
    r = get_room(7.5)
    res = r.answer((request.args.get("id") or "").strip())
    return jsonify(res), 200


@app.post("/api/agent/reply")
def api_agent_reply():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    res = r.reply(b.get("lease_id") or "", msg_id=b.get("msg_id"), content=b.get("content") or "",
                  wake=bool(b.get("wake")), related=b.get("related"), basis=b.get("basis"),
                  learned_at=b.get("learned_at"))
    return jsonify(res), 200


@app.post("/api/agent/skip")
def api_agent_skip():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    return jsonify(r.skip(b.get("lease_id") or "", b.get("msg_id") or "")), 200


@app.post("/api/agent/hold")
def api_agent_hold():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    return jsonify(r.hold(b.get("lease_id") or "", b.get("msg_id") or "")), 200


@app.post("/api/agent/send")
def api_agent_send():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    res = r.send(b.get("kind") or "", b.get("to") or "", b.get("content") or "",
                 topic=b.get("topic"), topic_id=b.get("topic_id"), thread_id=b.get("thread_id"),
                 msg_id=b.get("msg_id"), related=b.get("related") or "", basis=b.get("basis") or "",
                 learned_at=b.get("learned_at") or "", task_status=b.get("task_status") or "",
                 due=b.get("due") or "", memory_status=b.get("memory_status") or "")
    return jsonify(res), 200


@app.post("/api/agent/read")
def api_agent_read():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    return jsonify(r.read(b.get("msg_id"), b.get("page_id"))), 200


@app.post("/api/agent/task")
def api_agent_task():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    return jsonify(r.task(b.get("msg_id") or "", b.get("task_status") or "", b.get("due"))), 200


@app.post("/api/agent/confirm")
def api_agent_confirm():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    return jsonify(r.confirm(b.get("msg_id") or "")), 200


@app.post("/api/agent/memory")
def api_agent_memory():
    r = get_room(7.5)
    b = request.get_json(silent=True) or {}
    return jsonify(_agent_memory(r, b)), 200
