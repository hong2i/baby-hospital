"""스키마 v3 기능 테스트: 약 복용 상태, 이전 아픔 비교, 저장 중복 방지(request_id), 약 봉투 글자 분석.
실행: python3 -m unittest discover -s tests"""
import json
import sqlite3
import threading
import unittest

from test_server import ApiBase, Base, day, server


# ---------------------------------------------------------------- 마이그레이션
class MigrationV3Test(Base):
    def make_v2_db(self):
        """v2(5cb0eb1) 와 같은 구조의 DB 를 SQL 로 직접 만든다 (처방은 name/days/effect 만 있음)."""
        with self.db() as c:
            c.executescript(server.SCHEMA)
            for stmt in server.MIGRATE_V1 + server.MIGRATE_V2:
                c.execute(stmt)
            c.execute("PRAGMA user_version = 2")
            c.execute("INSERT INTO symptom_types(name, sort) VALUES ('기침', 0)")
            c.execute("INSERT INTO episodes(id, child_id, started_on) VALUES (1, 1, '2026-12-01')")
            c.execute("INSERT INTO visits(id, episode_id, visited_on, hospital) VALUES (1, 1, '2026-12-02', 'A소아과')")
            c.execute("INSERT INTO prescriptions(id, visit_id, name, days, effect) VALUES (7, 1, '코푸시럽', 3, 'worked')")
            c.commit()

    def test_v2_to_v3_keeps_data_and_backs_up(self):
        self.make_v2_db()
        server.init_db()
        with self.db() as c:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], server.SCHEMA_VERSION)
            r = dict(c.execute("SELECT * FROM prescriptions WHERE id = 7").fetchone())
            self.assertEqual((r["name"], r["days"], r["effect"], r["visit_id"]), ("코푸시럽", 3, "worked", 1))
            self.assertEqual((r["dose"], r["per_day"], r["timing"], r["status"], r["status_on"]),
                             ("", None, "", "unknown", None))
            self.assertEqual(c.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)
            with self.assertRaises(sqlite3.IntegrityError):  # CHECK 제약이 살아 있다
                c.execute("UPDATE prescriptions SET status = 'nope' WHERE id = 7")
            c.rollback()
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("UPDATE prescriptions SET per_day = 99 WHERE id = 7")
            c.rollback()
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)
        server.init_db()  # 다시 실행해도 그대로
        with self.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM prescriptions").fetchone()[0], 1)
        self.assertEqual(len(list((server.DATA_DIR / "backups").glob("babycare-premigrate-*.db"))), 1)

    def test_v3_step_is_rerunnable(self):  # 컬럼이 일부 이미 있어도 (중간에 멈춘 경우) 실패하지 않는다
        server.init_db()
        with self.db() as c:
            server._migrate_v3(c)
            c.commit()
            cols = {r[1] for r in c.execute("PRAGMA table_info(prescriptions)")}
        self.assertTrue({"dose", "per_day", "timing", "status", "status_on"} <= cols)


# ---------------------------------------------------------------- 이전 아픔 비교 (순수 함수)
def ep(i, start, end=None, visits=1, child=1):
    return {"id": i, "child_id": child, "started_on": start, "recovered_on": end, "days_sick": 3,
            "visit_count": visits, "symptom_ids": [1]}


class CompareTest(unittest.TestCase):
    def cmp(self, eps):
        server.compare_previous(eps)
        return {e["id"]: e["compare"] for e in eps}

    def test_first_ok_25_days(self):
        c = self.cmp([ep(1, "2026-11-04", "2026-11-14", visits=3), ep(2, "2026-12-09")])
        self.assertEqual(c[1], {"status": "first"})
        self.assertEqual(c[2]["status"], "ok")
        self.assertEqual((c[2]["gap_days"], c[2]["gap_from"], c[2]["gap_to"]), (25, "2026-11-14", "2026-12-09"))
        self.assertEqual((c[2]["prev"]["id"], c[2]["prev"]["visit_count"]), (1, 3))

    def test_overlap_and_same_day(self):
        c = self.cmp([ep(1, "2026-11-01", "2026-11-10"), ep(2, "2026-11-10", "2026-11-12"),
                      ep(3, "2026-11-05", "2026-11-06")])
        self.assertEqual(c[2]["status"], "overlap")  # 같은 날 = 겹침
        self.assertEqual(c[3]["status"], "overlap")  # 1번 안에서 시작

    def test_latest_recovery_wins(self):  # 긴 기록 안에 짧은 기록: 긴 쪽 회복일 기준
        c = self.cmp([ep(1, "2026-11-01", "2026-11-20"), ep(2, "2026-11-05", "2026-11-08"),
                      ep(3, "2026-11-30")])
        self.assertEqual((c[3]["gap_days"], c[3]["prev"]["id"]), (10, 1))

    def test_prev_ongoing(self):
        c = self.cmp([ep(1, "2026-11-01"), ep(2, "2026-11-20")])
        self.assertEqual(c[2], {"status": "prev_ongoing"})


