"""试算与更正规则的单元测试 / API 端到端测试。

直接运行：python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path


class _TempDB(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        os.environ["APP_DB_PATH"] = self.db_path
        # 确保配置在导入应用前读到临时路径
        from app import config, db

        config.DB_PATH = Path(self.db_path)
        db.DB_PATH = Path(self.db_path)
        self.db = db
        self.conn = db.connect(self.db_path)
        db.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()
        os.environ.pop("APP_DB_PATH", None)

    def seed_sessions(self, rows):
        with self.db.write_tx(self.conn):
            self.db.upsert_sessions(self.conn, rows)

    def set_table(self, entries):
        with self.db.write_tx(self.conn):
            rev = self.db.replace_probabilities(self.conn, entries)
        return rev

    def force_table(self, entries):
        """直接写入概率表（不经更正校验），用于模拟已提交的零概率历史状态。"""
        with self.db.write_tx(self.conn):
            self.conn.execute("DELETE FROM probabilities")
            self.conn.executemany(
                "INSERT INTO probabilities(branch_id, slot_start, slot_end, p_simple, p_standard) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (e["branch_id"], self.db.parse_hhmm(e["slot_start"]),
                     self.db.parse_hhmm_end(e["slot_end"]), e["p_simple"], e["p_standard"])
                    for e in entries
                ],
            )

    def valid_table(self):
        return [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "24:00",
             "p_simple": 0.5, "p_standard": 0.5},
        ]


class EstimatorTests(_TempDB):
    def _rows(self):
        # 阈值 500：>=500 策略选 simple，<500 选 standard
        return [
            # 匹配 simple，概率 0.5，取件
            dict(session_id="S1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
            # 匹配 simple，概率 0.5，未取件
            dict(session_id="S2", branch_id="B1", displayed_at_utc="2026-12-01T09:00:00Z",
                 latency_ms=700, layout="simple", picked_up=False),
            # 匹配 standard，概率 0.5，取件
            dict(session_id="S3", branch_id="B1", displayed_at_utc="2026-12-01T10:00:00Z",
                 latency_ms=100, layout="standard", picked_up=True),
            # 实际 standard 但策略应为 simple（不匹配，剔除）
            dict(session_id="S4", branch_id="B1", displayed_at_utc="2026-12-01T11:00:00Z",
                 latency_ms=800, layout="standard", picked_up=True),
        ]

    def test_weighted_rate_basic(self):
        self.seed_sessions(self._rows())
        self.set_table(self.valid_table())
        from app import estimator

        with self.db.read_tx(self.conn):
            res = estimator.calculate(self.conn, 500)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["matched_count"], 3)  # S4 被剔除
        # 权重均为 2：加权取件率 = (2+0+2)/6 = 2/3
        self.assertAlmostEqual(res["weighted_pickup_rate"], 2 / 3, places=9)
        self.assertAlmostEqual(res["weight_sum"], 6.0, places=9)

    def test_no_matching_sessions(self):
        # 全部实际版式都与策略相反
        rows = [
            dict(session_id="T1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=900, layout="standard", picked_up=True),
            dict(session_id="T2", branch_id="B1", displayed_at_utc="2026-12-01T09:00:00Z",
                 latency_ms=100, layout="simple", picked_up=False),
        ]
        self.seed_sessions(rows)
        self.set_table(self.valid_table())
        from app import estimator

        with self.db.read_tx(self.conn):
            res = estimator.calculate(self.conn, 500)
        self.assertEqual(res["status"], "no_matching_sessions")
        self.assertNotIn("weighted_pickup_rate", res)

    def test_zero_probability_lists_branch_and_slot(self):
        rows = [
            dict(session_id="Z1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
        ]
        self.seed_sessions(rows)
        table = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "12:00",
             "p_simple": 0.0, "p_standard": 1.0},
            {"branch_id": "B1", "slot_start": "12:00", "slot_end": "24:00",
             "p_simple": 0.5, "p_standard": 0.5},
        ]
        self.force_table(table)
        from app import estimator

        with self.db.read_tx(self.conn):
            res = estimator.calculate(self.conn, 500)
        self.assertEqual(res["status"], "zero_probability")
        self.assertNotIn("weighted_pickup_rate", res)
        self.assertEqual(res["zero_probability_slots"][0]["branch_id"], "B1")
        self.assertEqual(res["zero_probability_slots"][0]["slot_start"], "00:00")
        self.assertEqual(res["zero_probability_slots"][0]["slot_end"], "12:00")
        self.assertEqual(res["zero_probability_slots"][0]["policy_layout"], "simple")

    def test_weights_are_inverse_probability(self):
        rows = [
            dict(session_id="W1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),   # p=0.25, w=4
            dict(session_id="W2", branch_id="B1", displayed_at_utc="2026-12-01T20:00:00Z",
                 latency_ms=100, layout="standard", picked_up=False),  # p=0.9, w=1/0.9
        ]
        self.seed_sessions(rows)
        table = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "12:00",
             "p_simple": 0.25, "p_standard": 0.75},
            {"branch_id": "B1", "slot_start": "12:00", "slot_end": "24:00",
             "p_simple": 0.1, "p_standard": 0.9},
        ]
        with self.db.write_tx(self.conn):
            self.db.replace_probabilities(self.conn, table)
        from app import estimator

        with self.db.read_tx(self.conn):
            res = estimator.calculate(self.conn, 500)
        self.assertEqual(res["status"], "ok")
        expected_rate = 4.0 / (4.0 + 1.0 / 0.9)
        self.assertAlmostEqual(res["weighted_pickup_rate"], expected_rate, places=9)
        weights = {s["session_id"]: s["weight"] for s in res["sessions"]}
        self.assertAlmostEqual(weights["W1"], 4.0, places=9)
        self.assertAlmostEqual(weights["W2"], 1.0 / 0.9, places=9)


class TableValidationTests(_TempDB):
    def test_overlapping_slots_rejected_and_keeps_old(self):
        rows = [
            dict(session_id="V1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
        ]
        self.seed_sessions(rows)
        rev1 = self.set_table(self.valid_table())
        bad = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "10:00",
             "p_simple": 0.5, "p_standard": 0.5},
            {"branch_id": "B1", "slot_start": "09:00", "slot_end": "24:00",
             "p_simple": 0.5, "p_standard": 0.5},
        ]
        with self.assertRaises(self.db.ProbabilityTableError):
            with self.db.write_tx(self.conn):
                self.db.replace_probabilities(self.conn, bad)
        with self.db.read_tx(self.conn):
            self.assertEqual(len(self.db.list_probabilities(self.conn)), 1)
            self.assertEqual(self.db.get_revision(self.conn), rev1)
    def test_missing_slot_rejected(self):
        rows = [
            dict(session_id="M1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
        ]
        self.seed_sessions(rows)
        bad = [
            {"branch_id": "B1", "slot_start": "12:00", "slot_end": "24:00",
             "p_simple": 0.5, "p_standard": 0.5},
        ]
        with self.assertRaises(self.db.ProbabilityTableError):
            self.set_table(bad)

    def test_zero_actual_probability_rejected(self):
        rows = [
            dict(session_id="P1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
        ]
        self.seed_sessions(rows)
        bad = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "24:00",
             "p_simple": 0.0, "p_standard": 1.0},
        ]
        with self.assertRaises(self.db.ProbabilityTableError):
            self.set_table(bad)

    def test_adjacent_slots_are_not_overlap(self):
        rows = [
            dict(session_id="A1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
            dict(session_id="A2", branch_id="B1", displayed_at_utc="2026-12-01T12:00:00Z",
                 latency_ms=600, layout="simple", picked_up=False),
        ]
        self.seed_sessions(rows)
        ok = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "12:00",
             "p_simple": 0.4, "p_standard": 0.6},
            {"branch_id": "B1", "slot_start": "12:00", "slot_end": "24:00",
             "p_simple": 0.6, "p_standard": 0.4},
        ]
        rev = self.set_table(ok)
        self.assertEqual(rev, 2)
        # 12:00 整落在第二个时段（含起不含止验证）
        slot = self.db.find_slot(self.conn, "B1", 12 * 60)
        self.assertEqual(slot["p_simple"], 0.6)
        slot2 = self.db.find_slot(self.conn, "B1", 12 * 60 - 1)
        self.assertEqual(slot2["p_simple"], 0.4)

    def test_invalid_time_and_probability(self):
        self.seed_sessions([
            dict(session_id="I1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
        ])
        for bad in [
            [{"branch_id": "B1", "slot_start": "12:00", "slot_end": "12:00",
              "p_simple": 0.5, "p_standard": 0.5}],
            [{"branch_id": "B1", "slot_start": "25:00", "slot_end": "24:00",
              "p_simple": 0.5, "p_standard": 0.5}],
            [{"branch_id": "B1", "slot_start": "00:00", "slot_end": "24:00",
              "p_simple": 1.2, "p_standard": 0.5}],
        ]:
            with self.assertRaises(self.db.ProbabilityTableError):
                self.set_table(bad)


class ApiTests(_TempDB):
    def _client(self):
        from fastapi.testclient import TestClient

        from app.main import app

        return TestClient(app)

    def _prepare(self):
        rows = [
            dict(session_id="S1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
            dict(session_id="S2", branch_id="B1", displayed_at_utc="2026-12-01T09:00:00Z",
                 latency_ms=700, layout="simple", picked_up=False),
            dict(session_id="S3", branch_id="B1", displayed_at_utc="2026-12-01T10:00:00Z",
                 latency_ms=100, layout="standard", picked_up=True),
        ]
        self.seed_sessions(rows)
        self.set_table([
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "24:00",
             "p_simple": 0.5, "p_standard": 0.5},
        ])

    def test_health_trial_and_threshold_reuse(self):
        self._prepare()
        client = self._client()
        self.assertEqual(client.get("/health").json()["probability_revision"], 2)
        r1 = client.post("/api/v1/trials", json={"threshold_ms": 500}).json()
        self.assertEqual(r1["status"], "ok")
        self.assertAlmostEqual(r1["weighted_pickup_rate"], 2 / 3, places=9)
        # 阈值提到 1000：全部延迟 <1000，策略全选 standard，只有 S3 匹配
        r2 = client.post("/api/v1/trials", json={"threshold_ms": 1000}).json()
        self.assertEqual(r2["matched_count"], 1)
        self.assertEqual(r2["sessions"][0]["session_id"], "S3")
        self.assertEqual(r2["probability_revision"], 2)

    def test_replace_ok_then_trial_uses_new_table(self):
        self._prepare()
        client = self._client()
        new_table = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "24:00",
             "p_simple": 0.25, "p_standard": 0.75},
        ]
        resp = client.put("/api/v1/probabilities", json={"entries": new_table})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["probability_revision"], 3)
        got = client.get("/api/v1/probabilities").json()
        self.assertEqual(got["probability_revision"], 3)
        self.assertEqual(got["entries"][0]["p_simple"], 0.25)
        trial = client.post("/api/v1/trials", json={"threshold_ms": 500}).json()
        # S1 simple 取件(w=4)、S2 simple 未取件(w=4)、S3 standard 取件(w=1/0.75)
        expected = (4.0 + 1.0 / 0.75) / (4.0 + 4.0 + 1.0 / 0.75)
        self.assertAlmostEqual(trial["weighted_pickup_rate"], expected, places=9)

    def test_replace_rejected_keeps_old_table(self):
        self._prepare()
        client = self._client()
        bad = [
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "10:00",
             "p_simple": 0.5, "p_standard": 0.5},
            {"branch_id": "B1", "slot_start": "09:00", "slot_end": "24:00",
             "p_simple": 0.5, "p_standard": 0.5},
        ]
        resp = client.put("/api/v1/probabilities", json={"entries": bad})
        self.assertEqual(resp.status_code, 422)
        got = client.get("/api/v1/probabilities").json()
        self.assertEqual(got["probability_revision"], 2)
        self.assertEqual(len(got["entries"]), 1)

    def test_ingest_and_sessions_endpoint(self):
        self.set_table(self.valid_table())
        client = self._client()
        payload = {
            "sessions": [
                {"session_id": "X1", "branch_id": "B1",
                 "displayed_at_utc": "2026-12-01T08:00:00Z",
                 "latency_ms": 600, "layout": "simple", "picked_up": True}
            ]
        }
        resp = client.post("/api/v1/sessions/ingest", json=payload)
        self.assertEqual(resp.status_code, 200)
        listing = client.get("/api/v1/sessions").json()
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["sessions"][0]["session_id"], "X1")

    def test_zero_probability_via_api(self):
        self.seed_sessions([
            dict(session_id="Z1", branch_id="B1", displayed_at_utc="2026-12-01T08:00:00Z",
                 latency_ms=600, layout="simple", picked_up=True),
        ])
        self.force_table([
            {"branch_id": "B1", "slot_start": "00:00", "slot_end": "24:00",
             "p_simple": 0.0, "p_standard": 1.0},
        ])
        client = self._client()
        res = client.post("/api/v1/trials", json={"threshold_ms": 500}).json()
        self.assertEqual(res["status"], "zero_probability")
        self.assertEqual(res["zero_probability_slots"][0]["branch_id"], "B1")


if __name__ == "__main__":
    unittest.main()
