#!/usr/bin/env python3
"""
우리 아이 병원 기록 - 단일 파일 서버

- Python 3.10+ 표준 라이브러리만 사용 (pip 설치 불필요 → python:3.12-slim 이미지 그대로 실행)
- 저장소: SQLite (WAL), DATA_DIR/babycare.db
- 자동 백업: 6시간마다 BACKUP_DIR(기본 DATA_DIR/backups)/babycare-YYYY-MM-DD-HHMM.db (오늘·어제는 전부, 그 전은 하루 1개,
  BACKUP_KEEP_DAYS일 보관) + 사진은 BACKUP_DIR/photos/ 에 증분 복사 (지워진 사진은 photos/deleted/ 로 옮겨 보관)
- 선택적 인증: APP_PASSWORD 설정 시 로그인 페이지(/login) + 세션 쿠키 (사용자명 APP_USER, 기본 family).
  curl 용으로 Authorization: Basic 도 받지만 브라우저 인증 창(WWW-Authenticate)은 절대 보내지 않는다
"""
import base64
import csv
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
PORT = int(os.environ.get("PORT", "8000"))
APP_USER = os.environ.get("APP_USER", "family")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR") or DATA_DIR / "backups").resolve()
def parse_keep_days(raw) -> int:
    """BACKUP_KEEP_DAYS: 1 이상의 정수만 받는다. 아니면 30 으로 두고 경고 (기동은 계속)."""
    try:
        n = int(raw)
        if n >= 1:
            return n
    except (TypeError, ValueError):
        pass
    logging.getLogger("babycare").warning("BACKUP_KEEP_DAYS 값이 올바르지 않아 30일로 둡니다 (1 이상의 정수여야 함)")
    return 30


BACKUP_KEEP_DAYS = parse_keep_days(os.environ.get("BACKUP_KEEP_DAYS", "30"))
BACKUP_INTERVAL_SEC = int(os.environ.get("BACKUP_INTERVAL_SEC", str(6 * 3600)))
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "")
SESSION_DAYS = int(os.environ.get("SESSION_DAYS", "180"))
# 컨테이너에 tzdata가 없어도 한국 날짜가 맞도록 고정 오프셋 사용 (한국은 서머타임 없음)
LOCAL_TZ = timezone(timedelta(hours=float(os.environ.get("TZ_OFFSET_HOURS", "9"))))

HOSPITAL_RX = re.compile(r"(병원|의원|소아|이비인후|내과|한의원|클리닉|응급|의료원|치과|피부과|안과)")
PHARMACY_RX = re.compile(r"약국")
AMOUNT_RX = re.compile(r"(?<![\d,])(\d{1,3}(?:,\d{3})+|\d+)\s*원")
MD_RX = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")
TIME_RX = re.compile(r"^\d{1,2}:\d{2}$")


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def today() -> date:
    return now_local().date()

STATIC_DIR = Path(__file__).resolve().parent / "static"
DB_PATH = DATA_DIR / "babycare.db"
PHOTO_DIR = DATA_DIR / "photos"
MAX_BODY = 64 * 1024
MAX_PHOTO = 10 * 1024 * 1024
PHOTO_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
PHOTO_SEM = threading.BoundedSemaphore(2)  # 사진 업로드/조회 동시 처리 (메모리 128M)
PHOTO_SEM_WAIT = 5
_tl = threading.local()  # 요청 스레드별: 커밋 뒤 지울 파일 / 실패 시 지울 파일
PHOTO_GET_RX = re.compile(r"^/api/photos/(\d+)$")
PHOTO_NAME_RX = re.compile(r"^[0-9a-f]{32}\.(jpg|png|webp)$")
SCHEMA_VERSION = 6
COOKIE = "bh_session"
SESSION_RENEW_SEC = 86400  # 만료 연장·쿠키 재발급은 하루에 한 번만 (요청마다 DB 쓰기 방지)
LOGIN_MAX_FAILS = 5
LOGIN_LOCK_SEC = 300
_fails = {}  # ip -> [실패 횟수, 잠금 해제 시각]. 메모리만 (재시작하면 초기화)
_fails_lock = threading.Lock()
OPEN_STATIC = ("/app.css", "/icon.svg", "/manifest.webmanifest")  # 로그인 화면이 쓰는 것 (비밀 없음)
DEFAULT_SETTINGS = {"warn_days": 5, "warn_visits": 3}
WARN_MESSAGE = "기록상 호전이 없어요. 담당 의사와 상의하거나 다른 병원·다른 방안을 고려해 보세요"
NO_RECORD_MESSAGE = "증상 변화를 기록해 주세요"
STATUS_KO = {"better": "나아짐", "same": "그대로", "worse": "나빠짐"}
EFFECT_KO = {"worked": "들음", "not_worked": "안 들음", "unknown": "모름"}
REASON_KO = {"no_effect": "약 안 들음", "no_improve": "호전 없음", "distance": "거리", "other": "기타"}
STATUSES = ("better", "same", "worse")
SWITCH_REASONS = ("no_effect", "no_improve", "distance", "other")
EFFECTS = ("worked", "not_worked", "unknown")
RX_STATUSES = ("unknown", "taking", "finished", "stopped")
RX_STATUS_KO = {"unknown": "확인 전", "taking": "복용 중", "finished": "다 먹음", "stopped": "중단"}
REQUEST_ID_RX = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
REQUEST_KEEP_SEC = 30 * 86400
OBS_CONDITION = ("good", "fair", "bad")
OBS_INTAKE = ("good", "less", "poor")
OBS_URINE = ("normal", "less")
OBS_KO = {"good": "좋음", "fair": "보통", "bad": "나쁨"}
INTAKE_KO = {"good": "잘 먹음", "less": "조금 먹음", "poor": "거의 못 먹음"}
URINE_KO = {"normal": "소변 평소", "less": "소변 적음"}
OBS_AT_RX = re.compile(r"^(\d{4}-\d{2}-\d{2})T([01]\d|2[0-3]):([0-5]\d)$")
OBS_FUTURE_GRACE_MIN = 10  # 기기와 서버 시계 차이 허용
DEFAULT_HOME_MEDS = ["해열제(아세트아미노펜)", "해열제(이부프로펜)"]  # 처음 한 번 보여 줄 상비약 (설정에서 바꿈)
HOME_MEDS_MAX = 20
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
# v0 스키마(최초 버전). 새 DB도 이걸 만든 뒤 migrate()로 올린다 → 새 DB와 옛 DB가 같은 경로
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


MIGRATE_V1 = [
    """CREATE TABLE children (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        birth_date TEXT,
        color TEXT,
        sort INTEGER NOT NULL DEFAULT 0,
        archived INTEGER NOT NULL DEFAULT 0)""",
    "INSERT INTO children(name, sort) SELECT '아이1', 0 WHERE NOT EXISTS (SELECT 1 FROM children)",
    """CREATE TABLE episodes_new (
        id INTEGER PRIMARY KEY,
        child_id INTEGER NOT NULL REFERENCES children(id),
        started_on TEXT NOT NULL,
        recovered_on TEXT,
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        CHECK (recovered_on IS NULL OR recovered_on >= started_on))""",
    """INSERT INTO episodes_new(id, child_id, started_on, recovered_on, note, created_at)
       SELECT id, (SELECT id FROM children ORDER BY sort, id LIMIT 1), started_on, recovered_on, note, created_at
       FROM episodes""",
    "DROP TABLE episodes",
    "ALTER TABLE episodes_new RENAME TO episodes",
    "CREATE INDEX idx_episodes_started ON episodes(started_on)",
    "CREATE INDEX idx_episodes_child ON episodes(child_id)",
    "ALTER TABLE visits ADD COLUMN symptom_status TEXT CHECK (symptom_status IN ('better','same','worse'))",
    "ALTER TABLE visits ADD COLUMN switch_reason TEXT "
    "CHECK (switch_reason IN ('no_effect','no_improve','distance','other'))",
    "ALTER TABLE visits ADD COLUMN switch_note TEXT NOT NULL DEFAULT ''",
    """CREATE TABLE prescriptions (
        id INTEGER PRIMARY KEY,
        visit_id INTEGER NOT NULL REFERENCES visits(id) ON DELETE CASCADE,
        name TEXT NOT NULL,
        days INTEGER,
        effect TEXT NOT NULL DEFAULT 'unknown' CHECK (effect IN ('worked','not_worked','unknown')))""",
    "CREATE INDEX idx_prescriptions_visit ON prescriptions(visit_id)",
    """CREATE TABLE photos (
        id INTEGER PRIMARY KEY,
        visit_id INTEGER NOT NULL REFERENCES visits(id) ON DELETE CASCADE,
        filename TEXT NOT NULL,
        mime TEXT NOT NULL,
        size INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""",
    "CREATE INDEX idx_photos_visit ON photos(visit_id)",
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "INSERT OR IGNORE INTO settings(key, value) VALUES ('warn_days', '5'), ('warn_visits', '3')",
    """CREATE TABLE payments_new (
        id INTEGER PRIMARY KEY,
        received_at TEXT NOT NULL,
        paid_on TEXT NOT NULL,
        merchant TEXT NOT NULL DEFAULT '',
        amount INTEGER NOT NULL CHECK (amount >= 0),
        category TEXT NOT NULL CHECK (category IN ('병원','약국')),
        is_cancel INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','linked','ignored','not_child')),
        visit_id INTEGER REFERENCES visits(id) ON DELETE SET NULL,
        raw_hash TEXT NOT NULL UNIQUE,
        raw_text TEXT NOT NULL,
        child_id INTEGER REFERENCES children(id))""",
    """INSERT INTO payments_new(id, received_at, paid_on, merchant, amount, category, is_cancel, status,
                              visit_id, raw_hash, raw_text, child_id)
       SELECT p.id, p.received_at, p.paid_on, p.merchant, p.amount, p.category, p.is_cancel, p.status,
              p.visit_id, p.raw_hash, p.raw_text,
              (SELECT e.child_id FROM visits v JOIN episodes e ON e.id = v.episode_id WHERE v.id = p.visit_id)
       FROM payments p""",
    "DROP TABLE payments",
    "ALTER TABLE payments_new RENAME TO payments",
    "CREATE INDEX idx_payments_status ON payments(status)",
]


# 로그인 세션: 토큰 원문은 저장하지 않고 sha256 만 저장 (시각은 epoch 초)
MIGRATE_V2 = [
    """CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        created_at INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        expires_at INTEGER NOT NULL)""",
]