# ---------------------------------------------------------------- API
class V3ApiTest(ApiBase):
    RX = [{"name": "코푸시럽", "dose": "5mL", "per_day": 3, "days": 3, "timing": "식후 30분", "status": "taking"},
          {"name": "해열제", "timing": "필요 시"}]

    def test_prescription_fields_roundtrip_and_csv(self):
        cid = self.first_child()
        eid = self.episode(cid, started=-2)
        self.visit(eid, offset=-1, prescriptions=self.RX)
        p = self.state()["episodes"][0]["visits"][0]["prescriptions"]
        self.assertEqual({k: p[0][k] for k in ("name", "dose", "per_day", "days", "timing", "status", "effect")},
                         {"name": "코푸시럽", "dose": "5mL", "per_day": 3, "days": 3, "timing": "식후 30분",
                          "status": "taking", "effect": "unknown"})
        self.assertEqual((p[1]["status"], p[1]["per_day"], p[1]["dose"]), ("unknown", None, ""))
        st, _, raw = self.raw("GET", "/api/export.csv")
        self.assertIn("코푸시럽 5mL 하루 3회 3일 식후 30분(모름, 복용 중)", raw.decode("utf-8-sig"))

    def test_prescription_validation(self):
        eid = self.episode(self.first_child(), started=-2)
        for bad in ({"name": "a", "per_day": 0}, {"name": "a", "per_day": 25}, {"name": "a", "status": "x"},
                    {"name": "a", "dose": "x" * 21}, {"name": "a", "status_on": "2026-02-30"}):
            st, d = self.api("POST", "/api/visits", {"episode_id": eid, "visited_on": day(-1), "hospital": "A",
                                                     "prescriptions": [bad]})
            self.assertEqual(st, 400, (bad, d))

    def test_status_patch_and_medication_lists(self):
        cid = self.first_child()
        eid = self.episode(cid, started=-3)
        self.visit(eid, offset=-1, prescriptions=[
            {"name": "코푸시럽", "days": 3},          # 처방 기간 안(어제~내일) → 확인 필요
            {"name": "오구멘틴듀오시럽", "days": 1},  # 어제 하루분 → 끝남, 목록에 없음
            {"name": "해열제"},                        # 일수 없음 → 추정하지 않음
        ])
        c = self.state()["children"][0]
        self.assertEqual([m["name"] for m in c["medications"]["to_check"]], ["코푸시럽"])
        self.assertEqual(c["medications"]["to_check"][0]["end_on"], day(1))
        self.assertEqual(c["medications"]["to_check"][0]["day_n"], 2)
        self.assertEqual(c["medications"]["taking"], [])
        pid = c["medications"]["to_check"][0]["id"]

        r = self.ok("PATCH", f"/api/prescriptions/{pid}", {"status": "taking"})
        self.assertEqual((r["status"], r["status_on"]), ("taking", day(0)))
        c = self.state()["children"][0]
        self.assertEqual([m["name"] for m in c["medications"]["taking"]], ["코푸시럽"])
        self.assertEqual(c["medications"]["to_check"], [])

        r = self.ok("PATCH", f"/api/prescriptions/{pid}", {"status": "stopped", "effect": "not_worked"})
        self.assertEqual((r["status"], r["effect"]), ("stopped", "not_worked"))
        self.assertEqual(self.state()["children"][0]["medications"]["taking"], [])

        st, _ = self.api("PATCH", f"/api/prescriptions/{pid}", {"status": "finished", "status_on": day(-3)})
        self.assertEqual(st, 400)  # 방문일보다 이른 날
        st, _ = self.api("PATCH", f"/api/prescriptions/{pid}", {"status": "bad"})
        self.assertEqual(st, 400)
        st, _ = self.api("PATCH", "/api/prescriptions/99999", {"status": "taking"})
        self.assertEqual(st, 404)
        r = self.ok("PATCH", f"/api/prescriptions/{pid}", {"status": "unknown"})
        self.assertIsNone(r["status_on"])

    def test_medications_are_per_child(self):
        a, b = self.first_child(), self.child("둘째")
        ea, eb = self.episode(a, started=-2), self.episode(b, started=-2)
        self.visit(ea, prescriptions=[{"name": "코푸시럽", "status": "taking"}])
        self.visit(eb, prescriptions=[{"name": "지르텍정", "status": "taking"}])
        kids = {c["id"]: c for c in self.state()["children"]}
        self.assertEqual([m["name"] for m in kids[a]["medications"]["taking"]], ["코푸시럽"])
        self.assertEqual([m["name"] for m in kids[b]["medications"]["taking"]], ["지르텍정"])

    def test_compare_in_state_per_child(self):
        a, b = self.first_child(), self.child("둘째")
        e1 = self.episode(a, started=-40, recovered=-30)
        e2 = self.episode(a, started=-5)
        e3 = self.episode(b, started=-3)  # 다른 아이: 첫 기록
        eps = {e["id"]: e for e in self.state()["episodes"]}
        self.assertEqual(eps[e1]["compare"], {"status": "first"})
        self.assertEqual((eps[e2]["compare"]["status"], eps[e2]["compare"]["gap_days"]), ("ok", 25))
        self.assertEqual(eps[e3]["compare"], {"status": "first"})

    # -- 저장 중복 방지
    def body(self, eid, **kw):
        return {"episode_id": eid, "visited_on": day(-1), "hospital": "튼튼소아과", **kw}

    def visit_count(self):
        with self.db() as c:
            return c.execute("SELECT COUNT(*) FROM visits").fetchone()[0]

    def test_same_request_id_saves_once(self):
        eid = self.episode(self.first_child(), started=-3)
        b = self.body(eid, request_id="req-abcdef12")
        st1, d1 = self.api("POST", "/api/visits", b)
        st2, _, raw = self.raw("POST", "/api/visits", json.dumps(b).encode(), {"Content-Type": "application/json"})
        self.assertEqual((st1, st2), (201, 201))
        self.assertEqual(json.loads(raw), d1)
        self.assertEqual(self.visit_count(), 1)
        # 같은 id 에 다른 내용 → 409, 저장 안 됨
        st, d = self.api("POST", "/api/visits", self.body(eid, hospital="다른병원", request_id="req-abcdef12"))
        self.assertEqual(st, 409)
        self.assertEqual(self.visit_count(), 1)
        # request_id 없이 보내면 예전처럼 매번 저장
        self.ok("POST", "/api/visits", self.body(eid))
        self.ok("POST", "/api/visits", self.body(eid))
        self.assertEqual(self.visit_count(), 3)

    def test_concurrent_same_request_id(self):
        eid = self.episode(self.first_child(), started=-3)
        b = self.body(eid, request_id="req-concurrent1")
        res = []

        def go():
            res.append(self.api("POST", "/api/visits", b))
        ts = [threading.Thread(target=go) for _ in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual({st for st, _ in res}, {201})
        self.assertEqual(len({d["id"] for _, d in res}), 1)
        self.assertEqual(self.visit_count(), 1)

    def test_request_id_on_episode_child_copy_and_bad_id(self):
        cid = self.first_child()
        b = {"child_id": cid, "started_on": day(-2), "symptom_ids": [1], "request_id": "ep-12345678"}
        self.assertEqual(self.ok("POST", "/api/episodes", b), self.ok("POST", "/api/episodes", b))
        c = {"name": "셋째", "request_id": "child-1234567"}
        self.assertEqual(self.ok("POST", "/api/children", c)["id"], self.ok("POST", "/api/children", c)["id"])
        st, _ = self.api("POST", "/api/visits", {"episode_id": 1, "visited_on": day(-1), "hospital": "A",
                                                  "request_id": "bad id!"})
        self.assertEqual(st, 400)
        with self.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM episodes").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM children WHERE name = '셋째'").fetchone()[0], 1)

    def test_failed_request_is_not_remembered(self):  # 검증 실패한 요청은 기록하지 않아서, 고쳐서 다시 보내면 저장된다
        eid = self.episode(self.first_child(), started=-3)
        st, _ = self.api("POST", "/api/visits", self.body(eid, visited_on=day(-10), request_id="req-retry001"))
        self.assertEqual(st, 400)
        self.ok("POST", "/api/visits", self.body(eid, request_id="req-retry001"))
        self.assertEqual(self.visit_count(), 1)

    # -- 약 봉투 글자
    def test_parse_endpoint(self):
        text = "코푸시럽 5mL 1일 3회 3일분 식후 30분\n홍*준 님 조제번호 2026-1214-0031"
        d = self.ok("POST", "/api/medicines/parse", {"text": text})
        self.assertEqual([c["name"] for c in d["candidates"]], ["코푸시럽"])
        self.assertEqual(d["skipped_private_lines"], 1)
        self.assertNotIn("홍", json.dumps(d, ensure_ascii=False))
        for bad in ({"text": ""}, {"text": "  "}, {"text": 5}, {"text": "가" * 4001}):
            self.assertEqual(self.api("POST", "/api/medicines/parse", bad)[0], 400)
        with self.db() as c:  # 아무것도 저장하지 않는다
            self.assertEqual(c.execute("SELECT COUNT(*) FROM prescriptions").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM requests").fetchone()[0], 0)


class ParseTextTest(unittest.TestCase):
    def names(self, text):
        return [c["name"] for c in server.parse_medicine_text(text)["candidates"]]

    def one(self, text):
        c = server.parse_medicine_text(text)["candidates"]
        self.assertEqual(len(c), 1, c)
        return {k: c[0][k] for k in ("name", "dose", "per_day", "days", "timing", "known")}

    def test_common_bag_formats(self):
        self.assertEqual(self.one("코푸시럽 5mL 1일 3회 3일분 식후 30분"),
                         {"name": "코푸시럽", "dose": "5mL", "per_day": 3, "days": 3, "timing": "식후 30분", "known": True})
        self.assertEqual(self.one("코푸시럽 | 5ml | 3회 | 3일 | 식후 30분")["dose"], "5mL")
        self.assertEqual(self.one("시네츄라시럽 4cc 하루 2회 5일간 식후")["dose"], "4mL")
        self.assertEqual(self.one("지르텍정 1정 1일 1회 7일 취침 전")["timing"], "취침 전")
        self.assertEqual(self.one("오구멘틴듀오시럽(228mg/5mL) 4mL 1일 2회 5일분")["name"], "오구멘틴듀오시럽")
        self.assertEqual(self.one("어린이타이레놀현탁액 필요 시")["timing"], "필요 시")

    def test_unknown_name_with_form_suffix_is_candidate_but_flagged(self):
        c = self.one("에리스로마이신건조시럽 3mL 1일 3회 5일분")
        self.assertEqual((c["name"], c["known"], c["days"]), ("에리스로마이신건조시럽", False, 5))

    def test_name_and_dose_on_separate_lines(self):
        c = server.parse_medicine_text("1. 코푸시럽\n1일 3회 3일분 식후 30분\n\n2. 뮤코펙트시럽\n5mL 하루 2회")["candidates"]
        self.assertEqual([(x["name"], x["per_day"], x["days"]) for x in c],
                         [("코푸시럽", 3, 3), ("뮤코펙트시럽", 2, None)])
        self.assertEqual(c[1]["dose"], "5mL")

    def test_private_and_noise_lines_dropped(self):
        text = "\n".join([
            "환자명: 홍길동", "홍*준 님", "123456-3******", "튼튼약국 02-123-4567", "튼튼소아청소년과의원",
            "조제일자 2026년 12월 14일", "본인부담금 4,200원", "총액 12,000원", "냉장보관", "흔들어서 복용하세요",
            "예정 1일 3회",  # '예정'은 약 이름이 아님
            "코푸시럽 5mL 1일 3회 3일분",
        ])
        self.assertEqual(self.names(text), ["코푸시럽"])
        self.assertEqual(server.parse_medicine_text(text)["skipped_private_lines"], 8)

    def test_duplicates_and_limits(self):
        self.assertEqual(self.names("코푸시럽 5mL\n코푸 시럽 5mL\n코푸시럽 3mL"), ["코푸시럽"])
        many = "\n".join(f"테스트{chr(0xAC00 + i)}시럽 5mL" for i in range(40))
        self.assertEqual(len(self.names(many)), 20)

    def test_no_false_days_from_per_day_or_dates(self):
        c = self.one("코푸시럽 1일 3회")
        self.assertEqual((c["per_day"], c["days"]), (3, None))
        c = self.one("코푸시럽 12월 14일 5mL")
        self.assertIsNone(c["days"])


if __name__ == "__main__":
    unittest.main()
