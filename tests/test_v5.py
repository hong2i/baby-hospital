"""스키마 v5: 관찰 기록(체온·먹인 약·상태·메모, 모두 선택).  실행: python3 -m unittest discover -s tests"""
import csv
import io
import threading
from datetime import datetime, timedelta

from test_server import ApiBase, Base, day, server


def at(offset_days=0, hm="09:00"):
    return f"{day(offset_days)}T{hm}"


class MigrationV5Test(Base):
    def test_v4_to_v5_adds_table_and_keeps_data(self):
        with self.db() as c:
            c.executescript(server.SCHEMA)
            for stmt in server.MIGRATE_V1 + server.MIGRATE_V2:
                c.execute(stmt)
            server._migrate_v3(c)
            server._migrate_v4(c)
            c.execute("PRAGMA user_version = 4")
            c.execute("INSERT INTO symptom_types(id, name, sort) VALUES (1, '열', 0)")
            c.execute("INSERT INTO episodes(id, child_id, started_on) VALUES (1, 1, '2026-12-01')")
            c.execute("INSERT INTO episode_symptoms(episode_id, symptom_type_id, added_on) VALUES (1, 1, NULL)")
            c.commit()
        server.init_db()
        with self.db() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], server.SCHEMA_VERSION)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM episode_symptoms").fetchone()[0], 1)
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)


