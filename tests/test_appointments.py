"""예약 진료 + .ics (스키마 v6). 실행: python3 -m unittest tests.test_appointments -v
앞쪽(ICS·마이그레이션·검증·핸들러)은 소켓 없이 server 함수를 직접 부른다. 맨 아래 ApiTest 만 서버를 띄운다."""
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `-m unittest tests.test_appointments` 로도 실행되게
from test_server import ApiBase, Base, day, server  # noqa: E402

NOW = datetime(2026, 12, 15, 1, 2, 3, tzinfo=timezone.utc)


def appt(**kw):
    a = {"id": 7, "child_id": 1, "episode_id": None, "on_date": "2026-12-20", "at_time": "14:30",
         "hospital": "튼튼소아과", "memo": ""}
    a.update(kw)
    return a


def ics(a=None, name="하늘"):
    return server.build_ics(a or appt(), name, NOW).decode("utf-8")


def unfold(text):
    return text.replace("\r\n ", "").split("\r\n")


class IcsTest(unittest.TestCase):
    def test_crlf_and_required_fields(self):
        out = ics()
        self.assertTrue(out.startswith("BEGIN:VCALENDAR\r\n") and out.endswith("END:VCALENDAR\r\n"))
        self.assertNotIn("\n", out.replace("\r\n", ""))  # LF 단독 줄바꿈 없음
        for want in ("VERSION:2.0", "PRODID:-//baby-hospital//appointment//KO", "UID:appt-7@baby-hospital",
                     "DTSTAMP:20261215T010203Z", "SUMMARY:병원 예약(하늘)", "LOCATION:튼튼소아과"):
            self.assertIn(want, unfold(out))

    def test_timed_event_is_converted_to_utc_with_one_hour(self):
        lines = unfold(ics())  # LOCAL_TZ = +9 → 14:30 KST = 05:30Z
        self.assertIn("DTSTART:20261220T053000Z", lines)
        self.assertIn("DTEND:20261220T063000Z", lines)
        self.assertIn("TRIGGER:-PT2H", lines)

    def test_utc_conversion_follows_local_tz(self):
        saved = server.LOCAL_TZ
        try:
            server.LOCAL_TZ = timezone(timedelta(hours=-5))
            self.assertIn("DTSTART:20261220T193000Z", unfold(ics()))
            server.LOCAL_TZ = timezone(timedelta(hours=9))
            self.assertIn("DTSTART:20261219T150000Z", unfold(ics(appt(at_time="00:00"))))  # 날짜가 하루 앞으로
        finally:
            server.LOCAL_TZ = saved

    def test_all_day_event(self):
        lines = unfold(ics(appt(at_time=None, on_date="2026-12-31")))
        self.assertIn("DTSTART;VALUE=DATE:20261231", lines)
        self.assertIn("DTEND;VALUE=DATE:20270101", lines)  # 다음 날 (연도 넘김)
        self.assertIn("TRIGGER:-PT4H", lines)              # 종일 시작(0시) 4시간 전 = 전날 20:00
        self.assertFalse([ln for ln in lines if ln.startswith("DTSTART:")])

    def test_single_alarm(self):
        out = ics()
        self.assertEqual(out.count("BEGIN:VALARM"), 1)
        self.assertEqual(out.count("TRIGGER:"), 1)

    def test_text_escaping(self):
        lines = unfold(ics(appt(hospital="가,나;다\\라\n마\r\n바"), name="a,b"))
        self.assertIn("LOCATION:가\\,나\;다\\\\라\\n마\\n바", lines)
        self.assertIn("SUMMARY:병원 예약(a\\,b)", lines)

    def test_no_location_when_hospital_empty(self):
        self.assertNotIn("LOCATION", ics(appt(hospital="")))

    def test_folding_korean_never_splits_a_character(self):
        out = ics(appt(hospital="가나다라마바사" * 30), name="이름" * 20)
        for line in out.encode("utf-8").split(b"\r\n"):
            self.assertLessEqual(len(line), 75, line)
            line.decode("utf-8")  # 글자 중간에서 잘렸다면 여기서 에러
        self.assertIn("LOCATION:" + "가나다라마바사" * 30, unfold(out))  # 접힘을 풀면 원문 그대로
        self.assertIn("\r\n ", out)

    def test_folding_ascii_boundary(self):
        folded = server._ics_fold("X:" + "a" * 200).split("\r\n")
        self.assertEqual(len(folded[0].encode()), 75)
        self.assertTrue(all(ln.startswith(" ") and len(ln.encode()) <= 75 for ln in folded[1:]))
        self.assertEqual("".join([folded[0]] + [ln[1:] for ln in folded[1:]]), "X:" + "a" * 200)

    def test_no_sensitive_fields(self):
        out = ics(appt(memo="열 39도 항생제 처방 기침", episode_id=5))
        for secret in ("열 39도", "항생제", "기침"):
            self.assertNotIn(secret, out)
        # DESCRIPTION 은 VALARM(필수 항목)에만 있고 내용은 고정 문구
        self.assertEqual([ln for ln in unfold(out) if ln.startswith("DESCRIPTION")], ["DESCRIPTION:병원 예약"])


