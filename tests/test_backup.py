"""백업 단위 테스트 (소켓 없음). 실행: python3 -m unittest tests.test_backup -v  (또는 discover -s tests)
server 모듈 함수를 직접 부르고, 경로·시각은 임시 폴더와 monkeypatch 로 바꾼다. 실제 data/ 는 건드리지 않는다."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `-m unittest tests.test_backup` 으로도 실행되게
from test_server import Base, server  # noqa: E402

NOW = datetime(2026, 12, 15, 10, 30, tzinfo=server.LOCAL_TZ)
ID = "0123456789abcdef0123456789abcdef"


def pid(n):  # 32자리 16진 사진 이름
    return f"{n:032x}.jpg"


class BackupBase(Base):
    def setUp(self):
        super().setUp()
        self._now = server.now_local
        self.at(NOW)
        self.bdir = server.BACKUP_DIR
        with self.db() as c:  # 가짜 DB
            c.execute("CREATE TABLE t(x)")
            c.execute("INSERT INTO t VALUES (1)")
            c.commit()

    def tearDown(self):
        server.now_local = self._now
        super().tearDown()

    def at(self, dt):
        server.now_local = lambda: dt

    def touch(self, name, d=None):
        d = d or self.bdir
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(b"x")
        return d / name

    def names(self, d=None):
        return sorted(p.name for p in (d or self.bdir).iterdir() if p.is_file())


class DbBackupTest(BackupBase):
    def test_timestamped_file_and_no_same_day_overwrite(self):
        a = server.backup_once()
        self.assertEqual(a.name, "babycare-2026-12-15-1030.db")
        self.at(NOW.replace(hour=16, minute=30))
        b = server.backup_once()
        self.assertEqual(b.name, "babycare-2026-12-15-1630.db")
        self.assertEqual(self.names(), ["babycare-2026-12-15-1030.db", "babycare-2026-12-15-1630.db"])
        with sqlite3.connect(a) as c:  # 백업 내용도 유효한 DB
            self.assertEqual(c.execute("SELECT x FROM t").fetchone()[0], 1)

    def test_retention_rules(self):
        for n in ("2026-12-15-0400", "2026-12-14-0400", "2026-12-14-2200",   # 오늘·어제: 전부
                  "2026-12-10-0400", "2026-12-10-1600", "2026-12-10-2200",   # 그 전: 마지막 1개
                  "2026-11-15-1000",                                         # 정확히 30일 전: 유지
                  "2026-11-14-1000", "2026-11-14-2200"):                     # 30일 초과: 삭제
            self.touch(f"babycare-{n}.db")
        server.prune_db_backups()
        self.assertEqual(self.names(), [
            "babycare-2026-11-15-1000.db", "babycare-2026-12-10-2200.db",
            "babycare-2026-12-14-0400.db", "babycare-2026-12-14-2200.db", "babycare-2026-12-15-0400.db"])

    def test_legacy_daily_file(self):
        self.touch("babycare-2026-12-10.db")       # 옛 형식 (그날 가장 이른 파일로 취급)
        self.touch("babycare-2026-12-10-1600.db")
        self.touch("babycare-2026-12-08.db")       # 그날 하나뿐이면 유지
        self.touch("babycare-2026-11-01.db")       # 30일 초과 → 삭제
        self.touch("babycare-2026-12-15.db")       # 오늘 날짜 옛 형식 → 유지
        server.prune_db_backups()
        self.assertEqual(self.names(), ["babycare-2026-12-08.db", "babycare-2026-12-10-1600.db", "babycare-2026-12-15.db"])

    def test_other_files_never_deleted(self):
        keep = ["babycare-premigrate-20200101-000000.db", "babycare-2020-01-01.db.tmp", "babycare-2020-01-01-1000.db.bak",
                "notes.txt", "babycare-2020-13-45.db", "babycare-20200101.db"]
        for n in keep:
            self.touch(n)
        (self.bdir / "photos").mkdir()
        self.touch("babycare-2020-01-01.db")  # 이건 지워진다
        server.prune_db_backups()
        self.assertEqual(self.names(), sorted(keep))
        self.assertTrue((self.bdir / "photos").is_dir())

    def test_invalid_keep_days_falls_back_to_30(self):
        for raw in ("-1", "0", "abc", "", None, "1.5"):
            with self.assertLogs("babycare", level="WARNING"):
                self.assertEqual(server.parse_keep_days(raw), 30, raw)
        self.assertEqual(server.parse_keep_days("7"), 7)
        self.assertEqual(server.parse_keep_days("1"), 1)

    def test_nonpositive_keep_days_never_deletes_today_or_yesterday(self):
        for raw in ("-1", "0"):
            for f in self.bdir.glob("*.db"):
                f.unlink()
            for n in ("2026-12-15-0400", "2026-12-15-1030", "2026-12-14-0400", "2026-12-14-2200"):
                self.touch(f"babycare-{n}.db")
            saved = server.BACKUP_KEEP_DAYS
            try:
                with self.assertLogs("babycare", level="WARNING"):
                    server.BACKUP_KEEP_DAYS = server.parse_keep_days(raw)
                server.prune_db_backups()
            finally:
                server.BACKUP_KEEP_DAYS = saved
            self.assertEqual(len(self.names()), 4, raw)

    def test_premigrate_uses_backup_dir(self):
        server.DB_PATH.unlink()
        with self.db() as c:  # 데이터가 있는 v0 DB → 마이그레이션 전 premigrate 백업
            c.executescript(server.SCHEMA)
            c.execute("INSERT INTO episodes(started_on) VALUES ('2026-12-01')")
            c.commit()
        server.init_db()
        self.assertEqual(len(list(self.bdir.glob("babycare-premigrate-*.db"))), 1)


class PhotoBackupTest(BackupBase):
    def setUp(self):
        super().setUp()
        server.PHOTO_DIR.mkdir()
        self.pdst = self.bdir / "photos"

    def src(self, n, data=b"img"):
        (server.PHOTO_DIR / pid(n)).write_bytes(data)

    def db_rows(self, *names):  # 가짜 DB 의 photos 표 (실제 스키마 대신 filename 열만)
        with self.db() as c:
            c.execute("DROP TABLE IF EXISTS photos")
            c.execute("CREATE TABLE photos(filename TEXT)")
            c.executemany("INSERT INTO photos VALUES (?)", [(n,) for n in names])
            c.commit()

    def test_incremental_copy(self):
        self.src(1, b"one")
        (server.PHOTO_DIR / (pid(2) + ".tmp")).write_bytes(b"t")   # .tmp 제외
        (server.PHOTO_DIR / "note.jpg").write_bytes(b"n")          # 이름 형식 불일치 제외
        server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(1)])
        self.assertEqual((self.pdst / pid(1)).read_bytes(), b"one")
        mt = (self.pdst / pid(1)).stat().st_mtime
        (self.pdst / pid(1)).write_bytes(b"marker")  # 다시 돌려도 덮어쓰지 않는다
        os.utime(self.pdst / pid(1), (mt, mt))
        self.src(3)
        server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(1), pid(3)])
        self.assertEqual((self.pdst / pid(1)).read_bytes(), b"marker")
        self.assertEqual(self.names(self.pdst / "deleted") if (self.pdst / "deleted").exists() else [], [])

    def test_removed_photo_moves_to_deleted_then_expires(self):
        self.src(1)
        self.src(2)
        server.backup_photos()
        old = time.time() - 40 * 86400
        os.utime(self.pdst / pid(1), (old, old))  # 복사본 mtime 이 오래돼도 옮긴 시각으로 갱신돼야 함
        (server.PHOTO_DIR / pid(1)).unlink()
        self.db_rows(pid(2))  # DB 에도 1번은 없음
        server.backup_photos()
        gone = self.pdst / "deleted"
        self.assertEqual(self.names(self.pdst), [pid(2)])
        self.assertEqual(self.names(gone), [pid(1)])
        self.assertGreater((gone / pid(1)).stat().st_mtime, time.time() - 60)
        server.backup_photos()  # 아직 만료 전이라 유지
        self.assertEqual(self.names(gone), [pid(1)])
        os.utime(gone / pid(1), (old, old))
        self.touch("keep.txt", gone)  # 형식이 다른 파일은 지우지 않는다
        os.utime(gone / "keep.txt", (old, old))
        server.backup_photos()
        self.assertEqual(self.names(gone), ["keep.txt"])

    def test_empty_source_dir_moves_nothing_while_db_references(self):
        for n in (1, 2, 3):
            self.src(n)
        self.db_rows(pid(1), pid(2), pid(3))
        server.backup_photos()
        for n in (1, 2, 3):
            (server.PHOTO_DIR / pid(n)).unlink()  # 폴더는 있지만 비었음
        server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(1), pid(2), pid(3)])
        self.assertEqual(self.names(self.pdst / "deleted"), [])

    def test_only_photos_gone_from_db_move(self):
        for n in (1, 2, 3):
            self.src(n)
        self.db_rows(pid(1), pid(2), pid(3))
        server.backup_photos()
        for n in (1, 2, 3):
            (server.PHOTO_DIR / pid(n)).unlink()
        self.db_rows(pid(2))  # 1·3 은 DB 에서도 삭제됨
        server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(2)])
        self.assertEqual(self.names(self.pdst / "deleted"), [pid(1), pid(3)])

    def test_db_query_failure_moves_nothing(self):
        self.src(1)
        self.db_rows(pid(1))
        server.backup_photos()
        (server.PHOTO_DIR / pid(1)).unlink()
        self.db_rows()
        with self.db() as c:
            c.execute("DROP TABLE photos")  # 조회 실패 상황
            c.commit()
        with self.assertLogs(server.log, level="WARNING") as cm:
            server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(1)])
        self.assertEqual(self.names(self.pdst / "deleted"), [])
        self.assertTrue(any("DB 조회 실패" in m for m in cm.output))
        server.DB_PATH.unlink()  # DB 파일 자체가 없어도 마찬가지
        with self.assertLogs(server.log, level="WARNING"):
            server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(1)])

    def test_missing_source_dir_moves_nothing(self):
        self.src(1)
        server.backup_photos()
        (server.PHOTO_DIR / pid(1)).unlink()
        server.PHOTO_DIR.rmdir()
        server.backup_photos()
        self.assertEqual(self.names(self.pdst), [pid(1)])

    def test_photo_failure_does_not_block_db_backup(self):
        orig = server.backup_photos
        def boom():
            raise OSError("disk")
        server.backup_photos = boom
        stop = server.threading.Event()
        try:
            def once(_t):  # 한 바퀴만 돌고 종료
                stop.set()
            stop.wait = once
            with self.assertLogs(server.log, level="ERROR") as cm:
                server.backup_loop(stop)
        finally:
            server.backup_photos = orig
        self.assertEqual(self.names(), ["babycare-2026-12-15-1030.db"])
        self.assertTrue(any("photo backup failed" in m for m in cm.output))

    def test_db_failure_does_not_block_photo_backup(self):
        self.src(1)
        orig = server.backup_once
        def boom():
            raise sqlite3.OperationalError("locked")
        server.backup_once = boom
        stop = server.threading.Event()
        stop.wait = lambda _t: stop.set()
        try:
            with self.assertLogs(server.log, level="ERROR"):
                server.backup_loop(stop)
        finally:
            server.backup_once = orig
        self.assertEqual(self.names(self.pdst), [pid(1)])


if __name__ == "__main__":
    unittest.main()
