#!/usr/bin/env python3
"""
우리 아이 병원 기록 - 단일 파일 서버

- Python 3.10+ 표준 라이브러리만 사용 (pip 설치 불필요 → python:3.12-slim 이미지 그대로 실행)
- 저장소: SQLite (WAL), DATA_DIR/babycare.db
- 자동 백업: 6시간마다 DATA_DIR/backups/babycare-YYYY-MM-DD.db (하루 1개 유지, BACKUP_KEEP_DAYS일 보관)
- 선택적 인증: APP_PASSWORD 설정 시 HTTP Basic 인증 (사용자명 APP_USER, 기본 family)
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
PORT = int(os.environ.get("PORT", "8000"))
APP_USER = os.environ.get("APP_USER", "family")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
BACKUP_KEEP_DAYS = int(os.environ.get("BACKUP_KEEP_DAYS", "30"))
BACKUP_INTERVAL_SEC = int(os.environ.get("BACKUP_INTERVAL_SEC", str(6 * 3600)))
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
# 컨테이너에 tzdata가 없어도 한국 날짜가 맞도록 고정 오프셋 사용 (한국은 서머타임 없음)
LOCAL_TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "9"))))

HOSPITAL_RX = re.compile(r"(병원|의원|소아|이비인후|내과|한의원|클리닉|응급|의료원|치과|피부과|안과)")
PHARMACY_RX = re.compile(r"약국")
AMOUNT_RX = re.compile(r"(?<![\d,])(\d{1,3}(?:,\d{3})+|\d+)\s*원")
MD_RX = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")
TIME_RX = re.compile(r"^\d{1,2}:\d{2}$")


def today() -> date:
    return datetime.now(LOCAL_TZ).date()

STATIC_DIR = Path(__file__).resolve().parent / "static"
DB_PATH = DATA_DIR / "babycare.db"
MAX_BODY = 64 * 1024
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VISIT_KINDS = ("외래", "응급실", "입원")
DEFAULT_SYMPTOMS = ["열", "기침", "콧물", "감기", "구토·설사", "귀 통증", "발진", "기타"]

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}

log = logging.getLogger("babycare")


# ---------------------------------------------------------------- DB
SCHEMA = """
CREATE TABLE IF NOT EXISTS symptom_types (
    id      INTEGER PRIMARY KEY,
    name    TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    sort    INTEGER NOT NULL DEFAULT 0,
    active  INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS episodes (
    id            INTEGER PRIMARY KEY,
    started_on    TEXT NOT NULL,
    recovered_on  TEXT,
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    CHECK (recovered_on IS NULL OR recovered_on >= started_on)
);
CREATE TABLE IF NOT EXISTS episode_symptoms (
    episode_id       INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    symptom_type_id  INTEGER NOT NULL REFERENCES symptom_types(id),
    PRIMARY KEY (episode_id, symptom_type_id)
);
CREATE TABLE IF NOT EXISTS visits (
    id          INTEGER PRIMARY KEY,
    episode_id  INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    visited_on  TEXT    NOT NULL,
    hospital    TEXT    NOT NULL,
    kind        TEXT    NOT NULL DEFAULT '외래' CHECK (kind IN ('외래','응급실','입원')),
    diagnosis   TEXT    NOT NULL DEFAULT '',
    cost        INTEGER CHECK (cost IS NULL OR cost >= 0),
    note        TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_visits_episode ON visits(episode_id, visited_on);
CREATE INDEX IF NOT EXISTS idx_episodes_started ON episodes(started_on);
CREATE TABLE IF NOT EXISTS payments (
    id          INTEGER PRIMARY KEY,
    received_at TEXT    NOT NULL,
    paid_on     TEXT    NOT NULL,
    merchant    TEXT    NOT NULL DEFAULT '',
    amount      INTEGER NOT NULL CHECK (amount >= 0),
    category    TEXT    NOT NULL CHECK (category IN ('병원','약국')),
    is_cancel   INTEGER NOT NULL DEFAULT 0,
    status      TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','linked','ignored')),
    visit_id    INTEGER REFERENCES visits(id) ON DELETE SET NULL,
    raw_hash    TEXT    NOT NULL UNIQUE,
    raw_text    TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        if conn.execute("SELECT COUNT(*) FROM symptom_types").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO symptom_types(name, sort) VALUES (?, ?)",
                [(n, i) for i, n in enumerate(DEFAULT_SYMPTOMS)],
            )
        conn.commit()
    log.info("DB ready: %s", DB_PATH)


# ---------------------------------------------------------------- backup
def backup_once() -> Path:
    bdir = DATA_DIR / "backups"
    bdir.mkdir(exist_ok=True)
    target = bdir / f"babycare-{today().isoformat()}.db"
    tmp = target.with_suffix(".tmp")
    with closing(connect()) as src, closing(sqlite3.connect(tmp)) as dst:
        src.backup(dst)
    os.replace(tmp, target)
    cutoff = today() - timedelta(days=BACKUP_KEEP_DAYS)
    for f in bdir.glob("babycare-*.db"):
        try:
            d = date.fromisoformat(f.stem.removeprefix("babycare-"))
        except ValueError:
            continue
        if d < cutoff:
            f.unlink(missing_ok=True)
    return target


def backup_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            log.info("backup written: %s", backup_once())
        except Exception:
            log.exception("backup failed")
        stop.wait(BACKUP_INTERVAL_SEC)


# ---------------------------------------------------------------- validation
class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def v_date(val, label, required=True):
    if val is None or val == "":
        if required:
            raise ApiError(400, f"{label}: 필수 항목이에요")
        return None
    if not isinstance(val, str) or not DATE_RE.match(val):
        raise ApiError(400, f"{label}: 날짜 형식이 올바르지 않아요")
    try:
        date.fromisoformat(val)
    except ValueError:
        raise ApiError(400, f"{label}: 없는 날짜예요") from None
    return val


def v_text(val, label, max_len, required=False):
    if val is None:
        val = ""
    if not isinstance(val, str):
        raise ApiError(400, f"{label}: 글자로 입력하세요")
    val = val.strip()
    if required and not val:
        raise ApiError(400, f"{label}: 필수 항목이에요")
    if len(val) > max_len:
        raise ApiError(400, f"{label}: {max_len}자 이하로 입력하세요")
    return val


def v_cost(val):
    if val is None or val == "":
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        raise ApiError(400, "본인부담금: 숫자로 입력하세요")
    try:
        n = int(str(val).replace(",", "").strip())
    except ValueError:
        raise ApiError(400, "본인부담금: 숫자로 입력하세요") from None
    if n < 0 or n > 100_000_000:
        raise ApiError(400, "본인부담금: 범위를 벗어났어요")
    return n


def v_symptom_ids(conn, val):
    if not isinstance(val, list) or not val:
        raise ApiError(400, "증상을 하나 이상 고르세요")
    ids = []
    for x in val:
        if isinstance(x, bool) or not isinstance(x, int):
            raise ApiError(400, "증상 값이 올바르지 않아요")
        ids.append(x)
    ids = sorted(set(ids))
    found = {r[0] for r in conn.execute(
        f"SELECT id FROM symptom_types WHERE id IN ({','.join('?' * len(ids))})", ids)}
    if found != set(ids):
        raise ApiError(400, "없는 증상이 포함돼 있어요")
    return ids


def get_episode(conn, eid):
    row = conn.execute("SELECT * FROM episodes WHERE id = ?", (eid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 기록을 찾을 수 없어요")
    return row


# ---------------------------------------------------------------- handlers
def h_state(conn, body):
    symptoms = [dict(r) for r in conn.execute(
        "SELECT id, name, sort, active FROM symptom_types ORDER BY sort, id")]
    eps = {}
    for r in conn.execute(
            "SELECT id, started_on, recovered_on, note FROM episodes ORDER BY started_on DESC, id DESC"):
        eps[r["id"]] = {**dict(r), "symptom_ids": [], "visits": []}
    for r in conn.execute("SELECT episode_id, symptom_type_id FROM episode_symptoms ORDER BY symptom_type_id"):
        if r[0] in eps:
            eps[r[0]]["symptom_ids"].append(r[1])
    for r in conn.execute(
            "SELECT id, episode_id, visited_on, hospital, kind, diagnosis, cost, note "
            "FROM visits ORDER BY visited_on, id"):
        if r["episode_id"] in eps:
            eps[r["episode_id"]]["visits"].append(dict(r))
    hospitals = [r[0] for r in conn.execute(
        "SELECT hospital FROM visits GROUP BY hospital "
        "ORDER BY MAX(visited_on) DESC, MAX(id) DESC LIMIT 30")]
    pending = [dict(r) for r in conn.execute(
        "SELECT id, received_at, paid_on, merchant, amount, category, is_cancel, raw_text "
        "FROM payments WHERE status = 'pending' ORDER BY paid_on DESC, id DESC")]
    return 200, {"symptoms": symptoms, "episodes": list(eps.values()), "hospitals": hospitals,
                 "pending_payments": pending, "server_today": today().isoformat(),
                 "ingest_enabled": bool(INGEST_TOKEN)}


def h_symptom_create(conn, body):
    name = v_text(body.get("name"), "증상 이름", 20, required=True)
    row = conn.execute("SELECT * FROM symptom_types WHERE name = ?", (name,)).fetchone()
    if row:
        if not row["active"]:
            conn.execute("UPDATE symptom_types SET active = 1 WHERE id = ?", (row["id"],))
        return 200, {"id": row["id"], "name": row["name"], "active": 1}
    sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM symptom_types").fetchone()[0]
    cur = conn.execute("INSERT INTO symptom_types(name, sort) VALUES (?, ?)", (name, sort))
    return 201, {"id": cur.lastrowid, "name": name, "active": 1}


def h_symptom_update(conn, body, sid):
    row = conn.execute("SELECT * FROM symptom_types WHERE id = ?", (sid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 증상을 찾을 수 없어요")
    name = v_text(body["name"], "증상 이름", 20, required=True) if "name" in body else row["name"]
    active = row["active"]
    if "active" in body:
        if not isinstance(body["active"], bool):
            raise ApiError(400, "active 값이 올바르지 않아요")
        active = 1 if body["active"] else 0
    try:
        conn.execute("UPDATE symptom_types SET name = ?, active = ? WHERE id = ?", (name, active, sid))
    except sqlite3.IntegrityError:
        raise ApiError(409, "같은 이름의 증상이 이미 있어요") from None
    return 200, {"id": sid, "name": name, "active": active}


def _set_symptoms(conn, eid, ids):
    conn.execute("DELETE FROM episode_symptoms WHERE episode_id = ?", (eid,))
    conn.executemany("INSERT INTO episode_symptoms(episode_id, symptom_type_id) VALUES (?, ?)",
                     [(eid, s) for s in ids])


def h_episode_create(conn, body):
    started = v_date(body.get("started_on"), "첫 증상 날짜")
    recovered = v_date(body.get("recovered_on"), "회복일", required=False)
    if recovered and recovered < started:
        raise ApiError(400, "회복일이 첫 증상 날짜보다 빨라요")
    note = v_text(body.get("note"), "메모", 500)
    ids = v_symptom_ids(conn, body.get("symptom_ids"))
    cur = conn.execute("INSERT INTO episodes(started_on, recovered_on, note) VALUES (?, ?, ?)",
                       (started, recovered, note))
    _set_symptoms(conn, cur.lastrowid, ids)
    return 201, {"id": cur.lastrowid}


def h_episode_update(conn, body, eid):
    ep = get_episode(conn, eid)
    started = v_date(body["started_on"], "첫 증상 날짜") if "started_on" in body else ep["started_on"]
    recovered = (v_date(body["recovered_on"], "회복일", required=False)
                 if "recovered_on" in body else ep["recovered_on"])
    if recovered and recovered < started:
        raise ApiError(400, "회복일이 첫 증상 날짜보다 빨라요")
    first = conn.execute("SELECT MIN(visited_on) FROM visits WHERE episode_id = ?", (eid,)).fetchone()[0]
    if first and first < started:
        raise ApiError(400, f"{first}에 방문 기록이 있어요. 첫 증상 날짜는 그 이전이어야 해요")
    note = v_text(body["note"], "메모", 500) if "note" in body else ep["note"]
    conn.execute("UPDATE episodes SET started_on = ?, recovered_on = ?, note = ? WHERE id = ?",
                 (started, recovered, note, eid))
    if "symptom_ids" in body:
        _set_symptoms(conn, eid, v_symptom_ids(conn, body["symptom_ids"]))
    return 200, {"id": eid}


def h_episode_delete(conn, body, eid):
    get_episode(conn, eid)
    conn.execute("DELETE FROM episodes WHERE id = ?", (eid,))
    return 200, {"deleted": eid}


def _visit_fields(conn, body, current=None):
    cur = dict(current) if current else {}
    def pick(key):
        return body[key] if key in body else cur.get(key)
    eid = pick("episode_id")
    if isinstance(eid, bool) or not isinstance(eid, int):
        raise ApiError(400, "어떤 아픔에 대한 방문인지 고르세요")
    ep = get_episode(conn, eid)
    visited = v_date(pick("visited_on"), "방문 날짜")
    if visited < ep["started_on"]:
        raise ApiError(400, f"방문 날짜가 첫 증상 날짜({ep['started_on']})보다 빨라요")
    kind = pick("kind") or "외래"
    if kind not in VISIT_KINDS:
        raise ApiError(400, "구분 값이 올바르지 않아요")
    return {
        "episode_id": eid,
        "visited_on": visited,
        "hospital": v_text(pick("hospital"), "병원", 50, required=True),
        "kind": kind,
        "diagnosis": v_text(pick("diagnosis"), "진단", 100),
        "cost": v_cost(pick("cost")),
        "note": v_text(pick("note"), "메모", 500),
    }


def h_visit_create(conn, body):
    f = _visit_fields(conn, body)
    cur = conn.execute(
        "INSERT INTO visits(episode_id, visited_on, hospital, kind, diagnosis, cost, note) "
        "VALUES (:episode_id, :visited_on, :hospital, :kind, :diagnosis, :cost, :note)", f)
    n = conn.execute("SELECT COUNT(*) FROM visits WHERE episode_id = ?", (f["episode_id"],)).fetchone()[0]
    return 201, {"id": cur.lastrowid, "episode_visit_count": n}


def h_visit_update(conn, body, vid):
    row = conn.execute("SELECT * FROM visits WHERE id = ?", (vid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
    f = _visit_fields(conn, body, row)
    conn.execute(
        "UPDATE visits SET episode_id=:episode_id, visited_on=:visited_on, hospital=:hospital, "
        "kind=:kind, diagnosis=:diagnosis, cost=:cost, note=:note WHERE id=:id", {**f, "id": vid})
    return 200, {"id": vid}


def h_visit_delete(conn, body, vid):
    # 이 방문에 붙어 있던 결제 알림은 다시 '확인 필요'로 돌려놓는다
    conn.execute("UPDATE payments SET status = 'pending', visit_id = NULL WHERE visit_id = ?", (vid,))
    if conn.execute("DELETE FROM visits WHERE id = ?", (vid,)).rowcount == 0:
        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
    return 200, {"deleted": vid}


# ---------------------------------------------------------------- payment ingest
def _norm(s: str) -> str:
    return re.sub(r"[\s()\[\]·.\-_*]", "", s or "")


def parse_payment(text: str, ref: date):
    """카드 승인 문자에서 금액/날짜/가맹점/분류를 추출. 의료 결제가 아니면 category=None."""
    m = AMOUNT_RX.search(text)
    if not m:
        return None
    amount = int(m.group(1).replace(",", ""))

    paid_on = ref
    dm = MD_RX.search(text)
    if dm:
        mo, dy = int(dm.group(1)), int(dm.group(2))
        try:
            cand = date(ref.year, mo, dy)
            if cand > ref + timedelta(days=1):  # 1월에 받은 12월 결제
                cand = date(ref.year - 1, mo, dy)
            paid_on = cand
        except ValueError:
            pass

    tokens = [t.strip("[]()<>,") for t in re.split(r"\s+", text) if t.strip()]
    merchant, category = "", None
    for t in tokens:
        if "카드" in t or "원" in t and AMOUNT_RX.search(t):
            continue
        if PHARMACY_RX.search(t):
            merchant, category = t, "약국"
            break
        if HOSPITAL_RX.search(t):
            merchant, category = t, "병원"
            break
    if not merchant:  # 분류 불가 시 시간 다음 토큰을 가맹점으로 추정 (확인 필요용)
        for i, t in enumerate(tokens):
            if TIME_RX.match(t) and i + 1 < len(tokens):
                merchant = tokens[i + 1]
                break
    return {"amount": amount, "paid_on": paid_on.isoformat(), "merchant": merchant[:50],
            "category": category, "is_cancel": 1 if "취소" in text else 0}


def _apply_payment_to_visit(conn, pid, vid, amount, is_cancel):
    delta = -amount if is_cancel else amount
    conn.execute("UPDATE visits SET cost = MAX(COALESCE(cost, 0) + ?, 0) WHERE id = ?", (delta, vid))
    conn.execute("UPDATE payments SET status = 'linked', visit_id = ? WHERE id = ?", (vid, pid))


def _episode_label(conn, eid):
    names = [r[0] for r in conn.execute(
        "SELECT s.name FROM episode_symptoms es JOIN symptom_types s ON s.id = es.symptom_type_id "
        "WHERE es.episode_id = ? ORDER BY s.sort", (eid,))]
    return "·".join(names) or "아픔"


def h_ingest_payment(conn, body):
    text = v_text(body.get("text"), "문자 내용", 2000, required=True)
    p = parse_payment(text, today())
    if p is None or p["category"] is None:
        # 의료 결제가 아닌 문자는 저장하지 않는다 (개인정보 최소화)
        return 200, {"result": "ignored", "message": "병원/약국 결제가 아니라서 무시했어요"}

    raw_hash = hashlib.sha256(_norm(text).encode()).hexdigest()
    if conn.execute("SELECT 1 FROM payments WHERE raw_hash = ?", (raw_hash,)).fetchone():
        return 200, {"result": "duplicate", "message": "이미 받은 결제 알림이에요"}

    cur = conn.execute(
        "INSERT INTO payments(received_at, paid_on, merchant, amount, category, is_cancel, raw_hash, raw_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (datetime.now(LOCAL_TZ).isoformat(timespec="seconds"), p["paid_on"], p["merchant"],
         p["amount"], p["category"], p["is_cancel"], raw_hash, text))
    pid = cur.lastrowid
    won = f"{p['merchant']} {p['amount']:,}원"

    if p["is_cancel"]:
        return 201, {"result": "pending", "payment_id": pid,
                     "message": f"{won} 결제 취소 알림이에요. 앱에서 확인해 주세요"}

    same_day = conn.execute(
        "SELECT id, hospital, episode_id FROM visits WHERE visited_on = ? ORDER BY id DESC",
        (p["paid_on"],)).fetchall()

    target = None
    if same_day:
        nm = _norm(p["merchant"])
        named = [v for v in same_day if nm and (_norm(v["hospital"]) in nm or nm in _norm(v["hospital"]))]
        if p["category"] == "병원":
            if named:
                target = named[0]
            elif len(same_day) == 1:
                target = same_day[0]
        else:  # 약국: 같은 날 마지막 방문에 합산
            target = same_day[0]
    if target:
        _apply_payment_to_visit(conn, pid, target["id"], p["amount"], 0)
        return 201, {"result": "linked", "payment_id": pid, "visit_id": target["id"],
                     "message": f"{won} → {p['paid_on'][5:]} {target['hospital']} 방문 비용에 더했어요"}

    if p["category"] == "병원":
        ongoing = conn.execute(
            "SELECT id, started_on FROM episodes WHERE recovered_on IS NULL AND started_on <= ? "
            "ORDER BY started_on DESC", (p["paid_on"],)).fetchall()
        if len(ongoing) == 1:
            eid = ongoing[0]["id"]
            vcur = conn.execute(
                "INSERT INTO visits(episode_id, visited_on, hospital, kind, cost, note) "
                "VALUES (?, ?, ?, '외래', 0, '카드 결제 알림으로 자동 등록')",
                (eid, p["paid_on"], p["merchant"] or "병원"))
            _apply_payment_to_visit(conn, pid, vcur.lastrowid, p["amount"], 0)
            n = conn.execute("SELECT COUNT(*) FROM visits WHERE episode_id = ?", (eid,)).fetchone()[0]
            return 201, {"result": "visit_created", "payment_id": pid, "visit_id": vcur.lastrowid,
                         "message": f"{won} → '{_episode_label(conn, eid)}' 방문 {n}회째로 기록했어요"}

    return 201, {"result": "pending", "payment_id": pid,
                 "message": f"{won} 어느 아픔인지 앱에서 골라 주세요"}


def _get_pending_payment(conn, pid):
    row = conn.execute("SELECT * FROM payments WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 결제 알림을 찾을 수 없어요")
    if row["status"] != "pending":
        raise ApiError(409, "이미 처리한 결제 알림이에요")
    return row


def h_payment_link(conn, body, pid):
    """body: {visit_id} 기존 방문에 합산 | {episode_id} 해당 아픔에 새 방문으로 등록 | {new_episode_symptom_ids} 새 아픔으로 등록"""
    pay = _get_pending_payment(conn, pid)
    if "visit_id" in body:
        vid = body["visit_id"]
        if isinstance(vid, bool) or not isinstance(vid, int) or not conn.execute(
                "SELECT 1 FROM visits WHERE id = ?", (vid,)).fetchone():
            raise ApiError(400, "방문 기록을 다시 골라 주세요")
        _apply_payment_to_visit(conn, pid, vid, pay["amount"], pay["is_cancel"])
        return 200, {"visit_id": vid}

    if pay["is_cancel"]:
        raise ApiError(400, "취소 알림은 기존 방문에만 반영할 수 있어요")
    if "new_episode_symptom_ids" in body:
        ids = v_symptom_ids(conn, body["new_episode_symptom_ids"])
        eid = conn.execute("INSERT INTO episodes(started_on, note) VALUES (?, '')",
                           (pay["paid_on"],)).lastrowid
        _set_symptoms(conn, eid, ids)
    else:
        eid = body.get("episode_id")
        if isinstance(eid, bool) or not isinstance(eid, int):
            raise ApiError(400, "어느 아픔인지 고르세요")
        ep = get_episode(conn, eid)
        if pay["paid_on"] < ep["started_on"]:
            raise ApiError(400, "결제일이 그 아픔의 첫 증상 날짜보다 빨라요")
    vid = conn.execute(
        "INSERT INTO visits(episode_id, visited_on, hospital, kind, cost, note) "
        "VALUES (?, ?, ?, '외래', 0, '카드 결제 알림으로 등록')",
        (eid, pay["paid_on"], pay["merchant"] or "병원")).lastrowid
    _apply_payment_to_visit(conn, pid, vid, pay["amount"], 0)
    return 200, {"visit_id": vid, "episode_id": eid}


def h_payment_ignore(conn, body, pid):
    _get_pending_payment(conn, pid)
    conn.execute("UPDATE payments SET status = 'ignored' WHERE id = ?", (pid,))
    return 200, {"ignored": pid}


def export_csv(conn) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["에피소드ID", "증상", "첫증상일", "회복일", "방문일", "병원", "구분", "진단", "본인부담금", "방문메모", "에피소드메모"])
    rows = conn.execute("""
        SELECT e.id, e.started_on, e.recovered_on, e.note AS enote,
               (SELECT GROUP_CONCAT(s.name, '/') FROM episode_symptoms es
                  JOIN symptom_types s ON s.id = es.symptom_type_id WHERE es.episode_id = e.id) AS symptoms,
               v.visited_on, v.hospital, v.kind, v.diagnosis, v.cost, v.note AS vnote
        FROM episodes e LEFT JOIN visits v ON v.episode_id = e.id
        ORDER BY e.started_on, v.visited_on, v.id""")
    for r in rows:
        w.writerow([r["id"], r["symptoms"] or "", r["started_on"], r["recovered_on"] or "",
                    r["visited_on"] or "", r["hospital"] or "", r["kind"] or "", r["diagnosis"] or "",
                    "" if r["cost"] is None else r["cost"], r["vnote"] or "", r["enote"] or ""])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM: 엑셀 한글 깨짐 방지


ROUTES = [
    ("GET", re.compile(r"^/api/state$"), h_state),
    ("POST", re.compile(r"^/api/symptoms$"), h_symptom_create),
    ("PATCH", re.compile(r"^/api/symptoms/(\d+)$"), h_symptom_update),
    ("POST", re.compile(r"^/api/episodes$"), h_episode_create),
    ("PATCH", re.compile(r"^/api/episodes/(\d+)$"), h_episode_update),
    ("DELETE", re.compile(r"^/api/episodes/(\d+)$"), h_episode_delete),
    ("POST", re.compile(r"^/api/visits$"), h_visit_create),
    ("PATCH", re.compile(r"^/api/visits/(\d+)$"), h_visit_update),
    ("DELETE", re.compile(r"^/api/visits/(\d+)$"), h_visit_delete),
    ("POST", re.compile(r"^/api/ingest/payment$"), h_ingest_payment),
    ("POST", re.compile(r"^/api/payments/(\d+)/link$"), h_payment_link),
    ("POST", re.compile(r"^/api/payments/(\d+)/ignore$"), h_payment_ignore),
]


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "babycare/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _send(self, status, body: bytes, ctype: str, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _authorized(self) -> bool:
        if not APP_PASSWORD:
            return True
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            user, _, pw = base64.b64decode(h[6:], validate=True).decode("utf-8").partition(":")
        except Exception:
            return False
        ok_user = hmac.compare_digest(user.encode(), APP_USER.encode())
        ok_pw = hmac.compare_digest(pw.encode(), APP_PASSWORD.encode())
        return ok_user and ok_pw

    def _read_json(self):
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("application/json"):
            raise ApiError(415, "Content-Type은 application/json이어야 해요")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "Content-Length가 올바르지 않아요") from None
        if length > MAX_BODY:
            raise ApiError(413, "요청이 너무 커요")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "JSON 형식이 올바르지 않아요") from None
        if not isinstance(body, dict):
            raise ApiError(400, "JSON 객체를 보내야 해요")
        return body

    def _dispatch(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            try:
                with closing(connect()) as conn:
                    conn.execute("SELECT 1").fetchone()
                return self._send(200, b"ok", "text/plain")
            except Exception:
                log.exception("health check failed")
                return self._send(503, b"db error", "text/plain")

        if path == "/api/ingest/payment":
            # 단축어 전용: Basic 인증 대신 별도 토큰(Bearer) 사용
            if not INGEST_TOKEN:
                return self._json(503, {"error": "INGEST_TOKEN이 설정되지 않아 결제 알림 받기가 꺼져 있어요"})
            auth = self.headers.get("Authorization", "")
            if not (auth.startswith("Bearer ") and
                    hmac.compare_digest(auth[7:].strip().encode(), INGEST_TOKEN.encode())):
                return self._json(401, {"error": "토큰이 올바르지 않아요"})
            return self._api(path)

        if not self._authorized():
            return self._send(401, "로그인이 필요해요".encode(), "text/plain; charset=utf-8",
                              {"WWW-Authenticate": 'Basic realm="babycare", charset="UTF-8"'})

        if path.startswith("/api/"):
            return self._api(path)

        if self.command not in ("GET", "HEAD"):
            return self._json(405, {"error": "허용되지 않는 요청이에요"})
        entry = STATIC_FILES.get(path)
        if entry is None:
            return self._send(404, b"not found", "text/plain")
        try:
            data = (STATIC_DIR / entry[0]).read_bytes()
        except OSError:
            log.exception("static read failed: %s", entry[0])
            return self._send(500, b"static error", "text/plain")
        self._send(200, data, entry[1])

    def _api(self, path):
        try:
            if path == "/api/export.csv":
                if self.command != "GET":
                    raise ApiError(405, "허용되지 않는 요청이에요")
                with closing(connect()) as conn:
                    data = export_csv(conn)
                fname = f"babycare-{today().isoformat()}.csv"
                return self._send(200, data, "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="{fname}"'})

            match = None
            method_mismatch = False
            for method, rx, fn in ROUTES:
                m = rx.match(path)
                if m:
                    if method == self.command:
                        match = (fn, [int(g) for g in m.groups()])
                        break
                    method_mismatch = True
            if match is None:
                raise ApiError(405 if method_mismatch else 404,
                               "허용되지 않는 요청이에요" if method_mismatch else "없는 주소예요")

            body = self._read_json() if self.command in ("POST", "PATCH") else {}
            fn, args = match
            with closing(connect()) as conn:
                try:
                    status, obj = fn(conn, body, *args)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            self._json(status, obj)
        except ApiError as e:
            self._json(e.status, {"error": e.message})
        except sqlite3.IntegrityError as e:
            log.warning("integrity error: %s", e)
            self._json(409, {"error": "저장할 수 없어요 (데이터 충돌)"})
        except sqlite3.OperationalError:
            log.exception("db operational error")
            self._json(503, {"error": "저장소가 잠시 바빠요. 다시 시도하세요"})
        except Exception:
            log.exception("unhandled error")
            self._json(500, {"error": "서버 오류가 났어요"})

    do_GET = do_HEAD = do_POST = do_PATCH = do_DELETE = _dispatch


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not STATIC_DIR.is_dir():
        log.error("static dir missing: %s", STATIC_DIR)
        sys.exit(1)
    init_db()
    if not APP_PASSWORD:
        log.warning("APP_PASSWORD 미설정: 인증 없이 동작합니다. 외부(인터넷)에 포트를 열지 마세요.")

    stop = threading.Event()
    threading.Thread(target=backup_loop, args=(stop,), daemon=True, name="backup").start()

    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True

    def shutdown(signum, frame):
        log.info("signal %s received, shutting down", signum)
        stop.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log.info("listening on :%d", PORT)
    httpd.serve_forever()
    httpd.server_close()
    log.info("bye")


if __name__ == "__main__":
    main()