def _add_column(conn, table, col, ddl):
    """이미 있으면 건너뛴다 (중간에 멈췄다 다시 도는 마이그레이션에도 안전)."""
    if col not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _migrate_v3(conn):
    """처방 약: 1회 복용량·하루 횟수·복용 시점·실제 복용 상태(+상태를 정한 날).
    저장 중복 방지: request_id 별로 처음 응답을 보관 (30일 뒤 정리)."""
    _add_column(conn, "prescriptions", "dose", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "prescriptions", "per_day", "INTEGER CHECK (per_day IS NULL OR per_day BETWEEN 1 AND 24)")
    _add_column(conn, "prescriptions", "timing", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "prescriptions", "status", "TEXT NOT NULL DEFAULT 'unknown' "
                "CHECK (status IN ('unknown','taking','finished','stopped'))")
    _add_column(conn, "prescriptions", "status_on", "TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS requests (
        request_id TEXT PRIMARY KEY,
        route TEXT NOT NULL,
        checksum TEXT NOT NULL,
        status INTEGER NOT NULL,
        response TEXT NOT NULL,
        created_at INTEGER NOT NULL)""")


MIGRATE_V3 = [_migrate_v3]


def _migrate_v4(conn):
    """증상별 추적관찰: 생긴 날(added_on, NULL = 처음부터 = 첫 증상일)과 사라진 날(resolved_on, NULL = 계속
    또는 아픔 회복일까지)."""
    _add_column(conn, "episode_symptoms", "added_on", "TEXT")
    _add_column(conn, "episode_symptoms", "resolved_on", "TEXT")


MIGRATE_V4 = [_migrate_v4]


def _migrate_v5(conn):
    """관찰 기록 (모두 선택 항목): 체온, 먹인 약, 전반 상태, 먹는 양, 소변, 메모. 시각은 현지 'YYYY-MM-DDTHH:MM'."""
    conn.execute("""CREATE TABLE IF NOT EXISTS observations (
        id INTEGER PRIMARY KEY,
        episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
        observed_at TEXT NOT NULL,
        temp_c REAL CHECK (temp_c IS NULL OR temp_c BETWEEN 34 AND 43),
        med TEXT NOT NULL DEFAULT '',
        condition TEXT CHECK (condition IN ('good','fair','bad')),
        intake TEXT CHECK (intake IN ('good','less','poor')),
        urine TEXT CHECK (urine IN ('normal','less')),
        note TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_observations_episode ON observations(episode_id, observed_at)")


MIGRATE_V5 = [_migrate_v5]
def _migrate_v6(conn):
    """예약 진료 (추가만, 기존 표는 그대로). 아픔이 지워져도 예약은 남고 episode_id 만 NULL 이 된다."""
    conn.execute("""CREATE TABLE IF NOT EXISTS appointments (
        id INTEGER PRIMARY KEY,
        child_id INTEGER NOT NULL REFERENCES children(id),
        episode_id INTEGER REFERENCES episodes(id) ON DELETE SET NULL,
        on_date TEXT NOT NULL,
        at_time TEXT,
        hospital TEXT NOT NULL DEFAULT '',
        memo TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL DEFAULT (datetime('now')))""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_appointments_child ON appointments(child_id, on_date)")


MIGRATE_V6 = [_migrate_v6]
MIGRATIONS = [MIGRATE_V1, MIGRATE_V2, MIGRATE_V3, MIGRATE_V4, MIGRATE_V5, MIGRATE_V6]  # MIGRATIONS[n] 이 user_version n -> n+1
# 항목은 SQL 문자열 또는 conn 을 받는 함수


def migrate(conn) -> None:
    """PRAGMA user_version 기반 마이그레이션. conn 은 isolation_level=None(자동 커밋) 이어야 한다."""
    cur = conn.execute("PRAGMA user_version").fetchone()[0]
    if cur >= SCHEMA_VERSION:
        return
    if cur == 0:
        conn.executescript(SCHEMA)  # IF NOT EXISTS: v0 테이블 보장 (옛 DB 에서는 변화 없음)
    backup_path = None
    if any(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("episodes", "visits", "payments")):
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        stamp = now_local().strftime("%Y%m%d-%H%M%S")
        backup_path = BACKUP_DIR / f"babycare-premigrate-{stamp}.db"
        backup_to(backup_path)
    # 테이블 재생성 중 FK 가 끊기지 않도록 (SQLite 공식 절차): FK 끄기 → 트랜잭션 → 검사 → 커밋
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA legacy_alter_table = ON")
    try:
        conn.execute("BEGIN")
        try:
            for stmts in MIGRATIONS[cur:]:
                for stmt in stmts:
                    stmt(conn) if callable(stmt) else conn.execute(stmt)
            bad = conn.execute("PRAGMA foreign_key_check").fetchall()
            if bad:
                for r in bad:
                    log.error("foreign_key_check violation: table=%s rowid=%s parent=%s fkid=%s", *tuple(r))
                raise RuntimeError(f"foreign_key_check failed: {len(bad)} rows (위반 행은 로그 참고, "
                                   f"마이그레이션 전 백업: {backup_path or '없음(빈 DB)'})")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.execute("PRAGMA legacy_alter_table = OFF")
        conn.execute("PRAGMA foreign_keys = ON")


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as conn:
        conn.isolation_level = None
        conn.execute("PRAGMA journal_mode = WAL")
        migrate(conn)
        if conn.execute("SELECT COUNT(*) FROM symptom_types").fetchone()[0] == 0:
            conn.executemany(
                "INSERT INTO symptom_types(name, sort) VALUES (?, ?)",
                [(n, i) for i, n in enumerate(DEFAULT_SYMPTOMS)],
            )
    if PHOTO_DIR.is_dir():
        for t in PHOTO_DIR.glob("*.tmp"):
            t.unlink(missing_ok=True)
    log.info("DB ready: %s", DB_PATH)


# ---------------------------------------------------------------- backup
def backup_to(target: Path) -> None:
    tmp = target.with_suffix(".tmp")
    with closing(connect()) as src, closing(sqlite3.connect(tmp)) as dst:
        src.backup(dst)
    os.replace(tmp, target)


BACKUP_DB_RX = re.compile(r"^babycare-(\d{4}-\d{2}-\d{2})(?:-(\d{4}))?\.db$")  # 지우는 대상은 이 두 형식뿐


def backup_once() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"babycare-{now_local():%Y-%m-%d-%H%M}.db"
    backup_to(target)
    prune_db_backups()
    return target


def prune_db_backups() -> None:
    """오늘·어제는 전부, 그 전 날짜는 그날 마지막 1개, BACKUP_KEEP_DAYS 보다 오래된 날짜는 삭제.
    BACKUP_DB_RX 에 안 맞는 파일(premigrate, .tmp 등)은 건드리지 않는다. 시각 없는 옛 형식은 그날 가장 이른 파일로 본다."""
    t = today()
    by_day = {}
    for f in BACKUP_DIR.iterdir():
        m = BACKUP_DB_RX.match(f.name)
        if not m:
            continue
        try:
            d = date.fromisoformat(m[1])
        except ValueError:
            continue
        by_day.setdefault(d, []).append((m[2] or "0000", f))
    for d, files in by_day.items():
        if d < t - timedelta(days=BACKUP_KEEP_DAYS):
            drop = files
        elif d < t - timedelta(days=1):
            drop = sorted(files, key=lambda x: (x[0], x[1].name))[:-1]
        else:
            continue
        for _, f in drop:
            f.unlink(missing_ok=True)


def backup_photos() -> None:
    """DATA_DIR/photos → BACKUP_DIR/photos 증분 복사. 원본에서 사라진 사진은 deleted/ 로 옮겨 KEEP_DAYS 보관.
    사진은 무작위 이름으로 한 번 쓰고 수정하지 않으므로(h_photo_upload) 이름이 있으면 복사를 건너뛴다."""
    if not PHOTO_DIR.is_dir():
        return  # 원본이 없으면(마운트 문제 등) 아무것도 옮기지 않는다
    dst = BACKUP_DIR / "photos"
    gone = dst / "deleted"
    gone.mkdir(parents=True, exist_ok=True)
    live = {p.name for p in PHOTO_DIR.iterdir() if PHOTO_NAME_RX.match(p.name)}
    failed = 0
    for n in sorted(live):
        if (dst / n).exists():
            continue
        tmp = dst / (n + ".tmp")
        try:
            shutil.copy2(PHOTO_DIR / n, tmp)
            os.replace(tmp, dst / n)
        except OSError:
            tmp.unlink(missing_ok=True)
            failed += 1
            log.warning("photo backup copy failed: %s", n)
    try:  # DB 에 아직 있는 사진은 원본이 안 보여도 옮기지 않는다 (폴더가 비었거나 마운트가 잘못된 경우 대비)
        with closing(sqlite3.connect(DB_PATH.as_uri() + "?mode=ro", uri=True, timeout=10)) as c:
            referenced = {r[0] for r in c.execute("SELECT filename FROM photos")}
    except sqlite3.Error:
        referenced = None
        log.warning("photo backup: DB 조회 실패 - 이번 회차는 deleted/ 이동을 건너뜁니다")
    if referenced is not None:
        for p in dst.iterdir():
            if PHOTO_NAME_RX.match(p.name) and p.name not in live and p.name not in referenced:
                os.replace(p, gone / p.name)
                os.utime(gone / p.name)  # 보관 기간은 옮긴 시각부터 센다
    cutoff = time.time() - BACKUP_KEEP_DAYS * 86400
    for p in gone.iterdir():
        if PHOTO_NAME_RX.match(p.name) and p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)
    if failed:
        raise OSError(f"{failed} photo(s) failed to copy")


def backup_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            log.info("backup written: %s", backup_once())
        except Exception:
            log.exception("backup failed")
        try:
            backup_photos()
        except Exception:
            log.exception("photo backup failed")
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


def _md(d):
    return f"{int(d[5:7])}/{int(d[8:10])}"


def get_episode(conn, eid):
    row = conn.execute("SELECT * FROM episodes WHERE id = ?", (eid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 기록을 찾을 수 없어요")
    return row


# ---------------------------------------------------------------- pure logic
def get_settings(conn):
    out = dict(DEFAULT_SETTINGS)
    for k, v in conn.execute("SELECT key, value FROM settings"):
        if k in out:
            try:
                out[k] = int(v)
            except ValueError:
                pass
    return out


def days_sick(started_on, recovered_on, today_d):
    """첫 증상일부터 회복일(없으면 오늘)까지, 양끝 포함한 일수 (화면의 '며칠째'와 같은 기준)."""
    end = date.fromisoformat(recovered_on) if recovered_on else today_d
    return max((end - date.fromisoformat(started_on)).days + 1, 1)


def improvement_status(ep, visits, today_d, warn_days, warn_visits):
    """호전 확인 안내 상태 (의학적 판단이 아니라 기록 기준의 안내). 한 아이의 에피소드/방문만 받는다.

    None         — 안내 없음 (회복함 / 아직 기준 미달 / 가장 최근 증상 변화가 'better')
    "no_record"  — 진행 중이고 기준(warn_days 일 이상 또는 warn_visits 회 이상)을 넘었는데
                   증상 변화(symptom_status)가 기록된 방문이 하나도 없다 → 기록을 권하는 부드러운 안내만
    "no_improve" — 위와 같고 기록은 있는데 가장 최근 기록이 'better' 가 아니다 → 호전 안내
    """
    if ep["recovered_on"]:
        return None
    if not (days_sick(ep["started_on"], None, today_d) >= warn_days or len(visits) >= warn_visits):
        return None
    rec = [v for v in sorted(visits, key=lambda v: (v["visited_on"], v["id"])) if v.get("symptom_status")]
    if not rec:
        return "no_record"
    return "no_improve" if rec[-1]["symptom_status"] != "better" else None


def improvement_warning(ep, visits, today_d, warn_days, warn_visits):
    """호전 안내(WARN_MESSAGE)를 띄울지. 증상 변화 기록이 있고 최근 기록이 'better' 가 아닐 때만 True."""
    return improvement_status(ep, visits, today_d, warn_days, warn_visits) == "no_improve"


def hospital_flow(visits):
    """병원을 처음 간 순서대로 [{hospital, visits(그 병원 방문 수), switch_reason}].
    switch_reason 은 그 병원 첫 방문에 적은 '옮긴 이유' (첫 병원은 보통 None)."""
    flow = {}
    for v in sorted(visits, key=lambda v: (v["visited_on"], v["id"])):
        f = flow.setdefault(v["hospital"], {"hospital": v["hospital"], "visits": 0,
                                            "switch_reason": v.get("switch_reason")})
        f["visits"] += 1
    return list(flow.values())


def similar_episodes(eps, child_id, symptom_ids, exclude_id=None, child_names=None, limit=5):
    """증상이 하나라도 겹치는 지난(또는 진행 중) 에피소드. eps 는 load_episodes() 결과.
    겹친 증상 수 내림차순 → started_on 내림차순. 같은 아이/다른 아이로 나누고 각각 최대 limit 개."""
    want = set(symptom_ids)
    cands = []
    for e in eps:
        ov = len(want & set(e["symptom_ids"]))
        if ov and e["id"] != exclude_id:
            cands.append((ov, e))
    cands.sort(key=lambda t: (t[0], t[1]["started_on"], t[1]["id"]), reverse=True)
    out = {"same_child": [], "other_children": []}
    for ov, e in cands:
        group = out["same_child" if e["child_id"] == child_id else "other_children"]
        if len(group) >= limit:
            continue
        rx = e["prescriptions"]
        group.append({
            "episode_id": e["id"], "child_id": e["child_id"],
            "child_name": (child_names or {}).get(e["child_id"], ""),
            "started_on": e["started_on"], "recovered_on": e["recovered_on"], "ongoing": e["ongoing"],
            "overlap": ov, "symptom_ids": e["symptom_ids"], "days_sick": e["days_sick"],
            "visit_count": e["visit_count"], "hospital_flow": e["hospital_flow"],
            "worked": list(dict.fromkeys(p["name"] for p in rx if p["effect"] == "worked")),
            "not_worked": list(dict.fromkeys(p["name"] for p in rx if p["effect"] == "not_worked")),
        })
    return out


def _gaps(eps):
    """회복 → 다음 발병 간격. eps 를 첫 증상일 순으로 보며, 앞서 회복한 에피소드들의
    가장 늦은 회복일(긴 기록 안에 짧은 기록이 겹쳐도 긴 쪽 기준)부터 다음 발병일까지를 잰다.
    한 회복일은 간격을 한 번만 만든다(이미 쓴 회복일 뒤에 또 시작한 에피소드는 제외).
    더 늦은 회복일이 나와 기준이 바뀌면 다시 쓸 수 있다.
    진행 중(회복 전) 에피소드는 간격을 막지도 만들어 내지도 않는다(회복일 기준에서 무시).
    다음 발병일 <= 가장 늦은 회복일(같은 날·겹침)이면 뺀다.
    [{"days", "from"(가장 늦은 회복일), "to"(다음 발병일)}] 를 발병일 순으로."""
    out = []
    latest = None
    used = False
    for b in sorted(eps, key=lambda e: (e["started_on"], e["id"])):
        if latest and not used and b["started_on"] > latest:
            days = (date.fromisoformat(b["started_on"]) - date.fromisoformat(latest)).days
            out.append({"days": days, "from": latest, "to": b["started_on"]})
            used = True
        if b["recovered_on"] and (not latest or b["recovered_on"] > latest):
            latest = b["recovered_on"]
            used = False
    return out


def child_summary(eps, symptom_names):
    """한 아이의 에피소드(eps)만으로 계산한 요약. 다른 아이 데이터는 들어오지 않는다.
    평균(avg_visits, avg_days_sick, 증상별 avg_visits)은 모두 회복한(끝난) 에피소드만으로 계산한다."""
    done = [e for e in eps if not e["ongoing"]]
    by = {}
    for e in eps:
        for sid in e["symptom_ids"]:
            by.setdefault(sid, []).append(e)
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else None
    gaps = _gaps(eps)
    monthly = {}
    for e in eps:
        for v in e["visits"]:
            monthly[v["visited_on"][:7]] = monthly.get(v["visited_on"][:7], 0) + 1

    def sym_row(sid, arr):
        g = _gaps(arr)
        spans = [sy for e in arr for sy in e.get("symptoms", []) if sy["id"] == sid and not sy.get("ongoing", True)]
        return {"symptom_id": sid, "name": symptom_names.get(sid, "?"), "episodes": len(arr),
                "finished": sum(1 for e in arr if not e["ongoing"]),
                "avg_visits": avg([e["visit_count"] for e in arr if not e["ongoing"]]),
                "avg_gap_days": avg([x["days"] for x in g]), "gap_count": len(g),
                # 증상 자체가 이어진 일수 (끝난 증상만: 사라진 날 또는 아픔 회복일까지)
                "avg_symptom_days": avg([sy["days"] for sy in spans]), "symptom_count": len(spans),
                # 아픔 도중에 새로 생긴 횟수 (처음부터 있던 경우 제외)
                "added_later": sum(1 for e in arr for sy in e.get("symptoms", []) if sy["id"] == sid and sy["added_on"])}
    return {
        "episode_count": len(eps),
        "ongoing_count": len(eps) - len(done),
        "visit_count": sum(e["visit_count"] for e in eps),
        "total_cost": sum(v["cost"] or 0 for e in eps for v in e["visits"]),
        "avg_visits": avg([e["visit_count"] for e in done]),
        "avg_days_sick": avg([e["days_sick"] for e in done]),
        "by_symptom": sorted((sym_row(sid, arr) for sid, arr in by.items()), key=lambda r: -r["episodes"]),
        "recurrence": {"last": gaps[-1] if gaps else None, "avg_days": avg([g["days"] for g in gaps]),
                       "count": len(gaps)},
        "monthly_visits": [{"month": m, "count": n} for m, n in sorted(monthly.items())],
    }


def symptom_span(ep, sy, today_d):
    """증상 하나의 추적 값을 채운다: from(시작일), to(끝난 날 또는 None), days(양끝 포함), ongoing, start_day(아픔 N일째에 생김).
    끝난 날 = 사라진 날 → 없으면 아픔 회복일 → 둘 다 없으면 진행 중(오늘까지 셈)."""
    start = sy["added_on"] or ep["started_on"]
    end = sy["resolved_on"] or ep["recovered_on"]
    sy["from"], sy["to"], sy["ongoing"] = start, end, end is None
    last = date.fromisoformat(end) if end else today_d
    sy["days"] = max((last - date.fromisoformat(start)).days + 1, 1)
    sy["start_day"] = (date.fromisoformat(start) - date.fromisoformat(ep["started_on"])).days + 1
    return sy


def observation_summary(obs):
    """관찰 기록 요약 (판단 없이 숫자만): 최고/마지막 체온, 날짜별 최고 체온, 마지막으로 먹인 약."""
    temps = [o for o in obs if o["temp_c"] is not None]
    daily = {}
    for o in temps:
        d = o["observed_at"][:10]
        daily[d] = max(daily.get(d, o["temp_c"]), o["temp_c"])
    meds = [o for o in obs if o["med"]]
    last_by = {}
    for o in meds:  # 약마다 마지막으로 먹인 시각 (쉼표로 여러 개 적은 경우 각각)
        for part in (x.strip() for x in o["med"].split(",")):
            if part:
                last_by[part.replace(" ", "")] = {"med": part, "at": o["observed_at"]}
    top = max(temps, key=lambda o: (o["temp_c"], o["observed_at"])) if temps else None
    return {
        "count": len(obs),
        "temp_max": {"value": top["temp_c"], "at": top["observed_at"]} if top else None,
        "temp_last": {"value": temps[-1]["temp_c"], "at": temps[-1]["observed_at"]} if temps else None,
        "daily_max": [{"date": d, "max": daily[d]} for d in sorted(daily)],
        "last_med": {"med": meds[-1]["med"], "at": meds[-1]["observed_at"]} if meds else None,
        "last_meds": sorted(last_by.values(), key=lambda x: x["at"], reverse=True)[:4],
    }


def compare_previous(eps):
    """한 아이의 에피소드마다 '이전 아픔과 비교' 값을 붙인다 (ep["compare"]). 다른 아이는 섞지 않는다.

    기준은 통계의 재발 간격(_gaps)과 같다: 이번 기록보다 먼저 시작한 기록 중 **가장 늦은 회복일**.
    status  first        — 먼저 시작한 기록이 없음
            prev_ongoing — 먼저 시작한 기록이 모두 아직 회복 전 → 간격을 만들지 않음
            overlap      — 이번 첫 증상일 <= 가장 늦은 회복일 (같은 날 포함) → 간격을 만들지 않음
            ok           — gap_days = 이번 첫 증상일 - 가장 늦은 회복일
    prev 는 그 회복일을 가진 기록의 요약 (회복일이 같으면 나중에 시작한 기록)."""
    ordered = sorted(eps, key=lambda e: (e["started_on"], e["id"]))
    prev = None
    for i, e in enumerate(ordered):
        if i == 0:
            cmp = {"status": "first"}
        elif prev is None:
            cmp = {"status": "prev_ongoing"}
        else:
            summary = {k: prev[k] for k in ("id", "started_on", "recovered_on", "days_sick", "visit_count",
                                            "symptom_ids")}
            if e["started_on"] <= prev["recovered_on"]:
                cmp = {"status": "overlap", "prev": summary}
            else:
                cmp = {"status": "ok", "prev": summary, "gap_from": prev["recovered_on"], "gap_to": e["started_on"],
                       "gap_days": (date.fromisoformat(e["started_on"])
                                    - date.fromisoformat(prev["recovered_on"])).days}
        e["compare"] = cmp
        if e["recovered_on"] and (prev is None or e["recovered_on"] >= prev["recovered_on"]):
            prev = e
    return eps


def medication_summary(eps, today_d):
    """한 아이의 약 현황. taking: 보호자가 '복용 중'으로 정한 약.
    to_check: 아직 '확인 전'인데 처방 일수 안에 있는 약 (방문일 + 일수 - 1 >= 오늘).
    일수가 없는 약은 끝나는 날을 추정하지 않으므로 to_check 에 넣지 않는다."""
    t = today_d.isoformat()
    taking, to_check = [], []
    for e in eps:
        for v in e["visits"]:
            for p in v["prescriptions"]:
                end_on = ((date.fromisoformat(v["visited_on"]) + timedelta(days=p["days"] - 1)).isoformat()
                          if p["days"] else None)
                item = {**p, "visit_id": v["id"], "episode_id": e["id"], "visited_on": v["visited_on"],
                        "hospital": v["hospital"], "end_on": end_on,
                        "day_n": (today_d - date.fromisoformat(v["visited_on"])).days + 1}
                if p["status"] == "taking":
                    taking.append(item)
                elif p["status"] == "unknown" and end_on and v["visited_on"] <= t <= end_on:
                    to_check.append(item)
    key = lambda x: (x["visited_on"], x["id"])
    return {"taking": sorted(taking, key=key, reverse=True), "to_check": sorted(to_check, key=key, reverse=True)}


def load_episodes(conn, today_d, settings):
    """모든 에피소드를 방문·처방·사진 id 와 계산값(days_sick 등)까지 채워 최신순으로 돌려준다."""
    eps = {}
    for r in conn.execute("SELECT id, child_id, started_on, recovered_on, note FROM episodes"):
        eps[r["id"]] = {**dict(r), "symptom_ids": [], "visits": []}
    for ep in eps.values():
        ep["symptoms"] = []  # [{id, added_on}] added_on 이 None 이면 처음부터 있던 증상
    for r in conn.execute("SELECT episode_id, symptom_type_id, added_on, resolved_on FROM episode_symptoms "
                          "ORDER BY added_on IS NOT NULL, added_on, symptom_type_id"):
        if r[0] in eps:
            eps[r[0]]["symptom_ids"].append(r[1])
            eps[r[0]]["symptoms"].append({"id": r[1], "added_on": r[2], "resolved_on": r[3]})
    vis = {}
    for r in conn.execute(
            "SELECT id, episode_id, visited_on, hospital, kind, diagnosis, cost, note, "
            "symptom_status, switch_reason, switch_note FROM visits ORDER BY visited_on, id"):
        v = {**dict(r), "prescriptions": [], "photo_ids": []}
        vis[v["id"]] = v
        eps[v["episode_id"]]["visits"].append(v)
    for r in conn.execute(f"SELECT id, visit_id, {', '.join(RX_COLS)} FROM prescriptions ORDER BY id"):
        vis[r["visit_id"]]["prescriptions"].append({k: r[k] for k in ("id", *RX_COLS)})
    for r in conn.execute("SELECT id, visit_id FROM photos ORDER BY id"):
        vis[r["visit_id"]]["photo_ids"].append(r["id"])
    for ep in eps.values():
        ep["observations"] = []
    for r in conn.execute("SELECT id, episode_id, observed_at, temp_c, med, condition, intake, urine, note "
                          "FROM observations ORDER BY observed_at, id"):
        if r["episode_id"] in eps:
            eps[r["episode_id"]]["observations"].append(dict(r))
    for ep in eps.values():
        vs = ep["visits"]
        ep["ongoing"] = ep["recovered_on"] is None
        ep["days_sick"] = days_sick(ep["started_on"], ep["recovered_on"], today_d)
        for sy in ep["symptoms"]:
            symptom_span(ep, sy, today_d)
        ep["visit_count"] = len(vs)
        ep["hospital_flow"] = hospital_flow(vs)
        ep["warning_status"] = improvement_status(ep, vs, today_d, settings["warn_days"], settings["warn_visits"])
        ep["warning"] = ep["warning_status"] == "no_improve"
        ep["warning_message"] = {"no_improve": WARN_MESSAGE, "no_record": NO_RECORD_MESSAGE}.get(ep["warning_status"])
        ep["prescriptions"] = [{**p, "visit_id": v["id"]} for v in vs for p in v["prescriptions"]]
        ep["photo_ids"] = [i for v in vs for i in v["photo_ids"]]
        ep["obs_summary"] = observation_summary(ep["observations"])
    return sorted(eps.values(), key=lambda e: (e["started_on"], e["id"]), reverse=True)


def _children(conn):
    return [dict(r) for r in conn.execute(
        "SELECT id, name, birth_date, color, sort, archived FROM children ORDER BY sort, id")]


def v_child_id(conn, val):
    if isinstance(val, bool) or not isinstance(val, int) or not conn.execute(
            "SELECT 1 FROM children WHERE id = ?", (val,)).fetchone():
        raise ApiError(400, "아이를 골라 주세요")
    return val


# ---------------------------------------------------------------- handlers
def payment_suggestions(conn, paid_on, children):
    """아이별로 '그날 방문' 과 '진행 중인 아픔' 후보를 모은다 (자동 반영은 하지 않는다)."""
    out = []
    for c in children:
        if c["archived"]:
            continue
        vs = [{"id": r[0], "hospital": r[1], "episode_id": r[2]} for r in conn.execute(
            "SELECT v.id, v.hospital, v.episode_id FROM visits v JOIN episodes e ON e.id = v.episode_id "
            "WHERE e.child_id = ? AND v.visited_on = ? ORDER BY v.id DESC", (c["id"], paid_on))]
        es = [{"id": r[0], "label": _episode_label(conn, r[0])} for r in conn.execute(
            "SELECT id FROM episodes WHERE child_id = ? AND recovered_on IS NULL AND started_on <= ? "
            "ORDER BY started_on DESC, id DESC", (c["id"], paid_on))]
        if vs or es:
            out.append({"child_id": c["id"], "child_name": c["name"], "visits": vs, "episodes": es})
    return out


def h_state(conn, body):
    today_d = today()
    settings = get_settings(conn)
    symptoms = [dict(r) for r in conn.execute(
        "SELECT id, name, sort, active FROM symptom_types ORDER BY sort, id")]
    names = {s["id"]: s["name"] for s in symptoms}
    eps = load_episodes(conn, today_d, settings)
    children = _children(conn)
    for c in children:
        mine = [e for e in eps if e["child_id"] == c["id"]]
        compare_previous(mine)
        c["summary"] = child_summary(mine, names)
        c["medications"] = medication_summary(mine, today_d)
        c["hospitals"] = [r[0] for r in conn.execute(
            "SELECT v.hospital FROM visits v JOIN episodes e ON e.id = v.episode_id WHERE e.child_id = ? "
            "GROUP BY v.hospital ORDER BY MAX(v.visited_on) DESC, MAX(v.id) DESC LIMIT 30", (c["id"],))]
    hospitals = [r[0] for r in conn.execute(
        "SELECT hospital FROM visits GROUP BY hospital "
        "ORDER BY MAX(visited_on) DESC, MAX(id) DESC LIMIT 30")]
    pending = []
    for r in conn.execute(
            "SELECT id, received_at, paid_on, merchant, amount, category, is_cancel, raw_text "
            "FROM payments WHERE status = 'pending' ORDER BY paid_on DESC, id DESC"):
        p = dict(r)
        p["suggestion"] = payment_suggestions(conn, p["paid_on"], children)
        pending.append(p)
    return 200, {"symptoms": symptoms, "children": children, "settings": settings, "episodes": eps,
                 "appointments": upcoming_appointments(conn, today_d),
                 "home_meds": get_home_meds(conn), "recent_obs_meds": recent_obs_meds(conn),
                 "hospitals": hospitals, "pending_payments": pending, "server_today": today_d.isoformat(),
                 "ingest_enabled": bool(INGEST_TOKEN)}


def h_settings_get(conn, body):
    return 200, get_settings(conn)


def get_home_meds(conn):
    """집에 있는 상비약 목록 (처방 없이 먹이는 약). 설정에 저장한 적이 없으면 기본 목록."""
    row = conn.execute("SELECT value FROM settings WHERE key = 'home_meds'").fetchone()
    if row is None:
        return list(DEFAULT_HOME_MEDS)
    try:
        v = json.loads(row[0])
        return [x for x in v if isinstance(x, str)][:HOME_MEDS_MAX] if isinstance(v, list) else []
    except ValueError:
        return []


def h_home_meds_update(conn, body):
    items = body.get("items")
    if not isinstance(items, list) or len(items) > HOME_MEDS_MAX:
        raise ApiError(400, f"상비약은 {HOME_MEDS_MAX}개까지 적을 수 있어요")
    out = []
    for x in items:
        name = v_text(x, "상비약 이름", 30, required=True)
        if name.replace(" ", "") not in {o.replace(" ", "") for o in out}:
            out.append(name)
    conn.execute("INSERT INTO settings(key, value) VALUES ('home_meds', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(out, ensure_ascii=False),))
    return 200, {"items": out}


def recent_obs_meds(conn, limit=8):
    """관찰 기록에 적은 약 중 최근 것 (쉼표로 나눠 한 가지씩)."""
    seen, out = set(), []
    for (m,) in conn.execute("SELECT med FROM observations WHERE med != '' ORDER BY observed_at DESC, id DESC LIMIT 200"):
        for part in (x.strip() for x in m.split(",")):
            k = part.replace(" ", "")
            if part and k not in seen:
                seen.add(k)
                out.append(part)
                if len(out) >= limit:
                    return out
    return out


def h_settings_update(conn, body):
    for k, v in body.items():
        if k not in DEFAULT_SETTINGS:
            raise ApiError(400, f"알 수 없는 설정이에요: {k}")
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 365:
            raise ApiError(400, "설정 값은 1~365 사이 숫자여야 해요")
        conn.execute("INSERT INTO settings(key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, str(v)))
    return 200, get_settings(conn)


def _v_color(val):
    val = v_text(val, "색", 7)
    if val and not re.match(r"^#[0-9a-fA-F]{6}$", val):
        raise ApiError(400, "색은 #RRGGBB 형식이어야 해요")
    return val or None


def _child_row(conn, cid):
    row = conn.execute(
        "SELECT id, name, birth_date, color, sort, archived FROM children WHERE id = ?", (cid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 아이를 찾을 수 없어요")
    return dict(row)


def h_child_create(conn, body):
    name = v_text(body.get("name"), "아이 이름", 20, required=True)
    birth = v_date(body.get("birth_date"), "생년월일", required=False)
    color = _v_color(body.get("color"))
    sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM children").fetchone()[0]
    cur = conn.execute("INSERT INTO children(name, birth_date, color, sort) VALUES (?, ?, ?, ?)",
                       (name, birth, color, sort))
    return 201, _child_row(conn, cur.lastrowid)


def h_child_update(conn, body, cid):
    c = _child_row(conn, cid)
    if "name" in body:
        c["name"] = v_text(body["name"], "아이 이름", 20, required=True)
    if "birth_date" in body:
        c["birth_date"] = v_date(body["birth_date"], "생년월일", required=False)
    if "color" in body:
        c["color"] = _v_color(body["color"])
    if "sort" in body:
        if isinstance(body["sort"], bool) or not isinstance(body["sort"], int):
            raise ApiError(400, "순서는 숫자여야 해요")
        c["sort"] = body["sort"]
    if "archived" in body:
        if not isinstance(body["archived"], bool):
            raise ApiError(400, "archived 값이 올바르지 않아요")
        c["archived"] = 1 if body["archived"] else 0
    conn.execute("UPDATE children SET name=?, birth_date=?, color=?, sort=?, archived=? WHERE id=?",
                 (c["name"], c["birth_date"], c["color"], c["sort"], c["archived"], cid))
    return 200, c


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
    """증상 목록을 통째로 바꾼다. 남는 증상은 '언제부터' 날짜를 그대로 두고, 새로 들어온 증상은 처음부터(NULL)."""
    kept = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT symptom_type_id, added_on, resolved_on FROM episode_symptoms WHERE episode_id = ?", (eid,))}
    conn.execute("DELETE FROM episode_symptoms WHERE episode_id = ?", (eid,))
    conn.executemany("INSERT INTO episode_symptoms(episode_id, symptom_type_id, added_on, resolved_on) "
                     "VALUES (?, ?, ?, ?)", [(eid, s, *kept.get(s, (None, None))) for s in ids])


def _symptom_id_for(conn, body):
    """symptom_id(기존) 또는 name(없으면 만들고, 숨긴 증상이면 다시 보이게) → 증상 id."""
    if body.get("symptom_id") is not None:
        sid = body["symptom_id"]
        if isinstance(sid, bool) or not isinstance(sid, int) or not conn.execute(
                "SELECT 1 FROM symptom_types WHERE id = ?", (sid,)).fetchone():
            raise ApiError(400, "없는 증상이에요. 목록에서 다시 골라 주세요")
        return sid
    name = v_text(body.get("name"), "증상 이름", 20, required=True)
    row = conn.execute("SELECT id, active FROM symptom_types WHERE name = ?", (name,)).fetchone()
    if row:
        if not row["active"]:
            conn.execute("UPDATE symptom_types SET active = 1 WHERE id = ?", (row["id"],))
        return row["id"]
    sort = conn.execute("SELECT COALESCE(MAX(sort), -1) + 1 FROM symptom_types").fetchone()[0]
    return conn.execute("INSERT INTO symptom_types(name, sort) VALUES (?, ?)", (name, sort)).lastrowid


def h_episode_symptom_add(conn, body, eid):
    """아픈 도중 새로 생긴 증상을 '언제부터'와 함께 추가한다. body: {symptom_id | name, added_on(기본 오늘)}"""
    ep = get_episode(conn, eid)
    sid = _symptom_id_for(conn, body)
    added = v_date(body.get("added_on"), "생긴 날짜", required=False) or today().isoformat()
    if added < ep["started_on"]:
        raise ApiError(400, f"첫 증상일은 {_md(ep['started_on'])}이에요. 그날 이후 날짜를 골라 주세요")
    if ep["recovered_on"] and added > ep["recovered_on"]:
        raise ApiError(400, f"{_md(ep['recovered_on'])}에 회복으로 기록돼 있어요. 회복일까지의 날짜를 골라 주세요")
    if added > today().isoformat():
        raise ApiError(400, "앞으로의 날짜는 고를 수 없어요")
    if conn.execute("SELECT 1 FROM episode_symptoms WHERE episode_id = ? AND symptom_type_id = ?",
                    (eid, sid)).fetchone():
        raise ApiError(409, "이미 이 아픔에 있는 증상이에요")
    # 첫 증상일과 같은 날이면 '처음부터'로 저장 (통계·표시를 단순하게)
    conn.execute("INSERT INTO episode_symptoms(episode_id, symptom_type_id, added_on) VALUES (?, ?, ?)",
                 (eid, sid, None if added == ep["started_on"] else added))
    return 201, {"episode_id": eid, "symptom_id": sid, "added_on": None if added == ep["started_on"] else added}


def _obs_fields(conn, body, ep, current=None):
    cur = dict(current) if current else {}

    def pick(k):
        return body[k] if k in body else cur.get(k)
    at = pick("observed_at")
    m = OBS_AT_RX.match(at) if isinstance(at, str) else None
    if not m:
        raise ApiError(400, "기록 시각: 날짜와 시각을 골라 주세요")
    try:
        date.fromisoformat(m.group(1))
    except ValueError:
        raise ApiError(400, "기록 시각: 없는 날짜예요") from None
    d = m.group(1)
    if d < ep["started_on"]:
        raise ApiError(400, f"첫 증상일은 {_md(ep['started_on'])}이에요. 그날 이후로 골라 주세요")
    if ep["recovered_on"] and d > ep["recovered_on"]:
        raise ApiError(400, f"{_md(ep['recovered_on'])}에 회복으로 기록돼 있어요. 회복일까지의 시각을 골라 주세요")
    now = datetime.now(LOCAL_TZ).replace(tzinfo=None) + timedelta(minutes=OBS_FUTURE_GRACE_MIN)
    if datetime.fromisoformat(at) > now:
        raise ApiError(400, "앞으로의 시각은 고를 수 없어요")
    t = pick("temp_c")
    if t in (None, ""):
        t = None
    else:
        if isinstance(t, bool) or not isinstance(t, (int, float)):
            raise ApiError(400, "체온은 숫자로 적어 주세요 (예: 37.5)")
        t = round(float(t), 1)
        if not 34.0 <= t <= 43.0:
            raise ApiError(400, "체온은 34.0~43.0℃ 사이로 적어 주세요")
    f = {"observed_at": at, "temp_c": t, "med": v_text(pick("med"), "먹인 약", 50),
         "condition": _opt_enum(pick("condition"), OBS_CONDITION, "전반 상태"),
         "intake": _opt_enum(pick("intake"), OBS_INTAKE, "먹는 양"),
         "urine": _opt_enum(pick("urine"), OBS_URINE, "소변"),
         "note": v_text(pick("note"), "메모", 300)}
    if f["temp_c"] is None and not any(f[k] for k in ("med", "condition", "intake", "urine", "note")):
        raise ApiError(400, "체온, 먹인 약, 상태, 메모 중 하나는 적어 주세요")
    return f


OBS_COLS = ("observed_at", "temp_c", "med", "condition", "intake", "urine", "note")


def h_observation_create(conn, body, eid):
    ep = get_episode(conn, eid)
    f = _obs_fields(conn, body, ep)
    oid = conn.execute(f"INSERT INTO observations(episode_id, {', '.join(OBS_COLS)}) "
                       f"VALUES (?, {', '.join('?' * len(OBS_COLS))})", (eid, *(f[c] for c in OBS_COLS))).lastrowid
    return 201, {"id": oid, "episode_id": eid, **f}


def _get_obs(conn, oid):
    row = conn.execute("SELECT * FROM observations WHERE id = ?", (oid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 관찰 기록을 찾을 수 없어요")
    return row


def h_observation_update(conn, body, oid):
    row = _get_obs(conn, oid)
    f = _obs_fields(conn, body, get_episode(conn, row["episode_id"]), row)
    conn.execute(f"UPDATE observations SET {', '.join(c + ' = ?' for c in OBS_COLS)} WHERE id = ?",
                 (*(f[c] for c in OBS_COLS), oid))
    return 200, {"id": oid, "episode_id": row["episode_id"], **f}


def h_observation_delete(conn, body, oid):
    _get_obs(conn, oid)
    conn.execute("DELETE FROM observations WHERE id = ?", (oid,))
    return 200, {"deleted": oid}


def export_observations_csv(conn) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["에피소드ID", "아이", "증상", "첫증상일", "회복일", "기록시각", "체온", "먹인약", "전반상태", "먹는양", "소변", "메모"])
    for r in conn.execute("""
            SELECT e.id, c.name AS child_name, e.started_on, e.recovered_on,
                   (SELECT GROUP_CONCAT(s.name, '/') FROM episode_symptoms es
                      JOIN symptom_types s ON s.id = es.symptom_type_id WHERE es.episode_id = e.id) AS symptoms,
                   o.observed_at, o.temp_c, o.med, o.condition, o.intake, o.urine, o.note
            FROM observations o JOIN episodes e ON e.id = o.episode_id LEFT JOIN children c ON c.id = e.child_id
            ORDER BY o.observed_at, o.id"""):
        w.writerow([r["id"], r["child_name"] or "", r["symptoms"] or "", r["started_on"], r["recovered_on"] or "",
                    r["observed_at"].replace("T", " "), "" if r["temp_c"] is None else f"{r['temp_c']:.1f}",
                    r["med"], OBS_KO.get(r["condition"], ""), INTAKE_KO.get(r["intake"], ""),
                    URINE_KO.get(r["urine"], ""), r["note"]])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def h_episode_symptom_update(conn, body, eid, sid):
    """증상 하나의 생긴 날 / 사라진 날을 고친다. body: {added_on?, resolved_on?} (null = 처음부터 / 계속)."""
    ep = get_episode(conn, eid)
    row = conn.execute("SELECT added_on, resolved_on FROM episode_symptoms WHERE episode_id = ? AND symptom_type_id = ?",
                       (eid, sid)).fetchone()
    if row is None:
        raise ApiError(404, "이 아픔에 없는 증상이에요")
    added = v_date(body["added_on"], "생긴 날짜", required=False) if "added_on" in body else row["added_on"]
    resolved = v_date(body["resolved_on"], "사라진 날짜", required=False) if "resolved_on" in body else row["resolved_on"]
    if added == ep["started_on"]:
        added = None
    start = added or ep["started_on"]
    t = today().isoformat()
    if start < ep["started_on"]:
        raise ApiError(400, f"첫 증상일은 {_md(ep['started_on'])}이에요. 그날 이후 날짜를 골라 주세요")
    for label, d in (("생긴 날짜", added), ("사라진 날짜", resolved)):
        if d and d > t:
            raise ApiError(400, f"{label}: 앞으로의 날짜는 고를 수 없어요")
        if d and ep["recovered_on"] and d > ep["recovered_on"]:
            raise ApiError(400, f"{label}: {_md(ep['recovered_on'])}에 회복으로 기록돼 있어요. 회복일까지의 날짜를 골라 주세요")
    if resolved and resolved < start:
        raise ApiError(400, f"사라진 날짜는 생긴 날짜({_md(start)}) 이후여야 해요")
    conn.execute("UPDATE episode_symptoms SET added_on = ?, resolved_on = ? WHERE episode_id = ? AND symptom_type_id = ?",
                 (added, resolved, eid, sid))
    return 200, {"episode_id": eid, "symptom_id": sid, "added_on": added, "resolved_on": resolved}


def _defer_unlink(filenames):
    """커밋이 성공한 뒤(_api)에 지울 사진 파일을 등록한다."""
    _tl.after_commit = getattr(_tl, "after_commit", []) + list(filenames)


def _unlink_photos(filenames):
    for n in filenames:
        if PHOTO_NAME_RX.match(n):  # DB 값이어도 형식을 확인한 파일만 지운다
            (PHOTO_DIR / n).unlink(missing_ok=True)


def h_episode_create(conn, body):
    cid = v_child_id(conn, body.get("child_id"))
    started = v_date(body.get("started_on"), "첫 증상 날짜")
    recovered = v_date(body.get("recovered_on"), "회복일", required=False)
    if recovered and recovered < started:
        raise ApiError(400, "회복일이 첫 증상 날짜보다 빨라요")
    note = v_text(body.get("note"), "메모", 500)
    ids = v_symptom_ids(conn, body.get("symptom_ids"))
    cur = conn.execute("INSERT INTO episodes(child_id, started_on, recovered_on, note) VALUES (?, ?, ?, ?)",
                       (cid, started, recovered, note))
    _set_symptoms(conn, cur.lastrowid, ids)
    return 201, {"id": cur.lastrowid, "child_id": cid}


def h_episode_update(conn, body, eid):
    ep = get_episode(conn, eid)
    started = v_date(body["started_on"], "첫 증상 날짜") if "started_on" in body else ep["started_on"]
    recovered = (v_date(body["recovered_on"], "회복일", required=False)
                 if "recovered_on" in body else ep["recovered_on"])
    if recovered and recovered < started:
        raise ApiError(400, "회복일이 첫 증상 날짜보다 빨라요")
    first, last = conn.execute("SELECT MIN(visited_on), MAX(visited_on) FROM visits WHERE episode_id = ?",
                               (eid,)).fetchone()
    if first and first < started:
        raise ApiError(400, f"{first}에 방문 기록이 있어요. 첫 증상 날짜는 그 이전이어야 해요")
    if "recovered_on" in body and recovered and last and recovered < last:  # 같은 날은 허용
        raise ApiError(400, f"{_md(last)}에 방문 기록이 있어요. 회복일은 그 이후여야 해요")
    sym_last = conn.execute("SELECT MAX(MAX(COALESCE(added_on, '')), MAX(COALESCE(resolved_on, ''))) "
                            "FROM episode_symptoms WHERE episode_id = ?", (eid,)).fetchone()[0]
    if "recovered_on" in body and recovered and sym_last and recovered < sym_last:
        raise ApiError(400, f"{_md(sym_last)}에 증상 기록이 있어요. 회복일은 그 이후여야 해요")
    obs_first, obs_last = conn.execute("SELECT MIN(substr(observed_at, 1, 10)), MAX(substr(observed_at, 1, 10)) "
                                       "FROM observations WHERE episode_id = ?", (eid,)).fetchone()
    if "recovered_on" in body and recovered and obs_last and recovered < obs_last:
        raise ApiError(400, f"{_md(obs_last)}에 체온·관찰 기록이 있어요. 회복일은 그 이후여야 해요")
    if "started_on" in body and obs_first and obs_first < started:
        raise ApiError(400, f"{_md(obs_first)}에 체온·관찰 기록이 있어요. 첫 증상 날짜는 그 이전이어야 해요")
    sym_first = conn.execute("SELECT MIN(added_on) FROM episode_symptoms WHERE episode_id = ? AND added_on IS NOT NULL",
                             (eid,)).fetchone()[0]
    if "started_on" in body and sym_first and sym_first < started:
        raise ApiError(400, f"{_md(sym_first)}에 새로 생긴 증상이 있어요. 첫 증상 날짜는 그 이전이어야 해요")
    note = v_text(body["note"], "메모", 500) if "note" in body else ep["note"]
    conn.execute("UPDATE episodes SET started_on = ?, recovered_on = ?, note = ? WHERE id = ?",
                 (started, recovered, note, eid))
    if "symptom_ids" in body:
        _set_symptoms(conn, eid, v_symptom_ids(conn, body["symptom_ids"]))
    return 200, {"id": eid}


def h_episode_delete(conn, body, eid):
    get_episode(conn, eid)
    files = [r[0] for r in conn.execute(
        "SELECT p.filename FROM photos p JOIN visits v ON v.id = p.visit_id WHERE v.episode_id = ?", (eid,))]
    conn.execute("UPDATE payments SET status = 'pending', visit_id = NULL, child_id = NULL "
                 "WHERE visit_id IN (SELECT id FROM visits WHERE episode_id = ?)", (eid,))
    conn.execute("DELETE FROM episodes WHERE id = ?", (eid,))
    _defer_unlink(files)
    return 200, {"deleted": eid}


def _opt_enum(val, allowed, label):
    if val in (None, ""):
        return None
    if val not in allowed:
        raise ApiError(400, f"{label} 값이 올바르지 않아요")
    return val


def _visit_fields(conn, body, current=None):
    cur = dict(current) if current else {}
    def pick(key):
        return body[key] if key in body else cur.get(key)
    eid = pick("episode_id")
    if isinstance(eid, bool) or not isinstance(eid, int):
        raise ApiError(400, "어떤 아픔에 대한 방문인지 고르세요")
    ep = get_episode(conn, eid)
    if cur and eid != cur.get("episode_id"):
        src = conn.execute("SELECT child_id FROM episodes WHERE id = ?", (cur["episode_id"],)).fetchone()
        if src is not None and src[0] != ep["child_id"]:
            raise ApiError(400, "다른 아이의 기록으로는 옮길 수 없어요 (다른 아이에게는 복사를 쓰세요)")
    visited = v_date(pick("visited_on"), "방문 날짜")
    if visited < ep["started_on"]:
        raise ApiError(400, f"방문 날짜가 첫 증상 날짜({ep['started_on']})보다 빨라요")
    moved = not cur or visited != cur.get("visited_on") or eid != cur.get("episode_id")
    if moved and ep["recovered_on"] and visited > ep["recovered_on"]:  # 옛 기록 수정은 막지 않는다
        raise ApiError(400, f"{_md(ep['recovered_on'])}에 회복으로 기록돼 있어요. 방문 날짜는 회복일 이전이어야 해요")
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
        "symptom_status": _opt_enum(pick("symptom_status"), STATUSES, "증상 변화"),
        "switch_reason": _opt_enum(pick("switch_reason"), SWITCH_REASONS, "병원을 옮긴 이유"),
        "switch_note": v_text(pick("switch_note"), "옮긴 이유 메모", 200),
    }


def _v_prescriptions(val):
    if not isinstance(val, list) or len(val) > 20:
        raise ApiError(400, "처방은 20개 이하 목록이어야 해요")
    out = []
    for p in val:
        if not isinstance(p, dict):
            raise ApiError(400, "처방 항목이 올바르지 않아요")
        days = p.get("days")
        if days in (None, ""):
            days = None
        elif isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= 365:
            raise ApiError(400, "처방 일수는 0~365 숫자여야 해요")
        effect = p.get("effect") or "unknown"
        if effect not in EFFECTS:
            raise ApiError(400, "약 효과 값이 올바르지 않아요")
        per_day = p.get("per_day")
        if per_day in (None, ""):
            per_day = None
        elif isinstance(per_day, bool) or not isinstance(per_day, int) or not 1 <= per_day <= 24:
            raise ApiError(400, "하루 복용 횟수는 1~24 숫자여야 해요")
        status = p.get("status") or "unknown"
        if status not in RX_STATUSES:
            raise ApiError(400, "복용 상태 값이 올바르지 않아요")
        out.append({
            "name": v_text(p.get("name"), "약 이름", 50, required=True), "days": days, "effect": effect,
            "dose": v_text(p.get("dose"), "1회 복용량", 20), "per_day": per_day,
            "timing": v_text(p.get("timing"), "복용 시점", 30), "status": status,
            "status_on": v_date(p.get("status_on"), "복용 상태 날짜", required=False),
        })
    return out


RX_COLS = ("name", "days", "effect", "dose", "per_day", "timing", "status", "status_on")


def _save_prescriptions(conn, vid, items):
    conn.execute("DELETE FROM prescriptions WHERE visit_id = ?", (vid,))
    conn.executemany(f"INSERT INTO prescriptions(visit_id, {', '.join(RX_COLS)}) "
                     f"VALUES (?, {', '.join('?' * len(RX_COLS))})",
                     [(vid, *(i[c] for c in RX_COLS)) for i in items])


def h_prescription_update(conn, body, pid):
    """대시보드에서 바로 바꾸는 복용 상태(·효과). 방문 전체를 다시 저장하지 않는다."""
    row = conn.execute("SELECT p.*, v.visited_on FROM prescriptions p JOIN visits v ON v.id = p.visit_id "
                       "WHERE p.id = ?", (pid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 약 기록을 찾을 수 없어요. 화면을 새로 고쳐 주세요")
    status = body.get("status", row["status"])
    if status not in RX_STATUSES:
        raise ApiError(400, "복용 상태 값이 올바르지 않아요")
    effect = body.get("effect", row["effect"])
    if effect not in EFFECTS:
        raise ApiError(400, "약 효과 값이 올바르지 않아요")
    if "status_on" in body:
        status_on = v_date(body["status_on"], "복용 상태 날짜", required=False)
    else:  # 상태를 바꾸면 오늘 날짜로 기록, 같으면 그대로
        status_on = row["status_on"] if status == row["status"] else today().isoformat()
    if status == "unknown":
        status_on = None
    if status_on and status_on < row["visited_on"]:
        raise ApiError(400, f"{_md(row['visited_on'])} 방문에서 받은 약이에요. 그 이후 날짜를 골라 주세요")
    conn.execute("UPDATE prescriptions SET status = ?, status_on = ?, effect = ? WHERE id = ?",
                 (status, status_on, effect, pid))
    return 200, {"id": pid, "status": status, "status_on": status_on, "effect": effect}


def h_visit_create(conn, body):
    f = _visit_fields(conn, body)
    rx = _v_prescriptions(body["prescriptions"]) if "prescriptions" in body else None
    cur = conn.execute(
        "INSERT INTO visits(episode_id, visited_on, hospital, kind, diagnosis, cost, note, "
        "symptom_status, switch_reason, switch_note) "
        "VALUES (:episode_id, :visited_on, :hospital, :kind, :diagnosis, :cost, :note, "
        ":symptom_status, :switch_reason, :switch_note)", f)
    if rx:
        _save_prescriptions(conn, cur.lastrowid, rx)
    n = conn.execute("SELECT COUNT(*) FROM visits WHERE episode_id = ?", (f["episode_id"],)).fetchone()[0]
    return 201, {"id": cur.lastrowid, "episode_visit_count": n}


def h_visit_update(conn, body, vid):
    row = conn.execute("SELECT * FROM visits WHERE id = ?", (vid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
    f = _visit_fields(conn, body, row)
    rx = _v_prescriptions(body["prescriptions"]) if "prescriptions" in body else None
    conn.execute(
        "UPDATE visits SET episode_id=:episode_id, visited_on=:visited_on, hospital=:hospital, "
        "kind=:kind, diagnosis=:diagnosis, cost=:cost, note=:note, symptom_status=:symptom_status, "
        "switch_reason=:switch_reason, switch_note=:switch_note WHERE id=:id", {**f, "id": vid})
    if rx is not None:
        _save_prescriptions(conn, vid, rx)
    return 200, {"id": vid}


def h_visit_delete(conn, body, vid):
    # 이 방문에 붙어 있던 결제 알림은 다시 '확인 필요'로 돌려놓는다
    conn.execute("UPDATE payments SET status = 'pending', visit_id = NULL, child_id = NULL "
                 "WHERE visit_id = ?", (vid,))
    files = [r[0] for r in conn.execute("SELECT filename FROM photos WHERE visit_id = ?", (vid,))]
    if conn.execute("DELETE FROM visits WHERE id = ?", (vid,)).rowcount == 0:
        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
    _defer_unlink(files)
    return 200, {"deleted": vid}


def h_visit_copy(conn, body, vid):
    """방문을 다른 아이 기록으로 복사 (날짜·병원·구분·진단·메모만. 비용·사진·처방은 복사하지 않는다).
    대상 아이의 진행 중 아픔 중 증상이 가장 많이 겹치는 것에 붙이고, 없으면 같은 증상으로 새 아픔을 만든다."""
    v = conn.execute("SELECT * FROM visits WHERE id = ?", (vid,)).fetchone()
    if v is None:
        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
    src = get_episode(conn, v["episode_id"])
    cid = v_child_id(conn, body.get("child_id"))
    if cid == src["child_id"]:
        raise ApiError(400, "같은 아이에게는 복사할 수 없어요")
    sym = [r[0] for r in conn.execute(
        "SELECT symptom_type_id FROM episode_symptoms WHERE episode_id = ?", (src["id"],))]
    best = conn.execute(
        "SELECT e.id FROM episodes e JOIN episode_symptoms es ON es.episode_id = e.id "
        f"WHERE e.child_id = ? AND e.recovered_on IS NULL AND e.started_on <= ? "
        f"AND es.symptom_type_id IN ({','.join('?' * len(sym))}) "
        "GROUP BY e.id ORDER BY COUNT(*) DESC, e.started_on DESC, e.id DESC LIMIT 1",
        (cid, v["visited_on"], *sym)).fetchone() if sym else None
    created = best is None
    if created:
        if not sym:
            raise ApiError(400, "증상이 없는 에피소드는 복사할 수 없어요")
        eid = conn.execute("INSERT INTO episodes(child_id, started_on, note) VALUES (?, ?, '')",
                           (cid, v["visited_on"])).lastrowid
        _set_symptoms(conn, eid, sym)
    else:
        eid = best[0]
    nid = conn.execute(
        "INSERT INTO visits(episode_id, visited_on, hospital, kind, diagnosis, note) VALUES (?, ?, ?, ?, ?, ?)",
        (eid, v["visited_on"], v["hospital"], v["kind"], v["diagnosis"], v["note"])).lastrowid
    return 201, {"id": nid, "episode_id": eid, "child_id": cid, "created_episode": created}


# ---------------------------------------------------------------- similar
def _similar(conn, child_id, symptom_ids, exclude_id):
    eps = load_episodes(conn, today(), get_settings(conn))
    names = {r[0]: r[1] for r in conn.execute("SELECT id, name FROM children")}
    return similar_episodes(eps, child_id, symptom_ids, exclude_id, names)


def h_episode_similar(conn, body, eid):
    ep = get_episode(conn, eid)
    ids = [r[0] for r in conn.execute("SELECT symptom_type_id FROM episode_symptoms WHERE episode_id = ?", (eid,))]
    return 200, _similar(conn, ep["child_id"], ids, eid)


def h_similar(conn, body):
    try:
        cid = int(body.get("child_id", ""))
        ids = [int(x) for x in str(body.get("symptom_ids", "")).split(",") if x.strip()]
    except ValueError:
        raise ApiError(400, "child_id, symptom_ids 값이 올바르지 않아요") from None
    v_child_id(conn, cid)
    return 200, _similar(conn, cid, v_symptom_ids(conn, ids), None)


# ---------------------------------------------------------------- photos
def detect_image(data: bytes):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def h_photo_upload(conn, body, vid):
    if conn.execute("SELECT 1 FROM visits WHERE id = ?", (vid,)).fetchone() is None:
        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
    data, mime = body["data"], body["mime"]
    if detect_image(data) != mime:
        raise ApiError(415, "사진 파일(JPEG, PNG, WEBP)이 아니에요")
    name = f"{uuid.uuid4().hex}.{PHOTO_TYPES[mime]}"  # 파일 이름은 항상 서버가 만든다
    PHOTO_DIR.mkdir(parents=True, exist_ok=True)
    tmp = PHOTO_DIR / (name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, PHOTO_DIR / name)
    _tl.on_fail = getattr(_tl, "on_fail", []) + [name]  # INSERT/커밋 실패 시 _api 가 지운다
    cur = conn.execute("INSERT INTO photos(visit_id, filename, mime, size) VALUES (?, ?, ?, ?)",
                       (vid, name, mime, len(data)))
    return 201, {"id": cur.lastrowid, "visit_id": vid, "mime": mime, "size": len(data)}


def h_photo_delete(conn, body, pid):
    row = conn.execute("SELECT filename FROM photos WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 사진을 찾을 수 없어요")
    conn.execute("DELETE FROM photos WHERE id = ?", (pid,))
    _defer_unlink([row[0]])
    return 200, {"deleted": pid}


# ---------------------------------------------------------------- 약 봉투 글자 → 약 후보
# 아이폰 '라이브 텍스트'로 복사한 약 봉투 글자를 받아 약 후보만 돌려준다.
# 원문은 저장·로그하지 않는다. 개인정보가 들어 있을 만한 줄은 통째로 버린다.
# 결과는 '후보'일 뿐이고, 사용자가 확인하고 방문을 저장해야 기록된다.
RX_TEXT_MAX = 4000
RX_FORMS = ("건조시럽", "시럽", "현탁액", "내용액", "점안액", "점이액", "점비액", "흡입액", "액",
            "츄어블정", "츄정", "서방정", "필름코팅정", "정", "연질캡슐", "캡슐", "세립", "과립", "산",
            "드롭스", "드롭", "연고", "크림", "겔", "로션", "좌약", "좌제", "패치", "패취", "트로키", "흡입제")
# 약 이름처럼 끝나지만 약이 아닌 말
RX_NOT_NAMES = {"금액", "총액", "잔액", "본인부담액", "부담액", "일정", "예정", "조정", "결정", "안정", "측정",
                "과정", "인정", "지정", "규정", "계산", "생산", "재산", "용액", "수액", "혈액", "점액", "보관액",
                "냉장보관", "흔들어서", "복용법", "주의사항"}
# 이름이 목록에 있으면 '확인 필요' 표시를 하지 않는다 (목록에 없어도 후보는 만든다)
RX_KNOWN = {"타이레놀", "어린이타이레놀", "챔프", "세토펜", "부루펜", "맥시부펜", "이부프로펜", "덱시부프로펜",
            "아세트아미노펜", "코푸", "코대원", "코대원포르테", "시네츄라", "푸로스판", "뮤코펙트", "뮤테란",
            "암브록솔", "아세틸시스테인", "레보투스", "오구멘틴", "오구멘틴듀오", "아목시실린", "아모크라",
            "클래리스", "클래리스로마이신", "클라리스로마이신", "지스로맥스", "아지트로마이신", "세파클러",
            "세프디니르", "세픽심", "페니라민", "지르텍", "세티리진", "씨잘", "레보세티리진", "알레그라",
            "싱귤레어", "몬테루카스트", "슈다페드", "액티피드", "유시락스"}
RX_PRIVATE = re.compile(
    r"환자|성명|이름|생년|주민|보험|차트|등록번호|전화|연락처|주소|병원|의원|약국|의사|약사|조제|처방번호|교부|"
    r"면허|발행|기관|보호자|님(?:\s|$|[,.)])|\d{6}\s*-\s*\d|\d{2,4}-\d{3,4}-\d{4}|\d[\d,]*\s*원(?!\w)")
RX_PER_DAY = re.compile(r"(?:1\s*일|하루|일일)\s*(\d{1,2})\s*회|(?<![\d.])(\d{1,2})\s*회\s*(?:/\s*일|복용)?(?!\s*분)")
RX_DAYS = re.compile(r"(?:총\s*)?(?<![\d.])(\d{1,3})\s*일\s*(?:분|간|치)?(?!\s*\d)")
RX_DOSE = re.compile(r"(?<![\d.])(\d{1,4}(?:\.\d{1,2})?)\s*(ml|mL|ML|cc|CC|㎖|mg|MG|㎎|g|정|포|캡슐|방울|스푼)"
                     r"(?![A-Za-z가-힣])")
RX_TIMING = re.compile(r"(식전|식후|식간|취침\s*전|자기\s*전|필요\s*시|열\s*날\s*때|아플\s*때)(?:\s*(\d{1,2})\s*분)?")
RX_NAME = re.compile(r"^\s*(?:[-•*·▶□■☐\d]+[.)]?\s+)?([가-힣A-Za-z][가-힣A-Za-z\s\-]{0,40}?)\s*"
                     r"(?=$|[(\[\d|:,/\t]|\s\d|\s+(?:식전|식후|식간|취침|자기\s*전|필요|열\s*날|아플|하루|일일|총))")
RX_DATE_LIKE = re.compile(r"\d{1,2}\s*월\s*\d{1,2}\s*일|\d{4}[./-]\d{1,2}[./-]\d{1,2}")


def _rx_unit(u):
    return {"ml": "mL", "ML": "mL", "mL": "mL", "cc": "mL", "CC": "mL", "㎖": "mL",
            "mg": "mg", "MG": "mg", "㎎": "mg"}.get(u, u)


def _rx_fields(line):
    """한 줄에서 1회 복용량·하루 횟수·일수·복용 시점을 찾는다."""
    out = {}
    s = RX_DATE_LIKE.sub(" ", line)
    m = RX_PER_DAY.search(s)
    if m:
        out["per_day"] = int(m.group(1) or m.group(2))
        s = s[:m.start()] + " " + s[m.end():]  # '1일 3회'의 '1일'을 일수로 읽지 않도록
    m = RX_DOSE.search(s)
    if m:
        out["dose"] = f"{m.group(1)}{_rx_unit(m.group(2))}"
        s = s[:m.start()] + " " + s[m.end():]
    m = RX_DAYS.search(s)
    if m and 1 <= int(m.group(1)) <= 365:
        out["days"] = int(m.group(1))
    m = RX_TIMING.search(line)
    if m:
        t = re.sub(r"\s+", " ", m.group(1)).strip()
        out["timing"] = t + (f" {m.group(2)}분" if m.group(2) else "")
    if out.get("per_day") and not 1 <= out["per_day"] <= 24:
        out.pop("per_day")
    return out


def _rx_name(line):
    m = RX_NAME.match(line)
    if not m:
        return None, False
    name = re.sub(r"\s+", " ", m.group(1)).strip(" -")
    key = name.replace(" ", "")
    if len(key) < 2 or key in RX_NOT_NAMES:
        return None, False
    base = key
    for f in RX_FORMS:
        if key.endswith(f) and len(key) > len(f):
            base = key[: -len(f)]
            break
    known = key in RX_KNOWN or base in RX_KNOWN
    has_form = base != key
    if not known and not (has_form and len(key) >= 3):
        return None, False
    return name, known


def parse_medicine_text(text):
    """약 봉투에서 복사한 글자 → 약 후보 목록 (최대 20개). 원문 줄은 돌려주지 않는다."""
    text = unicodedata.normalize("NFKC", text).replace("|", " ").replace("\t", " ")
    cands, skipped = [], 0
    last_line_had_name = False
    for raw in text.splitlines()[:200]:
        line = raw.strip()
        if not line:
            last_line_had_name = False
            continue
        if RX_PRIVATE.search(line):
            skipped += 1
            last_line_had_name = False
            continue
        name, known = _rx_name(line)
        fields = _rx_fields(line)
        if name:
            key = name.replace(" ", "")
            if any(c["name"].replace(" ", "") == key for c in cands):
                last_line_had_name = False
                continue
            cands.append({"name": name[:50], "known": known, "dose": "", "per_day": None, "days": None,
                          "timing": "", **fields})
            last_line_had_name = True
            if len(cands) >= 20:
                break
        elif fields and cands and last_line_had_name:
            # 약 이름 다음 줄에 '1일 3회 3일분 식후 30분'처럼 따로 적힌 경우: 비어 있는 칸만 채운다
            c = cands[-1]
            for k, v in fields.items():
                if not c.get(k):
                    c[k] = v
            last_line_had_name = False
        else:
            last_line_had_name = False
    return {"candidates": cands, "skipped_private_lines": skipped}


def h_medicines_parse(conn, body):
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ApiError(400, "약 봉투에서 복사한 글자를 붙여 넣어 주세요")
    if len(text) > RX_TEXT_MAX:
        raise ApiError(400, f"글자가 너무 길어요. 약이 적힌 부분만 {RX_TEXT_MAX}자 이하로 붙여 넣어 주세요")
    return 200, parse_medicine_text(text)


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


def _apply_payment_to_visit(conn, pid, vid, amount, is_cancel, child_id):
    delta = -amount if is_cancel else amount
    conn.execute("UPDATE visits SET cost = MAX(COALESCE(cost, 0) + ?, 0) WHERE id = ?", (delta, vid))
    conn.execute("UPDATE payments SET status = 'linked', visit_id = ?, child_id = ? WHERE id = ?",
                 (vid, child_id, pid))


def _episode_label(conn, eid):
    names = [r[0] for r in conn.execute(
        "SELECT s.name FROM episode_symptoms es JOIN symptom_types s ON s.id = es.symptom_type_id "
        "WHERE es.episode_id = ? ORDER BY s.sort", (eid,))]
    return "·".join(names) or "아픔"


def h_ingest_payment(conn, body):
    """의료 결제 문자를 'pending' 으로만 저장한다. 어느 아이 것인지는 사람이 고른다(자동 반영 없음)."""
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
    won = f"{p['merchant']} {p['amount']:,}원"
    note = " 결제 취소 알림이에요." if p["is_cancel"] else ""
    return 201, {"result": "pending", "payment_id": cur.lastrowid,
                 "message": f"{won}{note} 어느 아이 기록인지 앱에서 골라 주세요"}


def _get_pending_payment(conn, pid):
    row = conn.execute("SELECT * FROM payments WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 결제 알림을 찾을 수 없어요")
    if row["status"] != "pending":
        raise ApiError(409, "이미 처리한 결제 알림이에요")
    return row


def h_payment_link(conn, body, pid):
    """body: {child_id, visit_id} 그 아이의 기존 방문에 합산 | {child_id, episode_id} 그 아이의 아픔에 새 방문으로 등록
    | {child_id, new_episode_symptom_ids} 그 아이의 새 아픔으로 등록. 방문·아픔이 그 아이 것이 아니면 거부."""
    pay = _get_pending_payment(conn, pid)
    cid = v_child_id(conn, body.get("child_id"))
    if "visit_id" in body:
        vid = body["visit_id"]
        if isinstance(vid, bool) or not isinstance(vid, int) or not conn.execute(
                "SELECT 1 FROM visits v JOIN episodes e ON e.id = v.episode_id "
                "WHERE v.id = ? AND e.child_id = ?", (vid, cid)).fetchone():
            raise ApiError(400, "그 아이의 방문 기록을 다시 골라 주세요")
        _apply_payment_to_visit(conn, pid, vid, pay["amount"], pay["is_cancel"], cid)
        return 200, {"visit_id": vid, "child_id": cid}

    if pay["is_cancel"]:
        raise ApiError(400, "취소 알림은 기존 방문에만 반영할 수 있어요")
    if pay["category"] != "병원":
        raise ApiError(400, "약국 결제는 기존 방문에만 더할 수 있어요")
    if "new_episode_symptom_ids" in body:
        ids = v_symptom_ids(conn, body["new_episode_symptom_ids"])
        eid = conn.execute("INSERT INTO episodes(child_id, started_on, note) VALUES (?, ?, '')",
                           (cid, pay["paid_on"])).lastrowid
        _set_symptoms(conn, eid, ids)
    else:
        eid = body.get("episode_id")
        if isinstance(eid, bool) or not isinstance(eid, int):
            raise ApiError(400, "어느 아픔인지 고르세요")
        ep = get_episode(conn, eid)
        if ep["child_id"] != cid:
            raise ApiError(400, "그 아이의 아픔이 아니에요")
        if pay["paid_on"] < ep["started_on"]:
            raise ApiError(400, "결제일이 그 아픔의 첫 증상 날짜보다 빨라요")
        if ep["recovered_on"] and pay["paid_on"] > ep["recovered_on"]:
            raise ApiError(400, f"{_md(ep['recovered_on'])}에 회복으로 기록돼 있어요. 결제일이 회복일 이후예요")
    vid = conn.execute(
        "INSERT INTO visits(episode_id, visited_on, hospital, kind, cost, note) "
        "VALUES (?, ?, ?, '외래', 0, '카드 결제 알림으로 등록')",
        (eid, pay["paid_on"], pay["merchant"] or "병원")).lastrowid
    _apply_payment_to_visit(conn, pid, vid, pay["amount"], 0, cid)
    return 200, {"visit_id": vid, "episode_id": eid, "child_id": cid}


def h_payment_ignore(conn, body, pid):
    _get_pending_payment(conn, pid)
    conn.execute("UPDATE payments SET status = 'ignored' WHERE id = ?", (pid,))
    return 200, {"ignored": pid}


def h_payment_not_child(conn, body, pid):
    _get_pending_payment(conn, pid)
    conn.execute("UPDATE payments SET status = 'not_child' WHERE id = ?", (pid,))
    return 200, {"not_child": pid}


def export_csv(conn) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["에피소드ID", "아이", "증상", "첫증상일", "회복일", "방문일", "병원", "구분", "진단", "본인부담금", "방문메모", "에피소드메모",
                "증상변화", "처방약(효과)", "병원변경이유"])
    rx = {}
    for r in conn.execute("SELECT visit_id, name, days, effect, dose, per_day, timing, status FROM prescriptions "
                          "ORDER BY id"):
        detail = " ".join(x for x in (r["dose"], f"하루 {r['per_day']}회" if r["per_day"] else "",
                                      f"{r['days']}일" if r["days"] is not None else "", r["timing"]) if x)
        tags = ", ".join(x for x in (EFFECT_KO.get(r["effect"], r["effect"]),
                                     RX_STATUS_KO.get(r["status"]) if r["status"] != "unknown" else "") if x)
        rx.setdefault(r["visit_id"], []).append(f"{r['name']}{' ' + detail if detail else ''}({tags})")
    rows = conn.execute("""
        SELECT e.id, c.name AS child_name, e.started_on, e.recovered_on, e.note AS enote,
               (SELECT GROUP_CONCAT(s.name, '/') FROM episode_symptoms es
                  JOIN symptom_types s ON s.id = es.symptom_type_id WHERE es.episode_id = e.id) AS symptoms,
               v.id AS vid, v.visited_on, v.hospital, v.kind, v.diagnosis, v.cost, v.note AS vnote,
               v.symptom_status, v.switch_reason, v.switch_note
        FROM episodes e LEFT JOIN children c ON c.id = e.child_id
        LEFT JOIN visits v ON v.episode_id = e.id
        ORDER BY e.started_on, v.visited_on, v.id""")
    for r in rows:
        why = " ".join(x for x in (REASON_KO.get(r["switch_reason"], ""), r["switch_note"] or "") if x)
        w.writerow([r["id"], r["child_name"] or "", r["symptoms"] or "", r["started_on"], r["recovered_on"] or "",
                    r["visited_on"] or "", r["hospital"] or "", r["kind"] or "", r["diagnosis"] or "",
                    "" if r["cost"] is None else r["cost"], r["vnote"] or "", r["enote"] or "",
                    STATUS_KO.get(r["symptom_status"], ""), "; ".join(rx.get(r["vid"], [])), why])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")  # BOM: 엑셀 한글 깨짐 방지


# ---------------------------------------------------------------- 예약 진료 + .ics
APPT_COLS = ("child_id", "episode_id", "on_date", "at_time", "hospital", "memo")
HHMM_RX = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
APPT_MIN = 60  # .ics 기본 길이(분)


def v_time(val, label):
    if val is None or val == "":
        return None
    m = HHMM_RX.match(val.strip()) if isinstance(val, str) else None
    if not m and isinstance(val, str) and TIME_RX.match(val.strip()):  # 9:30 → 09:30
        h, mi = val.strip().split(":")
        m = HHMM_RX.match(f"{int(h):02d}:{mi}")
    if not m:
        raise ApiError(400, f"{label}: 시간 형식이 올바르지 않아요 (예: 14:30)")
    return m.group(0)


def _appt_fields(conn, body, current=None):
    cur = dict(current) if current else {}

    def pick(k):
        return body[k] if k in body else cur.get(k)
    cid = v_child_id(conn, pick("child_id"))
    eid = pick("episode_id")
    if eid in (None, ""):
        eid = None
    else:
        if isinstance(eid, bool) or not isinstance(eid, int):
            raise ApiError(400, "아픔을 다시 골라 주세요")
        ep = get_episode(conn, eid)
        if ep["child_id"] != cid:
            raise ApiError(400, "그 아이의 아픔이 아니에요")
    return {"child_id": cid, "episode_id": eid,
            "on_date": v_date(pick("on_date"), "예약 날짜"),
            "at_time": v_time(pick("at_time"), "예약 시간"),
            "hospital": v_text(pick("hospital"), "병원", 50),
            "memo": v_text(pick("memo"), "메모", 200)}


def _get_appt(conn, aid):
    row = conn.execute("SELECT * FROM appointments WHERE id = ?", (aid,)).fetchone()
    if row is None:
        raise ApiError(404, "해당 예약을 찾을 수 없어요")
    return row


def upcoming_appointments(conn, today_d):
    """오늘 포함 앞으로의 예약 (보관 처리한 아이 제외). 지난 예약은 데이터만 남고 목록에선 빠진다."""
    return [dict(r) for r in conn.execute(
        "SELECT a.id, a.child_id, a.episode_id, a.on_date, a.at_time, a.hospital, a.memo FROM appointments a "
        "JOIN children c ON c.id = a.child_id WHERE c.archived = 0 AND a.on_date >= ? "
        "ORDER BY a.on_date, a.at_time IS NULL, a.at_time, a.id LIMIT 50", (today_d.isoformat(),))]


def h_appointment_create(conn, body):
    f = _appt_fields(conn, body)
    aid = conn.execute(f"INSERT INTO appointments({', '.join(APPT_COLS)}) VALUES ({', '.join('?' * len(APPT_COLS))})",
                       tuple(f[c] for c in APPT_COLS)).lastrowid
    return 201, {"id": aid, **f}


def h_appointment_update(conn, body, aid):
    row = _get_appt(conn, aid)
    f = _appt_fields(conn, body, row)
    conn.execute(f"UPDATE appointments SET {', '.join(c + ' = ?' for c in APPT_COLS)} WHERE id = ?",
                 (*(f[c] for c in APPT_COLS), aid))
    return 200, {"id": aid, **f}


def h_appointment_delete(conn, body, aid):
    _get_appt(conn, aid)
    conn.execute("DELETE FROM appointments WHERE id = ?", (aid,))
    return 200, {"deleted": aid}


def _ics_text(val: str) -> str:
    """RFC 5545 TEXT 이스케이프: \\ ; , 줄바꿈. 그 밖의 제어문자는 뺀다."""
    val = val.replace("\r\n", "\n").replace("\r", "\n")
    val = "".join(ch for ch in val if ch == "\n" or ch >= " " and ch != "\x7f")
    return val.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _ics_fold(line: str) -> str:
    """75옥텟 줄접기. UTF-8 글자 중간에서 자르지 않는다 (이어지는 줄은 공백 1옥텟으로 시작)."""
    out, cur, size, limit = [], "", 0, 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > limit:
            out.append(cur)
            cur, size, limit = " ", 1, 75
        cur += ch
        size += n
    out.append(cur)
    return "\r\n".join(out)


def build_ics(appt, child_name: str, now_utc: datetime) -> bytes:
    """예약 1건 → .ics. 병원 이름·아이 이름만 담고 증상·진단·약·메모는 넣지 않는다 (캘린더 앱에 남으므로)."""
    d = date.fromisoformat(appt["on_date"])
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//baby-hospital//appointment//KO", "CALSCALE:GREGORIAN",
             "BEGIN:VEVENT", f"UID:appt-{appt['id']}@baby-hospital", f"DTSTAMP:{now_utc:%Y%m%dT%H%M%SZ}"]
    if appt["at_time"]:
        hh, mm = appt["at_time"].split(":")
        start = datetime(d.year, d.month, d.day, int(hh), int(mm), tzinfo=LOCAL_TZ).astimezone(timezone.utc)
        end = start + timedelta(minutes=APPT_MIN)
        lines += [f"DTSTART:{start:%Y%m%dT%H%M%SZ}", f"DTEND:{end:%Y%m%dT%H%M%SZ}"]
        trigger = "-PT2H"  # 2시간 전
    else:
        lines += [f"DTSTART;VALUE=DATE:{d:%Y%m%d}", f"DTEND;VALUE=DATE:{d + timedelta(days=1):%Y%m%d}"]
        trigger = "-PT4H"  # 종일 시작(0시) 4시간 전 = 전날 오후 8시
    lines.append("SUMMARY:" + _ics_text(f"병원 예약({child_name})"))
    if appt["hospital"]:
        lines.append("LOCATION:" + _ics_text(appt["hospital"]))
    lines += ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:" + _ics_text("병원 예약"), f"TRIGGER:{trigger}", "END:VALARM",
              "END:VEVENT", "END:VCALENDAR"]
    return ("\r\n".join(_ics_fold(ln) for ln in lines) + "\r\n").encode("utf-8")


APPT_ICS_RX = re.compile(r"^/api/appointments/(\d+)\.ics$")


ROUTES = [
    ("GET", re.compile(r"^/api/state$"), h_state),
    ("GET", re.compile(r"^/api/settings$"), h_settings_get),
    ("PATCH", re.compile(r"^/api/settings$"), h_settings_update),
    ("POST", re.compile(r"^/api/children$"), h_child_create),
    ("PATCH", re.compile(r"^/api/children/(\d+)$"), h_child_update),
    ("GET", re.compile(r"^/api/similar$"), h_similar),
    ("GET", re.compile(r"^/api/episodes/(\d+)/similar$"), h_episode_similar),
    ("POST", re.compile(r"^/api/visits/(\d+)/copy$"), h_visit_copy),
    ("POST", re.compile(r"^/api/visits/(\d+)/photos$"), h_photo_upload),
    ("DELETE", re.compile(r"^/api/photos/(\d+)$"), h_photo_delete),
    ("POST", re.compile(r"^/api/payments/(\d+)/not_child$"), h_payment_not_child),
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
    ("PATCH", re.compile(r"^/api/prescriptions/(\d+)$"), h_prescription_update),
    ("POST", re.compile(r"^/api/episodes/(\d+)/symptoms$"), h_episode_symptom_add),
    ("PATCH", re.compile(r"^/api/episodes/(\d+)/symptoms/(\d+)$"), h_episode_symptom_update),
    ("POST", re.compile(r"^/api/episodes/(\d+)/observations$"), h_observation_create),
    ("PATCH", re.compile(r"^/api/observations/(\d+)$"), h_observation_update),
    ("DELETE", re.compile(r"^/api/observations/(\d+)$"), h_observation_delete),
    ("POST", re.compile(r"^/api/appointments$"), h_appointment_create),
    ("PATCH", re.compile(r"^/api/appointments/(\d+)$"), h_appointment_update),
    ("DELETE", re.compile(r"^/api/appointments/(\d+)$"), h_appointment_delete),
    ("PATCH", re.compile(r"^/api/home-meds$"), h_home_meds_update),
    ("POST", re.compile(r"^/api/medicines/parse$"), h_medicines_parse),
]
# request_id 를 받으면 같은 요청을 두 번 저장하지 않는 '새로 만들기' 요청들
IDEMPOTENT = {h_child_create, h_episode_create, h_visit_create, h_visit_copy, h_observation_create,
              h_appointment_create}


# ---------------------------------------------------------------- HTTP
def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


LOGIN_HTML = """<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>로그인 - 병원 기록</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<meta name="apple-mobile-web-app-capable" content="yes">
<link rel="stylesheet" href="/app.css">
</head>
<body>
<main>
  <form class="login card" method="post" action="/login">
    <h1>우리 아이 병원 기록</h1>
    {msg}
    <input type="hidden" name="next" value="{nxt}">
    <label for="u">사용자 이름</label>
    <input id="u" name="username" value="{user}" autocomplete="username" autocapitalize="none" autocorrect="off" required>
    <label for="p">비밀번호</label>
    <input id="p" name="password" type="password" autocomplete="current-password" required>
    <div class="actions"><button type="submit" class="primary wide">로그인</button></div>
  </form>
</main>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "babycare/1.0"
    sys_version = ""
    timeout = 30  # 느린/멈춘 클라이언트가 스레드를 붙잡지 못하게

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _send(self, status, body: bytes, ctype: str, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", (extra or {}).get("Cache-Control", "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
        for k, v in (extra or {}).items():
            if k != "Cache-Control":
                self.send_header(k, v)
        if getattr(self, "_set_cookie", None) and "Set-Cookie" not in (extra or {}):
            self.send_header("Set-Cookie", self._set_cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    # ---- 인증: 세션 쿠키 (브라우저) 또는 Basic 헤더 (curl). WWW-Authenticate 는 절대 보내지 않는다
    def _ip(self):
        return self.client_address[0]  # 프록시 없이 직접 접속하므로 X-Forwarded-For 는 믿지 않는다

    def _locked(self) -> bool:
        with _fails_lock:
            f = _fails.get(self._ip())
            return bool(f and f[1] > time.time())

    def _fail(self):
        with _fails_lock:
            f = _fails.setdefault(self._ip(), [0, 0])
            if f[1] and f[1] <= time.time():
                f[0], f[1] = 0, 0
            f[0] += 1
            if f[0] >= LOGIN_MAX_FAILS:
                f[0], f[1] = 0, time.time() + LOGIN_LOCK_SEC

    def _check_password(self, user, pw) -> bool:
        ok_user = hmac.compare_digest(user.encode(), APP_USER.encode())
        ok_pw = hmac.compare_digest(pw.encode(), APP_PASSWORD.encode())
        return ok_user and ok_pw

    def _cookie_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return ""

    def _cookie_header(self, token, max_age):
        return f"{COOKIE}={token}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax"

    def _authorized(self) -> bool:
        if not APP_PASSWORD:
            return True
        token = self._cookie_token()
        if token:
            h = _hash(token)
            now = int(time.time())
            with closing(connect()) as conn:
                row = conn.execute("SELECT last_seen FROM sessions WHERE token_hash = ? AND expires_at > ?",
                                   (h, now)).fetchone()
                if row:
                    if now - row["last_seen"] >= SESSION_RENEW_SEC:  # 슬라이딩 연장
                        conn.execute("UPDATE sessions SET last_seen = ?, expires_at = ? WHERE token_hash = ?",
                                     (now, now + SESSION_DAYS * 86400, h))
                        conn.commit()
                        self._set_cookie = self._cookie_header(token, SESSION_DAYS * 86400)
                    return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            if self._locked():
                return False
            try:
                user, _, pw = base64.b64decode(auth[6:], validate=True).decode("utf-8").partition(":")
            except Exception:
                self._fail()
                return False
            if self._check_password(user, pw):
                return True
            self._fail()
        return False

    def _redirect(self, status, location, extra=None):
        self._send(status, b"", "text/plain", {"Location": location, **(extra or {})})

    @staticmethod
    def _safe_next(n) -> str:
        if (isinstance(n, str) and n.startswith("/") and not n.startswith("//")
                and "\\" not in n and all(ord(c) >= 32 and ord(c) != 127 for c in n)):
            return n
        return "/"

    def _login_page(self, status, nxt, msg=""):
        body = LOGIN_HTML.format(
            user=html.escape(APP_USER, quote=True), nxt=html.escape(nxt, quote=True),
            msg=f'<p class="err" role="alert">{html.escape(msg)}</p>' if msg else "")
        self._send(status, body.encode("utf-8"), "text/html; charset=utf-8")

    def _login(self):
        qnext = self._safe_next(parse_qs(urlparse(self.path).query).get("next", ["/"])[0])
        if not APP_PASSWORD:
            return self._redirect(302 if self.command == "GET" else 303, "/")
        if self.command in ("GET", "HEAD"):
            if self._authorized():
                return self._redirect(302, qnext)
            return self._login_page(200, qnext)
        if self.command != "POST":
            return self._json(405, {"error": "허용되지 않는 요청이에요"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            return self._login_page(400, qnext, "요청이 올바르지 않아요")
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode("utf-8", "replace")).items()}
        nxt = self._safe_next(form.get("next", "/"))
        if self._locked():
            return self._login_page(429, nxt, "로그인 시도가 너무 많아요. 5분 뒤에 다시 해 주세요")
        if not self._check_password(form.get("username", ""), form.get("password", "")):
            self._fail()
            if self._locked():
                return self._login_page(429, nxt, "로그인 시도가 너무 많아요. 5분 뒤에 다시 해 주세요")
            return self._login_page(401, nxt, "사용자 이름 또는 비밀번호가 맞지 않아요")
        with _fails_lock:
            _fails.pop(self._ip(), None)
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        with closing(connect()) as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            conn.execute("INSERT INTO sessions(token_hash, created_at, last_seen, expires_at) VALUES (?, ?, ?, ?)",
                         (_hash(token), now, now, now + SESSION_DAYS * 86400))
            conn.commit()
        self._redirect(303, quote(nxt, safe="/?=&%#:@!$'()*+,;~-._"),
                       {"Set-Cookie": self._cookie_header(token, SESSION_DAYS * 86400)})

    def _logout(self):
        if self.command != "POST":
            return self._json(405, {"error": "허용되지 않는 요청이에요"})
        token = self._cookie_token()
        if token:
            with closing(connect()) as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))
                conn.commit()
        self._redirect(303, "/login", {"Set-Cookie": self._cookie_header("", 0)})

    def _read_json(self):
        ctype = self.headers.get("Content-Type", "")
        if not ctype.startswith("application/json"):
            raise ApiError(415, "Content-Type은 application/json이어야 해요")
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ApiError(400, "Content-Length가 올바르지 않아요") from None
        if length < 0:
            raise ApiError(400, "Content-Length가 올바르지 않아요")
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

    def _read_photo(self):
        mime = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if mime not in PHOTO_TYPES:
            raise ApiError(415, "Content-Type은 image/jpeg, image/png, image/webp 중 하나여야 해요")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ApiError(400, "Content-Length가 필요해요") from None
        if length < 0:
            raise ApiError(400, "Content-Length가 올바르지 않아요")
        if length > MAX_PHOTO:  # 본문을 읽기 전에 거부
            raise ApiError(413, "사진은 10MB 이하여야 해요")
        if length <= 0:
            raise ApiError(400, "사진 내용이 비어 있어요")
        return {"data": self.rfile.read(length), "mime": mime}

    def _send_photo(self, filename, mime):
        if not PHOTO_SEM.acquire(timeout=PHOTO_SEM_WAIT):
            raise ApiError(503, "사진 처리가 몰려 있어요. 잠시 뒤 다시 시도하세요")
        try:
            try:
                f = open(PHOTO_DIR / filename, "rb")
            except OSError:
                raise ApiError(404, "해당 사진을 찾을 수 없어요") from None
            with f:
                size = os.fstat(f.fileno()).st_size
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "private, max-age=86400")
                if getattr(self, "_set_cookie", None):
                    self.send_header("Set-Cookie", self._set_cookie)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'")
                self.end_headers()
                if self.command != "HEAD":
                    shutil.copyfileobj(f, self.wfile)
        finally:
            PHOTO_SEM.release()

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

        if path == "/login":
            return self._login()
        if path == "/logout":
            return self._logout()

        if not (path in OPEN_STATIC and self.command in ("GET", "HEAD")) and not self._authorized():
            if self.command in ("GET", "HEAD") and not path.startswith("/api/") \
                    and "text/html" in self.headers.get("Accept", "") \
                    and self.headers.get("X-Requested-With") is None:
                return self._redirect(302, "/login?next=" + quote(self.path, safe="")
                                      if path != "/" else "/login")
            if self._locked():
                return self._json(429, {"error": "로그인 시도가 너무 많아요. 5분 뒤에 다시 해 주세요"})
            return self._json(401, {"error": "로그인이 필요해요"})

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

    def _run(self, fn, args, body):
        with closing(connect()) as conn:
            try:
                status, obj = fn(conn, body, *args)
                conn.commit()
            except Exception:
                conn.rollback()
                _unlink_photos(getattr(_tl, "on_fail", []))  # 커밋 못 한 새 파일 정리
                raise
        _unlink_photos(getattr(_tl, "after_commit", []))  # 커밋 뒤에만 옛 파일 삭제
        self._json(status, obj)

    def _run_once(self, fn, args, body, rid, path):
        """같은 request_id 로 다시 오면(대기실에서 저장 버튼 두 번, 연결 끊긴 뒤 재시도) 처음 응답을 그대로 돌려준다.
        BEGIN IMMEDIATE 로 쓰기 잠금을 먼저 잡아서, 동시에 온 같은 요청도 한 번만 저장된다.
        같은 request_id 인데 내용이 다르면 409."""
        checksum = hashlib.sha256(json.dumps([path, body], sort_keys=True, ensure_ascii=False)
                                  .encode("utf-8")).hexdigest()
        with closing(connect()) as conn:
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT checksum, status, response FROM requests WHERE request_id = ?",
                                   (rid,)).fetchone()
                if row is not None:
                    conn.rollback()
                    if row["checksum"] != checksum:
                        raise ApiError(409, "이미 저장한 요청이에요. 화면을 새로 고쳐 저장됐는지 확인해 주세요")
                    return self._send(row["status"], row["response"].encode("utf-8"),
                                      "application/json; charset=utf-8", {"X-Replayed": "1"})
                status, obj = fn(conn, body, *args)
                now = int(time.time())
                conn.execute("DELETE FROM requests WHERE created_at < ?", (now - REQUEST_KEEP_SEC,))
                conn.execute("INSERT INTO requests(request_id, route, checksum, status, response, created_at) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (rid, path, checksum, status, json.dumps(obj, ensure_ascii=False), now))
                conn.commit()
            except Exception:
                conn.rollback()
                _unlink_photos(getattr(_tl, "on_fail", []))
                raise
        _unlink_photos(getattr(_tl, "after_commit", []))
        self._json(status, obj)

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

            if path == "/api/export-observations.csv":
                if self.command != "GET":
                    raise ApiError(405, "허용되지 않는 요청이에요")
                with closing(connect()) as conn:
                    data = export_observations_csv(conn)
                fname = f"babycare-observations-{today().isoformat()}.csv"
                return self._send(200, data, "text/csv; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="{fname}"'})

            am = APPT_ICS_RX.match(path)
            if am:
                if self.command not in ("GET", "HEAD"):
                    raise ApiError(405, "허용되지 않는 요청이에요")
                aid = int(am.group(1))
                with closing(connect()) as conn:
                    row = _get_appt(conn, aid)
                    child = conn.execute("SELECT name FROM children WHERE id = ?", (row["child_id"],)).fetchone()
                data = build_ics(row, child["name"] if child else "", datetime.now(timezone.utc))
                return self._send(200, data, "text/calendar; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="appointment-{aid}.ics"'})

            pm = PHOTO_GET_RX.match(path)
            if pm and self.command == "GET":
                with closing(connect()) as conn:
                    row = conn.execute("SELECT filename, mime FROM photos WHERE id = ?",
                                       (int(pm.group(1)),)).fetchone()
                if row is None or not PHOTO_NAME_RX.match(row["filename"]):
                    raise ApiError(404, "해당 사진을 찾을 수 없어요")
                return self._send_photo(row["filename"], row["mime"])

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

            fn, args = match
            _tl.after_commit, _tl.on_fail = [], []
            if fn is h_photo_upload:
                with closing(connect()) as c0:  # 본문을 읽기 전에 방문 존재 확인
                    if c0.execute("SELECT 1 FROM visits WHERE id = ?", (args[0],)).fetchone() is None:
                        raise ApiError(404, "해당 방문 기록을 찾을 수 없어요")
                if not PHOTO_SEM.acquire(timeout=PHOTO_SEM_WAIT):
                    raise ApiError(503, "사진 처리가 몰려 있어요. 잠시 뒤 다시 시도하세요")
                try:
                    body = self._read_photo()
                    return self._run(fn, args, body)
                finally:
                    PHOTO_SEM.release()
            elif self.command in ("POST", "PATCH"):
                body = self._read_json()
            else:  # GET 은 쿼리스트링을 body 처럼 넘긴다
                body = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            rid = body.pop("request_id", None) if self.command == "POST" else None
            if rid is not None and fn in IDEMPOTENT:
                if not isinstance(rid, str) or not REQUEST_ID_RX.match(rid):
                    raise ApiError(400, "request_id 형식이 올바르지 않아요")
                return self._run_once(fn, args, body, rid, path)
            self._run(fn, args, body)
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
