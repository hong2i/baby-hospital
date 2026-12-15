"""app/server.py 테스트 (표준 라이브러리 unittest).  실행: python3 -m unittest discover -s tests"""
import base64
import http.client
import csv
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="babycare-import-"))
import server  # noqa: E402

AUTH = "Basic " + base64.b64encode(b"family:pw").decode()
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32


def day(offset=0):
    return (server.today() + timedelta(days=offset)).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self._saved = {k: getattr(server, k) for k in ("DATA_DIR", "DB_PATH", "PHOTO_DIR", "BACKUP_DIR", "APP_PASSWORD", "INGEST_TOKEN")}
        server.DATA_DIR, server.DB_PATH, server.PHOTO_DIR = d, d / "babycare.db", d / "photos"
        server.BACKUP_DIR = d / "backups"
        server.APP_PASSWORD, server.INGEST_TOKEN = "pw", "tok"

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(server, k, v)
        self.tmp.cleanup()

    def db(self):
        conn = sqlite3.connect(server.DB_PATH)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return closing(conn)


class ApiBase(Base):
    def setUp(self):
        super().setUp()
        server.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def raw(self, method, path, body=None, headers=None, auth=True):
        h = dict(headers or {})
        if auth:
            h.setdefault("Authorization", AUTH)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=body, headers=h)
        r = conn.getresponse()
        data = r.read()
        conn.close()
        return r.status, r, data

    def api(self, method, path, obj=None, **kw):
        body = None if obj is None else json.dumps(obj).encode()
        h = {"Content-Type": "application/json"} if obj is not None else {}
        st, _, data = self.raw(method, path, body, h, **kw)
        return st, (json.loads(data) if data[:1] in (b"{", b"[") else data)

    def ok(self, method, path, obj=None, status=None):
        st, d = self.api(method, path, obj)
        self.assertIn(st, (status,) if status else (200, 201), (path, st, d))
        return d

    # -- 데이터 만들기
    def child(self, name):
        return self.ok("POST", "/api/children", {"name": name})["id"]

    def episode(self, cid, symptoms=(1,), started=-3, recovered=None):
        b = {"child_id": cid, "started_on": day(started), "symptom_ids": list(symptoms)}
        if recovered is not None:
            b["recovered_on"] = day(recovered)
        return self.ok("POST", "/api/episodes", b)["id"]

    def visit(self, eid, offset=-1, hospital="튼튼소아과", **kw):
        return self.ok("POST", "/api/visits", {"episode_id": eid, "visited_on": day(offset),
                                               "hospital": hospital, **kw})["id"]

    def state(self):
        return self.ok("GET", "/api/state")

    def first_child(self):
        return self.state()["children"][0]["id"]


class MigrationTest(Base):
    def make_old_db(self):
        with self.db() as c:
            c.executescript(server.SCHEMA)  # c443e8d 의 v0 스키마 (이번 작업에서 바꾸지 않음)
            c.executemany("INSERT INTO symptom_types(name, sort) VALUES (?, ?)", [("열", 0), ("기침", 1)])
            c.execute("INSERT INTO episodes(id, started_on, recovered_on) VALUES (1, '2026-01-01', '2026-01-05')")
            c.execute("INSERT INTO episodes(id, started_on) VALUES (2, '2026-02-01')")
            c.executemany("INSERT INTO episode_symptoms VALUES (?, ?)", [(1, 1), (1, 2), (2, 1)])
            c.executemany("INSERT INTO visits(id, episode_id, visited_on, hospital, cost) VALUES (?, ?, ?, ?, ?)",
                          [(1, 1, "2026-01-02", "A소아과", 3000), (2, 1, "2026-01-04", "B의원", None),
                           (3, 2, "2026-02-02", "A소아과", 5000)])
            c.execute("INSERT INTO payments(received_at, paid_on, merchant, amount, category, status, visit_id, raw_hash, raw_text) "
                      "VALUES ('t', '2026-01-02', 'A소아과', 3000, '병원', 'linked', 1, 'h1', 'x')")
            c.execute("INSERT INTO payments(received_at, paid_on, merchant, amount, category, raw_hash, raw_text) "
                      "VALUES ('t', '2026-02-03', '약국', 1000, '약국', 'h2', 'y')")
            c.commit()

    def counts(self):
        with self.db() as c:
            return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("episodes", "visits", "payments", "episode_symptoms", "children")}

    def test_old_db_migrates_and_is_idempotent(self):
        self.make_old_db()
        server.init_db()
        c1 = self.counts()
        self.assertEqual(c1, {"episodes": 2, "visits": 3, "payments": 2, "episode_symptoms": 3, "children": 1})
        with self.db() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], server.SCHEMA_VERSION)
            kids = c.execute("SELECT id, name FROM children").fetchall()
            self.assertEqual([k["name"] for k in kids], ["아이1"])
            self.assertEqual({r[0] for r in c.execute("SELECT child_id FROM episodes")}, {kids[0]["id"]})
            self.assertEqual(c.execute("SELECT child_id FROM payments WHERE id = 1").fetchone()[0], kids[0]["id"])
            self.assertIsNone(c.execute("SELECT child_id FROM payments WHERE id = 2").fetchone()[0])
            # visits/episode_symptoms 의 FK 가 여전히 episodes 를 가리키고 CASCADE 가 동작한다
            self.assertIn("episodes", {r["table"] for r in c.execute("PRAGMA foreign_key_list(visits)")})
            self.assertIn("episodes", {r["table"] for r in c.execute("PRAGMA foreign_key_list(episode_symptoms)")})
            self.assertEqual(c.execute("PRAGMA foreign_key_check").fetchall(), [])
            c.execute("DELETE FROM episodes WHERE id = 2")
            self.assertEqual(c.execute("SELECT COUNT(*) FROM visits").fetchone()[0], 2)
            c.rollback()
            c.execute("INSERT INTO payments(received_at, paid_on, amount, category, status, raw_hash, raw_text) "
                      "VALUES ('t', 'd', 1, '병원', 'not_child', 'h3', 'z')")  # CHECK 확장 확인
            c.rollback()
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)
        server.init_db()  # 재실행
        self.assertEqual(self.counts(), c1)
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)

    def test_fresh_db_gets_default_child(self):
        server.init_db()
        with self.db() as c:
            self.assertEqual([r["name"] for r in c.execute("SELECT name FROM children")], ["아이1"])
            self.assertEqual(c.execute("SELECT COUNT(*) FROM settings").fetchone()[0], 2)
        self.assertFalse((server.DATA_DIR / "backups").exists())


