"""스키마 v4: 아픈 도중 새로 생긴 증상과 그 날짜.  실행: python3 -m unittest discover -s tests"""
from test_server import ApiBase, Base, day, server


class MigrationV4Test(Base):
    def test_v3_to_v4_keeps_symptoms(self):
        with self.db() as c:
            c.executescript(server.SCHEMA)
            for stmt in server.MIGRATE_V1 + server.MIGRATE_V2:
                c.execute(stmt)
            server._migrate_v3(c)
            c.execute("PRAGMA user_version = 3")
            c.execute("INSERT INTO symptom_types(id, name, sort) VALUES (1, '기침', 0), (2, '열', 1)")
            c.execute("INSERT INTO episodes(id, child_id, started_on) VALUES (1, 1, '2026-12-01')")
            c.execute("INSERT INTO episode_symptoms(episode_id, symptom_type_id) VALUES (1, 1), (1, 2)")
            c.commit()
        server.init_db()
        with self.db() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], server.SCHEMA_VERSION)
            rows = c.execute("SELECT symptom_type_id, added_on FROM episode_symptoms ORDER BY 1").fetchall()
            self.assertEqual([tuple(r) for r in rows], [(1, None), (2, None)])
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)


class SymptomAddTest(ApiBase):
    def setUp(self):
        super().setUp()
        self.cid = self.first_child()
        self.eid = self.episode(self.cid, symptoms=(2,), started=-4)  # 2 = 기침

    def syms(self, eid=None):
        e = next(x for x in self.state()["episodes"] if x["id"] == (eid or self.eid))
        return [(s["id"], s["added_on"]) for s in e["symptoms"]], e["symptom_ids"]

    def add(self, body, status=201):
        return self.ok("POST", f"/api/episodes/{self.eid}/symptoms", body, status=status)

    def test_add_existing_symptom_with_date(self):
        r = self.add({"symptom_id": 1, "added_on": day(-2)})  # 1 = 열, 3일째
        self.assertEqual(r["added_on"], day(-2))
        self.assertEqual(self.syms()[0], [(2, None), (1, day(-2))])  # 처음부터 있던 증상이 먼저
        self.assertEqual(sorted(self.syms()[1]), [1, 2])

    def test_default_today_and_same_as_start_is_from_beginning(self):
        self.assertEqual(self.add({"symptom_id": 1})["added_on"], day(0))
        self.assertIsNone(self.add({"symptom_id": 3, "added_on": day(-4)})["added_on"])

    def test_add_by_new_name_and_reactivate_hidden(self):
        r = self.add({"name": "눈곱", "added_on": day(-1)})
        st = self.state()
        self.assertIn("눈곱", {s["name"] for s in st["symptoms"]})
        sid = next(s["id"] for s in st["symptoms"] if s["name"] == "눈곱")
        self.assertEqual(r["symptom_id"], sid)
        self.ok("PATCH", "/api/symptoms/5", {"active": False})
        self.add({"name": next(s["name"] for s in st["symptoms"] if s["id"] == 5)})
        self.assertTrue(next(s for s in self.state()["symptoms"] if s["id"] == 5)["active"])

    def test_validation(self):
        self.add({"symptom_id": 2}, status=409)                      # 이미 있음
        for bad in ({"symptom_id": 1, "added_on": day(-5)},          # 첫 증상일 전
                    {"symptom_id": 1, "added_on": day(1)},           # 미래
                    {"symptom_id": 999}, {"symptom_id": "1"}, {"name": ""}, {"symptom_id": 1, "added_on": "x"}):
            st, d = self.api("POST", f"/api/episodes/{self.eid}/symptoms", bad)
            self.assertEqual(st, 400, (bad, d))
        self.assertEqual(self.api("POST", "/api/episodes/9999/symptoms", {"symptom_id": 1})[0], 404)
        done = self.episode(self.cid, symptoms=(1,), started=-20, recovered=-15)
        st, d = self.api("POST", f"/api/episodes/{done}/symptoms", {"symptom_id": 2, "added_on": day(-10)})
        self.assertEqual(st, 400)  # 회복일 이후
        self.ok("POST", f"/api/episodes/{done}/symptoms", {"symptom_id": 2, "added_on": day(-16)}, status=201)
        self.assertEqual(self.syms()[1], [2])  # 실패한 요청은 아무것도 바꾸지 않음

    def test_edit_keeps_dates_of_kept_symptoms(self):
        self.add({"symptom_id": 1, "added_on": day(-2)})
        self.ok("PATCH", f"/api/episodes/{self.eid}", {"symptom_ids": [1, 2, 3]})
        self.assertEqual(sorted(self.syms()[0]), sorted([(2, None), (3, None), (1, day(-2))]))
        self.ok("PATCH", f"/api/episodes/{self.eid}", {"symptom_ids": [2]})
        self.assertEqual(self.syms()[0], [(2, None)])

    def test_added_symptom_counts_in_stats_and_similar(self):
        self.add({"symptom_id": 1, "added_on": day(-2)})
        other = self.episode(self.cid, symptoms=(1,), started=-30, recovered=-25)
        c = self.state()["children"][0]["summary"]
        self.assertIn(1, {r["symptom_id"] for r in c["by_symptom"]})
        sim = self.ok("GET", f"/api/episodes/{self.eid}/similar")
        self.assertIn(other, [x["episode_id"] for x in sim["same_child"]])