class MigrationV6Test(Base):
    def test_v5_to_v6_keeps_rows_and_backs_up(self):
        with self.db() as c:
            c.executescript(server.SCHEMA)
            for stmt in server.MIGRATE_V1 + server.MIGRATE_V2:
                c.execute(stmt)
            server._migrate_v3(c)
            server._migrate_v4(c)
            server._migrate_v5(c)
            c.execute("PRAGMA user_version = 5")
            c.execute("INSERT INTO symptom_types(id, name, sort) VALUES (1, '열', 0)")
            c.execute("INSERT INTO episodes(id, child_id, started_on) VALUES (1, 1, '2026-12-01')")
            c.execute("INSERT INTO episode_symptoms(episode_id, symptom_type_id) VALUES (1, 1)")
            c.execute("INSERT INTO visits(id, episode_id, visited_on, hospital) VALUES (1, 1, '2026-12-02', 'A소아과')")
            c.execute("INSERT INTO observations(episode_id, observed_at, temp_c) VALUES (1, '2026-12-02T09:00', 38.5)")
            c.commit()
            tables = ("children", "episodes", "episode_symptoms", "visits", "observations", "payments")
            before = {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        server.init_db()
        with self.db() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(before, {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables})
            self.assertEqual(before["episodes"], 1)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM appointments").fetchone()[0], 0)
            cols = [r[1] for r in c.execute("PRAGMA table_info(appointments)")]
            self.assertEqual(cols, ["id", "child_id", "episode_id", "on_date", "at_time", "hospital", "memo", "created_at"])
        self.assertEqual(len(list((server.BACKUP_DIR).glob("babycare-premigrate-*.db"))), 1)
        server.init_db()  # 두 번째 실행은 아무 일도 하지 않는다
        self.assertEqual(len(list((server.BACKUP_DIR).glob("babycare-premigrate-*.db"))), 1)


class HandlerTest(Base):
    def setUp(self):
        super().setUp()
        server.init_db()
        self.conn = server.connect()
        self.conn.isolation_level = None  # 자동 커밋
        self.c1 = self.conn.execute("SELECT id FROM children").fetchone()[0]
        self.c2 = self.conn.execute("INSERT INTO children(name, sort) VALUES ('둘째', 1)").lastrowid
        self.ep1 = self.conn.execute("INSERT INTO episodes(child_id, started_on) VALUES (?, ?)", (self.c1, day(-2))).lastrowid
        self.ep2 = self.conn.execute("INSERT INTO episodes(child_id, started_on) VALUES (?, ?)", (self.c2, day(-2))).lastrowid

    def tearDown(self):
        self.conn.close()
        super().tearDown()

    def create(self, **kw):
        body = {"child_id": self.c1, "on_date": day(3)}
        body.update(kw)
        return server.h_appointment_create(self.conn, body)

    def rejects(self, status=400, **kw):
        with self.assertRaises(server.ApiError) as cm:
            self.create(**kw)
        self.assertEqual(cm.exception.status, status)
        return cm.exception.message

    def test_create_and_normalize(self):
        st, a = self.create(at_time="9:05", hospital="  튼튼소아과 ", memo="x")
        self.assertEqual((st, a["at_time"], a["hospital"]), (201, "09:05", "튼튼소아과"))
        st, a = self.create(at_time="")
        self.assertIsNone(a["at_time"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0], 2)

    def test_validation(self):
        for bad in ("2026-13-01", "2026-02-30", "26-1-1", "abc", 20261201):
            self.rejects(on_date=bad)
        self.rejects(on_date="")
        for bad in ("24:00", "12:60", "1230", "12:5", "ab:cd", "99:99", 1230):
            self.rejects(at_time=bad)
        self.rejects(hospital="가" * 51)
        self.rejects(memo="가" * 201)
        self.create(hospital="가" * 50, memo="가" * 200)  # 경계값은 통과
        self.rejects(child_id=9999)
        self.rejects(child_id=None)
        self.rejects(child_id=True)
        self.assertIn("그 아이의 아픔이 아니에요", self.rejects(episode_id=self.ep2))  # 다른 아이의 아픔
        self.rejects(episode_id="3")
        self.rejects(status=404, episode_id=424242)
        self.assertEqual(self.create(episode_id=self.ep1)[1]["episode_id"], self.ep1)

    def test_update_and_delete(self):
        aid = self.create(hospital="A")[1]["id"]
        st, a = server.h_appointment_update(self.conn, {"at_time": "10:00"}, aid)
        self.assertEqual((a["at_time"], a["hospital"], a["on_date"]), ("10:00", "A", day(3)))  # 안 보낸 값은 유지
        with self.assertRaises(server.ApiError):
            server.h_appointment_update(self.conn, {"on_date": "nope"}, aid)
        with self.assertRaises(server.ApiError) as cm:
            server.h_appointment_update(self.conn, {"on_date": day(1)}, 9999)
        self.assertEqual(cm.exception.status, 404)
        self.assertEqual(server.h_appointment_delete(self.conn, {}, aid)[1], {"deleted": aid})
        with self.assertRaises(server.ApiError):
            server.h_appointment_delete(self.conn, {}, aid)

    def test_update_cannot_attach_other_childs_episode(self):
        aid = self.create()[1]["id"]
        with self.assertRaises(server.ApiError):
            server.h_appointment_update(self.conn, {"episode_id": self.ep2}, aid)

    def test_episode_delete_keeps_appointment(self):
        aid = self.create(episode_id=self.ep1)[1]["id"]
        server.h_episode_delete(self.conn, {}, self.ep1)
        row = self.conn.execute("SELECT * FROM appointments WHERE id = ?", (aid,)).fetchone()
        self.assertIsNotNone(row)
        self.assertIsNone(row["episode_id"])

    def test_upcoming_list(self):
        self.create(on_date=day(-1), hospital="어제")
        self.create(on_date=day(0), hospital="오늘 시간 미정")
        self.create(on_date=day(0), at_time="08:00", hospital="오늘 아침")
        self.create(on_date=day(5), hospital="닷새 뒤")
        self.create(child_id=self.c2, on_date=day(2), hospital="둘째")
        names = [a["hospital"] for a in server.upcoming_appointments(self.conn, server.today())]
        self.assertEqual(names, ["오늘 아침", "오늘 시간 미정", "둘째", "닷새 뒤"])  # 오늘 포함, 시간 있는 것 먼저, 어제 제외
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0], 5)  # 데이터는 남는다
        self.conn.execute("UPDATE children SET archived = 1 WHERE id = ?", (self.c2,))
        names = [a["hospital"] for a in server.upcoming_appointments(self.conn, server.today())]
        self.assertNotIn("둘째", names)  # 보관 처리한 아이는 목록에서 빠짐 (결제 후보와 같은 관행)

    def test_routes_registered(self):
        self.assertIn(server.h_appointment_create, server.IDEMPOTENT)
        self.assertTrue(server.APPT_ICS_RX.match("/api/appointments/12.ics"))
        self.assertFalse(server.APPT_ICS_RX.match("/api/appointments/12.ics/x"))
        self.assertFalse(server.APPT_ICS_RX.match("/api/appointments/x.ics"))