class LoginTest(ApiBase):
    def setUp(self):
        super().setUp()
        server._fails.clear()

    def login(self, pw="pw", user="family", nxt=None):
        f = {"username": user, "password": pw}
        if nxt is not None:
            f["next"] = nxt
        from urllib.parse import urlencode
        return self.raw("POST", "/login", urlencode(f).encode(),
                        {"Content-Type": "application/x-www-form-urlencoded"}, auth=False)

    def session(self):
        st, r, _ = self.login()
        self.assertEqual(st, 303)
        return r.getheader("Set-Cookie").split(";")[0]

    def test_login_success_cookie_attrs(self):
        st, r, _ = self.login()
        self.assertEqual((st, r.getheader("Location")), (303, "/"))
        c = r.getheader("Set-Cookie")
        self.assertIn("HttpOnly", c)
        self.assertIn("SameSite=Lax", c)
        self.assertIn("Path=/", c)
        self.assertIn(f"Max-Age={server.SESSION_DAYS * 86400}", c)
        self.assertNotIn("Secure", c)
        token = c.split(";")[0].split("=", 1)[1]
        with self.db() as d:  # 원문이 아닌 해시만 저장
            self.assertEqual(d.execute("SELECT token_hash FROM sessions").fetchone()[0], server._hash(token))

    def test_login_page_and_next(self):
        st, r, body = self.raw("GET", "/login?next=/x", auth=False)
        self.assertEqual(st, 200)
        self.assertIn(b'name="username"', body)
        self.assertIn(b'autocomplete="current-password"', body)
        self.assertEqual(self.login(nxt="/a?b=1")[1].getheader("Location"), "/a?b=1")
        for bad in ("//evil.com", "http://evil.com", "/\\evil", "x"):
            self.assertEqual(self.login(nxt=bad)[1].getheader("Location"), "/")

    def test_login_fail(self):
        st, r, body = self.login("wrong")
        self.assertEqual(st, 401)
        self.assertIsNone(r.getheader("Set-Cookie"))
        self.assertIn("맞지 않아요".encode(), body)
        self.assertEqual(self.login(user="other")[0], 401)

    def test_cookie_access_api_and_photo(self):
        ck = self.session()
        h = {"Cookie": ck}
        self.assertEqual(self.raw("GET", "/api/state", headers=h, auth=False)[0], 200)
        self.assertEqual(self.raw("GET", "/", headers=h, auth=False)[0], 200)
        with self.db() as d:
            d.execute("INSERT INTO episodes(child_id, started_on) VALUES (1, '2026-01-01')")
            d.execute("INSERT INTO visits(episode_id, visited_on, hospital) VALUES (1, '2026-01-01', 'h')")
            d.execute("INSERT INTO photos(visit_id, filename, mime, size) VALUES (1, ?, 'image/jpeg', 4)", ("a" * 32 + ".jpg",))
            d.commit()
        server.PHOTO_DIR.mkdir(exist_ok=True)
        (server.PHOTO_DIR / ("a" * 32 + ".jpg")).write_bytes(JPEG)
        self.assertEqual(self.raw("GET", "/api/photos/1", headers=h, auth=False)[0], 200)
        self.assertEqual(self.raw("GET", "/api/photos/1", auth=False)[0], 401)

    def test_unauthenticated(self):
        st, r, body = self.raw("GET", "/api/state", auth=False)
        self.assertEqual(st, 401)
        self.assertEqual(json.loads(body)["error"], "로그인이 필요해요")
        st, r, _ = self.raw("GET", "/", headers={"Accept": "text/html"}, auth=False)
        self.assertEqual((st, r.getheader("Location")), (302, "/login"))
        st, r, _ = self.raw("GET", "/x?a=1", headers={"Accept": "text/html"}, auth=False)
        self.assertEqual(r.getheader("Location"), "/login?next=%2Fx%3Fa%3D1")
        self.assertEqual(self.raw("GET", "/", headers={"Accept": "*/*"}, auth=False)[0], 401)
        self.assertEqual(self.raw("GET", "/app.css", auth=False)[0], 200)
        self.assertEqual(self.raw("GET", "/icon.svg", auth=False)[0], 200)
        self.assertEqual(self.raw("GET", "/manifest.webmanifest", auth=False)[0], 200)

    def test_never_www_authenticate(self):
        ck = {"Cookie": self.session()}
        for method, path, hdr, auth in (
                ("GET", "/api/state", {}, False), ("GET", "/", {"Accept": "text/html"}, False),
                ("GET", "/api/state", {"Authorization": "Basic Zm9vOmJhcg=="}, False),
                ("GET", "/api/state", {"Authorization": "Bearer x"}, False),
                ("POST", "/api/ingest/payment", {}, False), ("GET", "/login", {}, False),
                ("GET", "/api/state", ck, False), ("GET", "/healthz", {}, False)):
            r = self.raw(method, path, b"{}" if method == "POST" else None, hdr, auth=auth)[1]
            self.assertIsNone(r.getheader("WWW-Authenticate"), path)
        self.login("bad")
        self.assertIsNone(self.raw("GET", "/api/state", auth=False)[1].getheader("WWW-Authenticate"))

    def test_basic_and_ingest_still_work(self):
        self.assertEqual(self.raw("GET", "/api/state")[0], 200)
        st, _, _ = self.raw("POST", "/api/ingest/payment", json.dumps({"text": "x"}).encode(),
                            {"Content-Type": "application/json", "Authorization": "Bearer tok"}, auth=False)
        self.assertNotEqual(st, 401)
        self.assertEqual(self.raw("POST", "/api/ingest/payment", b"{}", {"Content-Type": "application/json",
                                  "Authorization": "Bearer bad"}, auth=False)[0], 401)

    def test_lockout(self):
        for _ in range(4):
            self.assertEqual(self.login("bad")[0], 401)
        self.assertEqual(self.login("bad")[0], 429)
        st, _, body = self.login("pw")  # 맞는 비밀번호도 잠금 중에는 거부
        self.assertEqual(st, 429)
        self.assertIn("5분".encode(), body)
        bad = {"Authorization": "Basic " + base64.b64encode(b"family:pw").decode()}
        self.assertEqual(self.raw("GET", "/api/state", headers=bad, auth=False)[0], 429)
        server._fails.clear()
        self.assertEqual(self.login("pw")[0], 303)

    def test_basic_failures_lock(self):
        bad = {"Authorization": "Basic " + base64.b64encode(b"family:no").decode()}
        for _ in range(5):
            self.assertEqual(self.raw("GET", "/api/state", headers=bad, auth=False)[0] in (401, 429), True)
        self.assertEqual(self.login("pw")[0], 429)

    def test_logout(self):
        ck = self.session()
        h = {"Cookie": ck}
        st, r, _ = self.raw("POST", "/logout", headers=h, auth=False)
        self.assertEqual((st, r.getheader("Location")), (303, "/login"))
        self.assertIn("Max-Age=0", r.getheader("Set-Cookie"))
        self.assertEqual(self.raw("GET", "/api/state", headers=h, auth=False)[0], 401)
        with self.db() as d:
            self.assertEqual(d.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)

    def test_session_survives_restart_and_expiry(self):
        ck = self.session()
        self.httpd.shutdown()
        self.httpd.server_close()
        server.init_db()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]
        self.assertEqual(self.raw("GET", "/api/state", headers={"Cookie": ck}, auth=False)[0], 200)
        with self.db() as d:
            d.execute("UPDATE sessions SET expires_at = 1")
            d.commit()
        self.assertEqual(self.raw("GET", "/api/state", headers={"Cookie": ck}, auth=False)[0], 401)

    def test_sliding_renewal_once_a_day(self):
        ck = self.session()
        h = {"Cookie": ck}
        self.assertIsNone(self.raw("GET", "/api/state", headers=h, auth=False)[1].getheader("Set-Cookie"))
        with self.db() as d:
            d.execute("UPDATE sessions SET last_seen = last_seen - 90000")
            d.commit()
        r = self.raw("GET", "/api/state", headers=h, auth=False)[1]
        self.assertIn("Max-Age=", r.getheader("Set-Cookie"))
        self.assertIsNone(self.raw("GET", "/api/state", headers=h, auth=False)[1].getheader("Set-Cookie"))

    def test_v1_db_upgrades_with_backup(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        with self.db() as d:
            d.execute("DROP TABLE sessions")
            d.execute("PRAGMA user_version = 1")
            d.execute("INSERT INTO episodes(child_id, started_on) VALUES (1, '2026-01-01')")
            d.commit()
        server.init_db()
        with self.db() as d:
            self.assertEqual(d.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
            self.assertEqual(d.execute("PRAGMA user_version").fetchone()[0], server.SCHEMA_VERSION)
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)  # tearDown 용
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def test_no_password_is_open(self):
        server.APP_PASSWORD = ""
        self.assertEqual(self.raw("GET", "/api/state", auth=False)[0], 200)
        st, r, _ = self.raw("GET", "/login", auth=False)
        self.assertEqual((st, r.getheader("Location")), (302, "/"))
        self.assertEqual(self.raw("POST", "/login", b"", {"Content-Type": "application/x-www-form-urlencoded"},
                                  auth=False)[0], 303)


class PureLogicTest(unittest.TestCase):
    T = server.today()

    def ep(self, started=-2, recovered=None):
        return {"started_on": (self.T + timedelta(days=started)).isoformat(),
                "recovered_on": recovered}

    def vs(self, *statuses):
        return [{"id": i, "visited_on": (self.T - timedelta(days=9 - i)).isoformat(), "symptom_status": s}
                for i, s in enumerate(statuses)]

    def warn(self, ep, visits, days=5, n=3):
        return server.improvement_warning(ep, visits, self.T, days, n)

    def test_warning_rule(self):
        self.assertFalse(self.warn(self.ep(started=-4), []))                      # 5일째, 기록 없음 → 호전 경고 아님(기록 권유)
        self.assertFalse(self.warn(self.ep(started=-3), self.vs(None)))           # 4일째, 방문 1
        self.assertFalse(self.warn(self.ep(started=-1), self.vs(None, None, None)))  # 방문 3회, 변화 기록 없음
        self.assertFalse(self.warn(self.ep(started=-4), self.vs("worse", "better")))  # 최근 기록 better
        self.assertFalse(self.warn(self.ep(started=-4), self.vs("better", None)))     # 기록된 것 중 최근이 better
        self.assertTrue(self.warn(self.ep(started=-4), self.vs("better", "same")))
        self.assertTrue(self.warn(self.ep(started=-4), self.vs("better", "worse")))
        self.assertFalse(self.warn(self.ep(started=-10, recovered=self.T.isoformat()), []))  # 회복함
        self.assertFalse(self.warn(self.ep(started=-4), [], days=6))              # 설정 값 반영

    def test_status_no_record_vs_no_improve(self):  # item 6
        st = lambda ep, vs, **k: server.improvement_status(ep, vs, self.T, k.get("days", 5), 3)
        self.assertEqual(st(self.ep(started=-4), []), "no_record")
        self.assertEqual(st(self.ep(started=-1), self.vs(None, None, None)), "no_record")
        self.assertEqual(st(self.ep(started=-4), self.vs("same")), "no_improve")
        self.assertEqual(st(self.ep(started=-4), self.vs("same", None)), "no_improve")
        self.assertIsNone(st(self.ep(started=-4), self.vs("worse", "better")))
        self.assertIsNone(st(self.ep(started=-3), []))                              # 기준 미달
        self.assertIsNone(st(self.ep(started=-10, recovered=self.T.isoformat()), []))

    def test_gaps_and_summary_averages(self):  # items 2, 4 (순수 함수)
        e = lambda i, s, r, n=1, sy=(1,): {"id": i, "started_on": s, "recovered_on": r, "ongoing": r is None,
                                          "days_sick": 3, "visit_count": n, "symptom_ids": list(sy), "visits": []}
        eps = [e(1, "2026-01-01", "2026-01-05", 2), e(2, "2026-01-15", "2026-01-20", 4),
               e(3, "2026-01-20", "2026-01-25"),            # 앞 회복일과 같은 날 시작 → 겹침, 제외
               e(4, "2026-03-01", None, 0),                 # 진행 중, 앞(3)은 2026-01-25 회복 → 35일
               e(5, "2026-04-01", None, 0)]                 # 앞(4)이 진행 중 → 1/25 회복일은 이미 사용, 제외
        sm = server.child_summary(eps, {1: "열"})
        self.assertEqual(sm["avg_visits"], 2.3)  # (2+4+1)/3 : 진행 중(0회) 제외
        self.assertEqual(sm["by_symptom"][0]["avg_visits"], 2.3)
        self.assertEqual(sm["recurrence"]["count"], 2)  # 1→2 (10일), 3→4 (35일)
        self.assertEqual(sm["recurrence"]["last"], {"days": 35, "from": "2026-01-25", "to": "2026-03-01"})
        self.assertEqual(sm["recurrence"]["avg_days"], 22.5)
        self.assertEqual(sm["by_symptom"][0]["avg_gap_days"], 22.5)
        only = server.child_summary([e(1, "2026-01-01", None, 0)], {1: "열"})
        self.assertIsNone(only["avg_visits"])
        self.assertIsNone(only["by_symptom"][0]["avg_visits"])
        self.assertIsNone(only["recurrence"]["last"])
        self.assertIsNone(only["recurrence"]["avg_days"])

    def test_gaps_nested_episode(self):  # 긴 기록 안의 짧은 기록: 긴 쪽 회복일 기준
        e = lambda i, s, r: {"id": i, "started_on": s, "recovered_on": r}
        g = server._gaps([e(1, "2026-01-01", "2026-01-20"), e(2, "2026-01-05", "2026-01-07"),
                          e(3, "2026-01-25", None)])
        self.assertEqual(g, [{"days": 5, "from": "2026-01-20", "to": "2026-01-25"}])

    def test_gaps_recovery_used_once(self):  # 한 회복일은 간격 하나만
        e = lambda i, s, r: {"id": i, "started_on": s, "recovered_on": r}
        g = server._gaps([e(1, "2026-01-01", "2026-01-05"), e(2, "2026-01-10", None),
                          e(3, "2026-01-12", "2026-01-15"), e(4, "2026-01-20", "2026-01-22")])
        self.assertEqual(g, [{"days": 5, "from": "2026-01-05", "to": "2026-01-10"},
                             {"days": 5, "from": "2026-01-15", "to": "2026-01-20"}])


class ApiTest(ApiBase):
    def test_auth_required(self):
        self.assertEqual(self.raw("GET", "/api/state", auth=False)[0], 401)
        self.assertEqual(self.raw("GET", "/api/children", auth=False)[0], 401)
        self.assertEqual(self.raw("GET", "/healthz", auth=False)[0], 200)
        self.assertEqual(self.raw("POST", "/api/ingest/payment", b"{}", {"Content-Type": "application/json"}, auth=False)[0], 401)

    def test_children_settings(self):
        a = self.first_child()
        self.assertEqual(self.state()["children"][0]["name"], "아이1")
        b = self.ok("PATCH", f"/api/children/{a}", {"name": "하준", "birth_date": "2024-05-01", "color": "#ff0000"})
        self.assertEqual((b["name"], b["birth_date"], b["color"]), ("하준", "2024-05-01", "#ff0000"))
        self.assertEqual(self.api("PATCH", f"/api/children/{a}", {"color": "red"})[0], 400)
        self.assertEqual(self.api("DELETE", f"/api/children/{a}")[0], 405)  # 하드 삭제 없음
        self.ok("PATCH", f"/api/children/{a}", {"archived": True})
        self.assertEqual(self.state()["children"][0]["archived"], 1)
        self.assertEqual(self.ok("GET", "/api/settings"), {"warn_days": 5, "warn_visits": 3})
        self.assertEqual(self.ok("PATCH", "/api/settings", {"warn_days": 7})["warn_days"], 7)
        self.assertEqual(self.api("PATCH", "/api/settings", {"warn_days": 0})[0], 400)
        self.assertEqual(self.api("PATCH", "/api/settings", {"x": 1})[0], 400)
        # child_id 없이/없는 아이로 에피소드 생성 불가
        for cid in (None, 999):
            st, _ = self.api("POST", "/api/episodes", {"child_id": cid, "started_on": day(), "symptom_ids": [1]})
            self.assertEqual(st, 400)

    def test_per_child_aggregation_not_mixed(self):
        a, b = self.first_child(), self.child("둘째")
        ea = self.episode(a, [1], started=-10, recovered=-6)
        eb = self.episode(b, [1], started=-4)
        self.visit(ea, -9, cost=3000)
        self.visit(ea, -8, cost=2000)
        self.visit(eb, -2, cost=7000)
        st = self.state()
        ch = {c["id"]: c["summary"] for c in st["children"]}
        self.assertEqual((ch[a]["episode_count"], ch[a]["visit_count"], ch[a]["total_cost"], ch[a]["ongoing_count"]), (1, 2, 5000, 0))
        self.assertEqual((ch[b]["episode_count"], ch[b]["visit_count"], ch[b]["total_cost"], ch[b]["ongoing_count"]), (1, 1, 7000, 1))
        self.assertEqual(ch[a]["avg_days_sick"], 5.0)
        self.assertIsNone(ch[b]["avg_days_sick"])
        self.assertEqual(ch[a]["by_symptom"][0]["avg_visits"], 2.0)
        self.assertIsNone(ch[b]["by_symptom"][0]["avg_visits"])  # b 는 진행 중뿐 → 평균 없음(–)
        eps = {e["id"]: e for e in st["episodes"]}
        self.assertEqual((eps[ea]["child_id"], eps[eb]["child_id"]), (a, b))
        self.assertEqual((eps[ea]["days_sick"], eps[ea]["visit_count"]), (5, 2))

    def test_visit_fields_flow_warning_and_prescriptions(self):
        a = self.first_child()
        e = self.episode(a, [1], started=-5)
        v1 = self.visit(e, -4, hospital="A의원", symptom_status="same",
                        prescriptions=[{"name": "시럽", "days": 3, "effect": "not_worked"}])
        v2 = self.visit(e, -1, hospital="B의원", switch_reason="no_effect", switch_note="안 들음",
                        prescriptions=[{"name": "항생제", "days": 5, "effect": "worked"}])
        self.visit(e, 0, hospital="B의원")
        ep = self.state()["episodes"][0]
        self.assertEqual(ep["hospital_flow"], [{"hospital": "A의원", "visits": 1, "switch_reason": None},
                                               {"hospital": "B의원", "visits": 2, "switch_reason": "no_effect"}])
        self.assertTrue(ep["warning"])
        self.assertEqual(ep["warning_message"], server.WARN_MESSAGE)
        self.assertEqual([p["name"] for p in ep["prescriptions"]], ["시럽", "항생제"])
        self.ok("PATCH", f"/api/visits/{v2}", {"symptom_status": "better", "prescriptions": []})  # 목록 교체
        self.ok("PATCH", f"/api/visits/{v1}", {"symptom_status": "worse"})
        ep = self.state()["episodes"][0]
        self.assertEqual([p["name"] for p in ep["prescriptions"]], ["시럽"])
        self.assertFalse(ep["warning"])  # 기록된 마지막(v2)이 better
        self.assertEqual(self.api("POST", "/api/visits", {"episode_id": e, "visited_on": day(), "hospital": "x",
                                                         "symptom_status": "great"})[0], 400)

    def test_avg_excludes_ongoing_api(self):  # item 2
        a = self.first_child()
        done = self.episode(a, [1], started=-10, recovered=-6)
        self.visit(done, -9); self.visit(done, -8)
        live = self.episode(a, [1], started=-2)  # 진행 중, 방문 0
        sm = self.state()["children"][0]["summary"]
        self.assertEqual(sm["avg_visits"], 2.0)
        self.assertEqual(sm["by_symptom"][0]["avg_visits"], 2.0)
        self.assertEqual(sm["by_symptom"][0]["episodes"], 2)
        self.visit(live, -1)
        self.ok("PATCH", f"/api/episodes/{live}", {"recovered_on": day()})
        self.assertEqual(self.state()["children"][0]["summary"]["avg_visits"], 1.5)

    def test_recovery_not_before_last_visit(self):  # item 3
        a = self.first_child()
        e = self.episode(a, [1], started=-10)
        self.visit(e, -5)
        self.visit(e, -3)
        st, d = self.api("PATCH", f"/api/episodes/{e}", {"recovered_on": day(-4)})
        self.assertEqual(st, 400)
        self.assertIn("방문 기록이 있어요", d["error"])
        self.assertIn("회복일은 그 이후", d["error"])
        self.ok("PATCH", f"/api/episodes/{e}", {"recovered_on": day(-3)})  # 같은 날 허용
        self.ok("PATCH", f"/api/episodes/{e}", {"note": "메모"})            # 회복일을 안 건드리면 통과
        # 회복 뒤 날짜로 방문 추가/이동 불가
        st, d = self.api("POST", "/api/visits", {"episode_id": e, "visited_on": day(-2), "hospital": "x"})
        self.assertEqual(st, 400)
        self.assertIn("회복", d["error"])
        e2 = self.episode(a, [1], started=-10)
        v = self.visit(e2, -1)
        self.ok("PATCH", f"/api/episodes/{e2}", {"recovered_on": day(0)})
        self.assertEqual(self.api("PATCH", f"/api/visits/{v}", {"episode_id": e, "visited_on": day(-1)})[0], 400)
        self.ok("PATCH", f"/api/visits/{v}", {"cost": 100})  # 날짜 그대로면 수정 가능
        # 결제 알림으로 회복한 아픔에 방문 추가 불가
        with self.db() as c:
            c.execute("INSERT INTO payments(received_at, paid_on, merchant, amount, category, raw_hash, raw_text) "
                      "VALUES ('t', ?, '튼튼소아과', 3000, '병원', 'hx', 'x')", (day(-1),))
            pid = c.execute("SELECT id FROM payments").fetchone()[0]
            c.commit()
        self.assertEqual(self.api("POST", f"/api/payments/{pid}/link", {"child_id": a, "episode_id": e})[0], 400)

    def test_recurrence_in_state(self):  # item 4
        a = self.first_child()
        self.episode(a, [1], started=-30, recovered=-25)
        self.episode(a, [1], started=-10, recovered=-5)   # 간격 15일
        self.episode(a, [2], started=-2)
        r = self.state()["children"][0]["summary"]["recurrence"]
        self.assertEqual((r["count"], r["avg_days"]), (2, 9.0))  # -25→-10: 15일, -5→-2: 3일
        self.assertEqual(r["last"], {"days": 3, "from": day(-5), "to": day(-2)})

    def test_warning_status_api(self):  # item 6
        a = self.first_child()
        e = self.episode(a, [1], started=-5)
        ep = self.state()["episodes"][0]
        self.assertEqual((ep["warning_status"], ep["warning"]), ("no_record", False))
        self.assertEqual(ep["warning_message"], server.NO_RECORD_MESSAGE)
        self.assertNotIn("병원", server.NO_RECORD_MESSAGE)
        self.visit(e, -1, symptom_status="same")
        ep = self.state()["episodes"][0]
        self.assertEqual((ep["warning_status"], ep["warning"]), ("no_improve", True))
        self.assertEqual(ep["warning_message"], server.WARN_MESSAGE)
        self.visit(e, 0, symptom_status="better")
        ep = self.state()["episodes"][0]
        self.assertEqual((ep["warning_status"], ep["warning"], ep["warning_message"]), (None, False, None))

    def test_csv_new_columns(self):  # item 7
        a = self.first_child()
        e = self.episode(a, [1, 2], started=-5)
        self.visit(e, -3, hospital="A의원", symptom_status="same", note='메모, "쉼표"\n줄바꿈',
                   prescriptions=[{"name": "시럽, 딸기", "days": 3, "effect": "not_worked"}])
        self.visit(e, -1, hospital="B의원", symptom_status="better", switch_reason="no_effect",
                   switch_note="안 들음; 옮김",
                   prescriptions=[{"name": "항생제", "days": 5, "effect": "worked"}, {"name": "해열제", "effect": "unknown"}])
        self.episode(a, [1], started=-1)  # 방문 없는 에피소드도 한 줄
        st, _, data = self.raw("GET", "/api/export.csv")
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual(rows[0][-3:], ["증상변화", "처방약(효과)", "병원변경이유"])
        self.assertTrue(all(len(r) == len(rows[0]) for r in rows))
        r1, r2 = rows[1], rows[2]
        self.assertEqual(r1[10], '메모, "쉼표"\n줄바꿈')
        self.assertEqual(r1[-3:], ["그대로", "시럽, 딸기 3일(안 들음)", ""])
        self.assertEqual(r2[-3:], ["나아짐", "항생제 5일(들음); 해열제(모름)", "약 안 들음 안 들음; 옮김"])
        self.assertEqual(rows[3][-3:], ["", "", ""])

    def test_monthly_visits(self):  # item 8
        a, b = self.first_child(), self.child("둘째")
        e = self.episode(a, [1], started=-100)
        self.visit(e, -90); self.visit(e, -89); self.visit(e, -1)
        self.visit(self.episode(b, [1], started=-3), -1)
        ch = {c["id"]: c["summary"]["monthly_visits"] for c in self.state()["children"]}
        m = lambda off: day(off)[:7]
        exp = {}
        for off in (-90, -89, -1):
            exp[m(off)] = exp.get(m(off), 0) + 1
        self.assertEqual(ch[a], [{"month": k, "count": n} for k, n in sorted(exp.items())])
        self.assertEqual(ch[b], [{"month": m(-1), "count": 1}])  # 아이별로 분리

    def test_visits_by_date_available_for_period_filter(self):  # item 9: 클라이언트가 쓰는 방문 날짜 데이터
        a = self.first_child()
        e = self.episode(a, [1], started=-400, recovered=-1)
        self.visit(e, -399); self.visit(e, -2)
        ep = self.state()["episodes"][0]
        self.assertEqual([v["visited_on"] for v in ep["visits"]], [day(-399), day(-2)])
        self.assertEqual(ep["started_on"], day(-400))

    def test_similar_same_vs_other_child(self):
        a, b = self.first_child(), self.child("둘째")
        sym = lambda n: self.ok("POST", "/api/symptoms", {"name": n})["id"]
        s2, s3 = sym("기침x"), sym("콧물x")
        past2 = self.episode(a, [1, s2], started=-60, recovered=-55)   # 겹침 2
        past1 = self.episode(a, [1], started=-30, recovered=-27)        # 겹침 1 (더 최근)
        self.episode(a, [s3], started=-20, recovered=-18)               # 겹침 0
        other = self.episode(b, [1, s2], started=-40, recovered=-35)
        cur = self.episode(a, [1, s2], started=-1)
        v = self.visit(past2, -59, hospital="X소아과",
                       prescriptions=[{"name": "약A", "effect": "worked"}, {"name": "약B", "effect": "not_worked"}])
        self.visit(past2, -57, hospital="Y의원", switch_reason="no_improve")
        r = self.ok("GET", f"/api/episodes/{cur}/similar")
        self.assertEqual([x["episode_id"] for x in r["same_child"]], [past2, past1])
        self.assertEqual([x["episode_id"] for x in r["other_children"]], [other])
        self.assertEqual(r["other_children"][0]["child_name"], "둘째")
        top = r["same_child"][0]
        self.assertEqual((top["overlap"], top["days_sick"], top["visit_count"]), (2, 6, 2))
        self.assertEqual((top["worked"], top["not_worked"]), (["약A"], ["약B"]))
        self.assertEqual([f["hospital"] for f in top["hospital_flow"]], ["X소아과", "Y의원"])
        self.assertNotIn(cur, [x["episode_id"] for x in r["same_child"] + r["other_children"]])
        # 아이 둘째 기준으로 질의하면 same/other 가 뒤집힌다
        r2 = self.ok("GET", f"/api/similar?child_id={b}&symptom_ids={s2}")
        self.assertEqual([x["episode_id"] for x in r2["same_child"]], [other])
        self.assertEqual({x["episode_id"] for x in r2["other_children"]}, {past2, cur})
        self.assertEqual(self.api("GET", "/api/similar?child_id=x&symptom_ids=1")[0], 400)
        self.assertEqual(self.api("GET", f"/api/similar?child_id={a}")[0], 400)

    def test_similar_limit_five(self):
        a = self.first_child()
        for i in range(7):
            self.episode(a, [1], started=-100 + i * 5, recovered=-98 + i * 5)
        cur = self.episode(a, [1], started=-1)
        self.assertEqual(len(self.ok("GET", f"/api/episodes/{cur}/similar")["same_child"]), 5)

    def test_visit_copy(self):
        a, b = self.first_child(), self.child("둘째")
        ea = self.episode(a, [1], started=-3)
        v = self.visit(ea, -1, hospital="A소아과", diagnosis="감기", cost=4000, note="메모")
        # 둘째에게 진행 중인 아픔이 없으면 새로 만든다
        r = self.ok("POST", f"/api/visits/{v}/copy", {"child_id": b}, status=201)
        self.assertTrue(r["created_episode"])
        st = {e["id"]: e for e in self.state()["episodes"]}
        new = st[r["episode_id"]]
        self.assertEqual((new["child_id"], new["symptom_ids"]), (b, [1]))
        cv = new["visits"][0]
        self.assertEqual((cv["hospital"], cv["diagnosis"], cv["note"], cv["cost"]), ("A소아과", "감기", "메모", None))
        # 이제 진행 중인 아픔이 있으므로 거기에 붙는다
        r2 = self.ok("POST", f"/api/visits/{v}/copy", {"child_id": b}, status=201)
        self.assertFalse(r2["created_episode"])
        self.assertEqual(r2["episode_id"], r["episode_id"])
        self.assertEqual(self.api("POST", f"/api/visits/{v}/copy", {"child_id": a})[0], 400)

    def test_negative_content_length_400(self):
        v = self.visit(self.episode(self.first_child()))
        for path, ct in (("/api/children", "application/json"), (f"/api/visits/{v}/photos", "image/jpeg")):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            conn.putrequest("POST", path)
            for k, val in (("Authorization", AUTH), ("Content-Type", ct), ("Content-Length", "-5")):
                conn.putheader(k, val)
            conn.endheaders()
            self.assertEqual(conn.getresponse().status, 400, path)
            conn.close()

    def test_upload_nonexistent_visit_404_without_body(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", "/api/visits/999/photos")
        for k, val in (("Authorization", AUTH), ("Content-Type", "image/jpeg"), ("Content-Length", "1000")):
            conn.putheader(k, val)
        conn.endheaders()  # 본문은 보내지 않는다
        self.assertEqual(conn.getresponse().status, 404)
        conn.close()

    def test_csv_has_child_column(self):
        a, b = self.first_child(), self.child("둘째")
        self.visit(self.episode(b))
        st, _, data = self.raw("GET", "/api/export.csv")
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
        self.assertEqual(rows[0][:3], ["에피소드ID", "아이", "증상"])
        self.assertIn("둘째", [r[1] for r in rows[1:]])

    def test_visit_move_across_children_400(self):
        a, b = self.first_child(), self.child("둘째")
        ea, eb, ea2 = self.episode(a), self.episode(b), self.episode(a)
        v = self.visit(ea)
        self.assertEqual(self.api("PATCH", f"/api/visits/{v}", {"episode_id": eb})[0], 400)
        self.ok("PATCH", f"/api/visits/{v}", {"episode_id": ea2})  # 같은 아이 안에서는 가능

    def test_photos(self):
        a = self.first_child()
        e = self.episode(a)
        v = self.visit(e)
        up = lambda body, ct="image/jpeg": self.raw("POST", f"/api/visits/{v}/photos", body, {"Content-Type": ct})
        st, _, data = up(JPEG)
        self.assertEqual(st, 201, data)
        pid = json.loads(data)["id"]
        files = list(server.PHOTO_DIR.iterdir())
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0].name, r"^[0-9a-f]{32}\.jpg$")
        self.assertEqual(up(PNG, "image/png")[0], 201)
        self.assertEqual(up(WEBP, "image/webp")[0], 201)
        self.assertEqual(up(b"not an image at all", "image/jpeg")[0], 415)   # 매직 바이트 불일치
        self.assertEqual(up(PNG, "image/jpeg")[0], 415)                       # 선언과 실제가 다름
        self.assertEqual(up(JPEG, "text/plain")[0], 415)
        self.assertEqual(self.raw("POST", "/api/visits/999/photos", JPEG, {"Content-Type": "image/jpeg"})[0], 404)
        # 10MB 초과: 본문을 보내지 않아도 헤더만으로 413
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.putrequest("POST", f"/api/visits/{v}/photos")
        for k, val in (("Authorization", AUTH), ("Content-Type", "image/jpeg"),
                       ("Content-Length", str(server.MAX_PHOTO + 1))):
            conn.putheader(k, val)
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()
        self.assertEqual(len(list(server.PHOTO_DIR.iterdir())), 3)
        # 조회
        st, r, data = self.raw("GET", f"/api/photos/{pid}")
        self.assertEqual((st, data, r.getheader("Content-Type")), (200, JPEG, "image/jpeg"))
        self.assertIn("private", r.getheader("Cache-Control"))
        self.assertEqual(self.raw("GET", f"/api/photos/{pid}", auth=False)[0], 401)
        self.assertEqual(self.state()["episodes"][0]["photo_ids"][0], pid)
        # 경로 조작 / 숫자가 아닌 id
        for p in ("/api/photos/../x", "/api/photos/abc", "/api/photos/1%2F..%2Fx", "/api/photos/..%2F..%2Fetc",
                  "/api/photos/", "/api/photos/999"):
            self.assertEqual(self.raw("GET", p)[0], 404, p)
        self.assertEqual(self.raw("DELETE", "/api/photos/abc")[0], 404)
        # 삭제
        self.assertEqual(self.raw("DELETE", f"/api/photos/{pid}")[0], 200)
        self.assertEqual(self.raw("GET", f"/api/photos/{pid}")[0], 404)
        self.assertEqual(len(list(server.PHOTO_DIR.iterdir())), 2)
        # 방문 삭제 → 사진 파일도 삭제
        self.ok("DELETE", f"/api/visits/{v}")
        self.assertEqual(list(server.PHOTO_DIR.iterdir()), [])
        # 아픔 삭제 → 사진 파일도 삭제
        v2 = self.visit(e)
        self.raw("POST", f"/api/visits/{v2}/photos", PNG, {"Content-Type": "image/png"})
        self.assertEqual(len(list(server.PHOTO_DIR.iterdir())), 1)
        self.ok("DELETE", f"/api/episodes/{e}")
        self.assertEqual(list(server.PHOTO_DIR.iterdir()), [])

    def ingest(self, merchant="튼튼소아과의원", amount="4,200"):
        t = day()
        text = f"신한카드(1234)승인 홍*동 {amount}원(일시불){t[5:7]}/{t[8:10]} 10:23 {merchant}"
        st, _, data = self.raw("POST", "/api/ingest/payment", json.dumps({"text": text}).encode(),
                               {"Content-Type": "application/json", "Authorization": "Bearer tok"})
        return st, json.loads(data), text

    def test_payment_flow(self):
        a, b = self.first_child(), self.child("둘째")
        ea = self.episode(a, [1], started=-2)
        va = self.visit(ea, 0, hospital="튼튼소아과의원", cost=1000)  # 같은 날 방문이 있어도 자동 반영하지 않는다
        eb = self.episode(b, [1], started=-2)
        vb = self.visit(eb, 0, hospital="다른병원")
        st, r, text = self.ingest()
        self.assertEqual((st, r["result"]), (201, "pending"))
        self.assertEqual(self.ingest()[1]["result"], "duplicate")
        with self.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM visits").fetchone()[0], 2)
            self.assertEqual(c.execute("SELECT cost FROM visits WHERE id = ?", (va,)).fetchone()[0], 1000)
        pend = self.state()["pending_payments"]
        self.assertEqual(len(pend), 1)
        sug = {s["child_id"]: s for s in pend[0]["suggestion"]}
        self.assertEqual({v["id"] for v in sug[a]["visits"]}, {va})
        self.assertEqual({v["id"] for v in sug[b]["visits"]}, {vb})
        self.assertEqual(sug[a]["episodes"][0]["id"], ea)
        pid = r["payment_id"]
        # child_id 필수, 다른 아이의 방문/아픔은 거부
        self.assertEqual(self.api("POST", f"/api/payments/{pid}/link", {"visit_id": va})[0], 400)
        self.assertEqual(self.api("POST", f"/api/payments/{pid}/link", {"child_id": b, "visit_id": va})[0], 400)
        self.assertEqual(self.api("POST", f"/api/payments/{pid}/link", {"child_id": b, "episode_id": ea})[0], 400)
        self.assertEqual(len(self.state()["pending_payments"]), 1)
        # 올바른 아이의 방문에 합산
        self.ok("POST", f"/api/payments/{pid}/link", {"child_id": a, "visit_id": va})
        with self.db() as c:
            self.assertEqual(c.execute("SELECT cost FROM visits WHERE id = ?", (va,)).fetchone()[0], 5200)
            p = c.execute("SELECT status, child_id FROM payments WHERE id = ?", (pid,)).fetchone()
            self.assertEqual((p["status"], p["child_id"]), ("linked", a))
        self.assertEqual(self.api("POST", f"/api/payments/{pid}/link", {"child_id": a, "visit_id": va})[0], 409)
        # 아픔에 새 방문으로 등록
        pid2 = self.ingest("행복소아과", "8,000")[1]["payment_id"]
        r2 = self.ok("POST", f"/api/payments/{pid2}/link", {"child_id": b, "episode_id": eb})
        with self.db() as c:
            v = c.execute("SELECT episode_id, hospital, cost FROM visits WHERE id = ?", (r2["visit_id"],)).fetchone()
            self.assertEqual((v["episode_id"], v["hospital"], v["cost"]), (eb, "행복소아과", 8000))
        # 새 아픔으로 등록
        pid3 = self.ingest("새나라소아과", "9,000")[1]["payment_id"]
        r3 = self.ok("POST", f"/api/payments/{pid3}/link", {"child_id": b, "new_episode_symptom_ids": [1]})
        self.assertEqual({e["id"]: e["child_id"] for e in self.state()["episodes"]}[r3["episode_id"]], b)
        # 우리 아이 아님 / 무시
        pid4 = self.ingest("먼나라소아과", "1,100")[1]["payment_id"]
        self.ok("POST", f"/api/payments/{pid4}/not_child", {})
        with self.db() as c:
            self.assertEqual(c.execute("SELECT status FROM payments WHERE id = ?", (pid4,)).fetchone()[0], "not_child")
        self.assertEqual(self.api("POST", f"/api/payments/{pid4}/ignore", {})[0], 409)
        pid5 = self.ingest("무시소아과", "1,200")[1]["payment_id"]
        self.ok("POST", f"/api/payments/{pid5}/ignore", {})
        self.assertEqual(self.state()["pending_payments"], [])
        # 비병원 문자는 저장하지 않는다
        st, r, _ = self.ingest("스타벅스", "4,500")
        self.assertEqual(r["result"], "ignored")

    def test_episode_delete_returns_payments_to_pending(self):
        a = self.first_child()
        e = self.episode(a, [1], started=-2)
        v = self.visit(e, 0, hospital="튼튼소아과의원")
        pid = self.ingest()[1]["payment_id"]
        self.ok("POST", f"/api/payments/{pid}/link", {"child_id": a, "visit_id": v})
        self.ok("DELETE", f"/api/episodes/{e}")
        with self.db() as c:
            p = c.execute("SELECT status, visit_id, child_id FROM payments WHERE id = ?", (pid,)).fetchone()
        self.assertEqual((p["status"], p["visit_id"], p["child_id"]), ("pending", None, None))
        self.assertEqual([x["id"] for x in self.state()["pending_payments"]], [pid])


if __name__ == "__main__":
    unittest.main()