class ObservationTest(ApiBase):
    def setUp(self):
        super().setUp()
        self.cid = self.first_child()
        self.eid = self.episode(self.cid, symptoms=(1,), started=-3)

    def add(self, body, status=201):
        return self.ok("POST", f"/api/episodes/{self.eid}/observations", body, status=status)

    def ep(self):
        return next(e for e in self.state()["episodes"] if e["id"] == self.eid)

    def test_any_single_field_is_enough(self):
        self.add({"observed_at": at(-2, "21:30"), "temp_c": 38.94})            # 체온만 (소수 한 자리로)
        self.add({"observed_at": at(-2, "21:35"), "med": "해열제 5mL"})        # 약만
        self.add({"observed_at": at(-1, "08:00"), "condition": "fair", "intake": "less", "urine": "less"})
        self.add({"observed_at": at(-1, "09:00"), "note": "밤에 기침 심함"})
        obs = self.ep()["observations"]
        self.assertEqual([o["temp_c"] for o in obs], [38.9, None, None, None])
        self.assertEqual(obs[2]["intake"], "less")

    def test_summary(self):
        self.add({"observed_at": at(-2, "10:00"), "temp_c": 38.2})
        self.add({"observed_at": at(-2, "22:00"), "temp_c": 39.1, "med": "해열제"})
        self.add({"observed_at": at(-1, "07:00"), "temp_c": 37.6})
        self.add({"observed_at": at(-1, "12:00"), "med": "코푸시럽 5mL"})
        s = self.ep()["obs_summary"]
        self.assertEqual(s["count"], 4)
        self.assertEqual(s["temp_max"], {"value": 39.1, "at": at(-2, "22:00")})
        self.assertEqual(s["temp_last"], {"value": 37.6, "at": at(-1, "07:00")})
        self.assertEqual(s["daily_max"], [{"date": day(-2), "max": 39.1}, {"date": day(-1), "max": 37.6}])
        self.assertEqual(s["last_med"], {"med": "코푸시럽 5mL", "at": at(-1, "12:00")})

    def test_validation(self):
        bad = [
            {"observed_at": at(-1)},                                     # 아무것도 없음
            {"observed_at": at(-1), "temp_c": 33.9}, {"observed_at": at(-1), "temp_c": 43.1},
            {"observed_at": at(-1), "temp_c": "38"}, {"observed_at": at(-1), "temp_c": True},
            {"observed_at": at(-4), "temp_c": 38},                       # 첫 증상일 전
            {"observed_at": f"{day(1)}T09:00", "temp_c": 38},            # 미래
            {"observed_at": day(-1), "temp_c": 38},                       # 시각 없음
            {"observed_at": f"{day(-1)}T24:00", "temp_c": 38}, {"observed_at": "2026-02-30T09:00", "temp_c": 38},
            {"observed_at": at(-1), "condition": "great"}, {"observed_at": at(-1), "intake": "x"},
            {"observed_at": at(-1), "urine": "x"}, {"observed_at": at(-1), "note": "가" * 301},
        ]
        for b in bad:
            st, d = self.api("POST", f"/api/episodes/{self.eid}/observations", b)
            self.assertEqual(st, 400, (b, d))
        self.assertEqual(self.api("POST", "/api/episodes/999/observations", {"observed_at": at(-1), "temp_c": 38})[0], 404)
        self.assertEqual(self.ep()["observations"], [])

    def test_future_grace_minutes(self):
        soon = (datetime.now(server.LOCAL_TZ) + timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M")
        if soon[:10] == day(0):  # 자정 직전에는 건너뜀
            self.add({"observed_at": soon, "temp_c": 37.0})

    def test_update_delete_and_recovered_episode(self):
        oid = self.add({"observed_at": at(-2), "temp_c": 38.0})["id"]
        self.ok("PATCH", f"/api/observations/{oid}", {"temp_c": 38.6, "med": "해열제"})
        o = self.ep()["observations"][0]
        self.assertEqual((o["temp_c"], o["med"], o["observed_at"]), (38.6, "해열제", at(-2)))
        self.assertEqual(self.api("PATCH", f"/api/observations/{oid}", {"temp_c": None, "med": ""})[0], 400)
        # 회복일은 관찰 기록보다 앞당길 수 없고, 회복 뒤 날짜로는 기록할 수 없다
        self.assertEqual(self.api("PATCH", f"/api/episodes/{self.eid}", {"recovered_on": day(-3)})[0], 400)
        self.ok("PATCH", f"/api/episodes/{self.eid}", {"recovered_on": day(-1)})
        self.assertEqual(self.api("POST", f"/api/episodes/{self.eid}/observations",
                                  {"observed_at": at(0), "temp_c": 37})[0], 400)
        self.assertEqual(self.api("PATCH", f"/api/episodes/{self.eid}", {"started_on": day(-1)})[0], 400)
        self.ok("DELETE", f"/api/observations/{oid}")
        self.assertEqual(self.api("DELETE", f"/api/observations/{oid}")[0], 404)

    def test_episode_delete_cascades(self):
        self.add({"observed_at": at(-1), "temp_c": 38})
        self.ok("DELETE", f"/api/episodes/{self.eid}")
        with self.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM observations").fetchone()[0], 0)

    def test_idempotent_create(self):
        b = {"observed_at": at(-1, "21:00"), "temp_c": 38.5, "request_id": "obs-12345678"}
        res = []
        ts = [threading.Thread(target=lambda: res.append(self.api("POST", f"/api/episodes/{self.eid}/observations", b)))
              for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual({st for st, _ in res}, {201})
        self.assertEqual(len(self.ep()["observations"]), 1)

    def test_csv(self):
        self.add({"observed_at": at(-1, "21:30"), "temp_c": 38.9, "med": "해열제 5mL", "condition": "bad",
                  "intake": "poor", "urine": "less", "note": "축 처짐"})
        st, _, raw = self.raw("GET", "/api/export-observations.csv")
        self.assertEqual(st, 200)
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        self.assertEqual(rows[0][5:], ["기록시각", "체온", "먹인약", "전반상태", "먹는양", "소변", "메모"])
        self.assertEqual(rows[1][5:], [f"{day(-1)} 21:30", "38.9", "해열제 5mL", "나쁨", "거의 못 먹음", "소변 적음", "축 처짐"])
        self.assertEqual(self.raw("GET", "/api/export-observations.csv", auth=False)[0], 401)


class MedPickTest(ApiBase):
    def setUp(self):
        super().setUp()
        self.eid = self.episode(self.first_child(), symptoms=(1,), started=-3)

    def test_home_meds_default_update_and_validation(self):
        self.assertEqual(self.state()["home_meds"], ["해열제(아세트아미노펜)", "해열제(이부프로펜)"])
        r = self.ok("PATCH", "/api/home-meds", {"items": ["챔프시럽 5mL", "챔프 시럽 5mL", " 부루펜시럽 "]})
        self.assertEqual(r["items"], ["챔프시럽 5mL", "부루펜시럽"])  # 공백만 다른 중복 제거, 앞뒤 공백 정리
        self.assertEqual(self.state()["home_meds"], ["챔프시럽 5mL", "부루펜시럽"])
        self.ok("PATCH", "/api/home-meds", {"items": []})
        self.assertEqual(self.state()["home_meds"], [])  # 비운 것도 기억 (기본값으로 돌아가지 않음)
        for bad in ({"items": "x"}, {"items": ["a"] * 21}, {"items": [""]}, {"items": ["가" * 31]}, {"items": [1]}):
            self.assertEqual(self.api("PATCH", "/api/home-meds", bad)[0], 400, bad)

    def test_recent_and_last_meds(self):
        add = lambda b: self.ok("POST", f"/api/episodes/{self.eid}/observations", b)
        add({"observed_at": f"{day(-2)}T10:00", "med": "해열제(이부프로펜), 코푸시럽 5mL"})
        add({"observed_at": f"{day(-1)}T08:00", "med": "해열제(아세트아미노펜)"})
        add({"observed_at": f"{day(-1)}T20:00", "med": "코푸시럽 5mL"})
        st = self.state()
        self.assertEqual(st["recent_obs_meds"], ["코푸시럽 5mL", "해열제(아세트아미노펜)", "해열제(이부프로펜)"])
        lm = next(e for e in st["episodes"] if e["id"] == self.eid)["obs_summary"]["last_meds"]
        self.assertEqual([(x["med"], x["at"]) for x in lm],
                         [("코푸시럽 5mL", f"{day(-1)}T20:00"), ("해열제(아세트아미노펜)", f"{day(-1)}T08:00"),
                          ("해열제(이부프로펜)", f"{day(-2)}T10:00")])