class ApiTest(ApiBase):
    """서버를 띄우는 테스트 (소켓 bind 가 막힌 환경에서는 에러로 나온다)."""

    def setUp(self):
        super().setUp()
        self.cid = self.first_child()

    def test_create_dedupe_state_and_ics(self):
        b = {"child_id": self.cid, "on_date": day(2), "at_time": "14:30", "hospital": "튼튼소아과",
             "memo": "비밀 메모", "request_id": "a" * 32}
        a = self.ok("POST", "/api/appointments", b, status=201)
        again = self.ok("POST", "/api/appointments", b, status=201)
        self.assertEqual(a["id"], again["id"])  # 같은 request_id → 한 번만 저장
        self.assertEqual([x["id"] for x in self.state()["appointments"]], [a["id"]])
        st, resp, data = self.raw("GET", f"/api/appointments/{a['id']}.ics")
        self.assertEqual(st, 200)
        self.assertEqual(resp.getheader("Content-Type"), "text/calendar; charset=utf-8")
        self.assertEqual(resp.getheader("Content-Disposition"), f'attachment; filename="appointment-{a["id"]}.ics"')
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        text = data.decode("utf-8")
        self.assertIn(f"UID:appt-{a['id']}@baby-hospital", text)
        self.assertNotIn("비밀 메모", text)
        self.assertEqual(self.raw("GET", "/api/appointments/99999.ics")[0], 404)
        self.assertEqual(self.raw("GET", f"/api/appointments/{a['id']}.ics", auth=False)[0], 401)
        self.assertEqual(self.raw("POST", f"/api/appointments/{a['id']}.ics", b"{}", {"Content-Type": "application/json"})[0], 405)

    def test_patch_delete_and_bad_input(self):
        a = self.ok("POST", "/api/appointments", {"child_id": self.cid, "on_date": day(1)}, status=201)
        self.ok("PATCH", f"/api/appointments/{a['id']}", {"at_time": "09:00"})
        self.assertEqual(self.api("PATCH", f"/api/appointments/{a['id']}", {"at_time": "25:00"})[0], 400)
        self.assertEqual(self.api("POST", "/api/appointments", {"child_id": self.cid, "on_date": "x"})[0], 400)
        self.ok("DELETE", f"/api/appointments/{a['id']}")
        self.assertEqual(self.state()["appointments"], [])


if __name__ == "__main__":
    unittest.main()