class SymptomTrackingTest(ApiBase):
    """기존 증상 / 새로 생긴 증상을 각각 생긴 날·사라진 날로 추적한다."""
    def setUp(self):
        super().setUp()
        self.cid = self.first_child()
        self.eid = self.episode(self.cid, symptoms=(2,), started=-6)  # 기침, 6일 전 시작 → 오늘 7일째

    def sy(self, sid, eid=None):
        e = next(x for x in self.state()["episodes"] if x["id"] == (eid or self.eid))
        return next(s for s in e["symptoms"] if s["id"] == sid)

    def patch(self, sid, body, status=200):
        return self.ok("PATCH", f"/api/episodes/{self.eid}/symptoms/{sid}", body, status=status)

    def test_spans_original_added_and_resolved(self):
        self.ok("POST", f"/api/episodes/{self.eid}/symptoms", {"symptom_id": 1, "added_on": day(-4)})  # 열: 3일째
        cough, fever = self.sy(2), self.sy(1)
        self.assertEqual((cough["from"], cough["start_day"], cough["days"], cough["ongoing"]), (day(-6), 1, 7, True))
        self.assertEqual((fever["from"], fever["start_day"], fever["days"], fever["ongoing"]), (day(-4), 3, 5, True))
        self.patch(1, {"resolved_on": day(-2)})  # 열은 이틀 전에 내림
        fever = self.sy(1)
        self.assertEqual((fever["to"], fever["days"], fever["ongoing"]), (day(-2), 3, False))
        self.ok("PATCH", f"/api/episodes/{self.eid}", {"recovered_on": day(0)})  # 아픔 회복 → 기침은 회복일까지
        cough = self.sy(2)
        self.assertEqual((cough["to"], cough["days"], cough["ongoing"]), (day(0), 7, False))
        row = next(r for r in self.state()["children"][0]["summary"]["by_symptom"] if r["symptom_id"] == 1)
        self.assertEqual((row["avg_symptom_days"], row["symptom_count"], row["added_later"]), (3, 1, 1))

    def test_resolve_validation(self):
        self.ok("POST", f"/api/episodes/{self.eid}/symptoms", {"symptom_id": 1, "added_on": day(-4)})
        for bad in ({"resolved_on": day(-5)},  # 생긴 날 전
                    {"resolved_on": day(1)},   # 미래
                    {"added_on": day(-7)},     # 첫 증상일 전
                    {"resolved_on": "nope"}):
            st, d = self.api("PATCH", f"/api/episodes/{self.eid}/symptoms/1", bad)
            self.assertEqual(st, 400, (bad, d))
        self.assertEqual(self.api("PATCH", f"/api/episodes/{self.eid}/symptoms/3", {"resolved_on": day(0)})[0], 404)
        self.patch(1, {"resolved_on": day(-1)})
        self.patch(1, {"resolved_on": None})  # 다시 '계속'
        self.assertTrue(self.sy(1)["ongoing"])
        self.patch(1, {"added_on": day(-6)})  # 첫 증상일과 같으면 '처음부터'
        self.assertIsNone(self.sy(1)["added_on"])

    def test_recovery_and_start_must_cover_symptom_dates(self):
        self.ok("POST", f"/api/episodes/{self.eid}/symptoms", {"symptom_id": 1, "added_on": day(-2)})
        st, d = self.api("PATCH", f"/api/episodes/{self.eid}", {"recovered_on": day(-3)})
        self.assertEqual(st, 400, d)
        self.assertIn("증상", d["error"])
        st, d = self.api("PATCH", f"/api/episodes/{self.eid}", {"started_on": day(-1)})
        self.assertEqual(st, 400, d)
        self.ok("PATCH", f"/api/episodes/{self.eid}", {"recovered_on": day(-2)})

    def test_edit_keeps_resolved_dates(self):
        self.ok("POST", f"/api/episodes/{self.eid}/symptoms", {"symptom_id": 1, "added_on": day(-4)})
        self.patch(1, {"resolved_on": day(-1)})
        self.ok("PATCH", f"/api/episodes/{self.eid}", {"symptom_ids": [1, 2, 3], "note": "메모"})
        self.assertEqual((self.sy(1)["added_on"], self.sy(1)["resolved_on"]), (day(-4), day(-1)))
