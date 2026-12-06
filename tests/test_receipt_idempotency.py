"""存证幂等（同单号重试）、同秒并发独立落账与目录回退/隔离失效标注回归测试。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agri_seed_query.api import SeedQueryRuntime
from agri_seed_query.approval_catalog_ver import ApprovalCatalogService, FingerprintMismatchError
from agri_seed_query.core import CatalogSQLiteStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestReceiptIdempotencyAndConcurrency(unittest.TestCase):
    """同单号跨秒重试幂等一致、同秒并发存证各自独立不覆盖。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_idem_")
        self.db_path = Path(self._tmp.name) / "idem.sqlite3"
        self.runtime = SeedQueryRuntime(
            db_path=self.db_path,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_same_order_retry_across_seconds_returns_consistent_receipt(self) -> None:
        """同单号同内容跨秒重试：返回一致存证、不重复落账、显式标记幂等重放。"""
        first = self.runtime.rewrite_query(
            raw_query="先育三三五耐密", province="吉林", query_id="ORD-2026-0001"
        )
        self.assertFalse(first["idempotent_replay"])
        time.sleep(1.1)  # 跨秒
        second = self.runtime.rewrite_query(
            raw_query="先育三三五耐密", province="吉林", query_id="ORD-2026-0001"
        )
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(first["receipt"]["receipt_id"], second["receipt"]["receipt_id"])
        self.assertEqual(first["receipt"]["created_at"], second["receipt"]["created_at"])
        stats = self.runtime.receipt_service.ledger_stats()
        self.assertEqual(stats.total_receipts, 1)

    def test_same_order_with_different_content_yields_independent_receipts(self) -> None:
        """同单号但请求内容不同属不同来单：各自独立落账，互不覆盖。"""
        one = self.runtime.rewrite_query(
            raw_query="先育三三五耐密", province="吉林", query_id="ORD-DUP"
        )
        other = self.runtime.rewrite_query(
            raw_query="郑丹九五八抗倒", province="河南", query_id="ORD-DUP"
        )
        self.assertNotEqual(one["receipt"]["receipt_id"], other["receipt"]["receipt_id"])
        self.assertEqual(self.runtime.receipt_service.ledger_stats().total_receipts, 2)

    def test_concurrent_same_second_queries_independent_receipts(self) -> None:
        """同秒并发查种（不同单号）：存证各自独立、编号互不相同、不相互覆盖。"""
        barrier = threading.Barrier(8)
        results: list[dict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            try:
                barrier.wait(timeout=10)
                outcome = self.runtime.rewrite_query(
                    raw_query="先育三三五耐密",
                    province="吉林",
                    query_id=f"ORD-CONC-{idx:02d}",
                )
                with lock:
                    results.append(outcome)
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        receipt_ids = {r["receipt"]["receipt_id"] for r in results}
        self.assertEqual(len(receipt_ids), 8, "同秒并发来单凭证编号必须各自独立")
        self.assertFalse(any(r["idempotent_replay"] for r in results))
        self.assertEqual(self.runtime.receipt_service.ledger_stats().total_receipts, 8)
        # 每条存证内容完整可回查（未被他人覆盖）
        for r in results:
            view = self.runtime.receipt_service.get_receipt_view(r["receipt"]["receipt_id"])
            self.assertIsNotNone(view)
            self.assertEqual(view["query_id"], r["receipt"]["query_id"])

    def test_concurrent_identical_retry_collapses_to_single_receipt(self) -> None:
        """同单号同内容并发重试：唯一索引兜底，全链路只落一条账且返回一致。"""
        barrier = threading.Barrier(6)
        outcomes: list[dict] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait(timeout=10)
            outcome = self.runtime.rewrite_query(
                raw_query="郑丹九五八抗倒", province="河南", query_id="ORD-RACE-1"
            )
            with lock:
                outcomes.append(outcome)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(outcomes), 6)
        receipt_ids = {o["receipt"]["receipt_id"] for o in outcomes}
        self.assertEqual(len(receipt_ids), 1)
        self.assertEqual(self.runtime.receipt_service.ledger_stats().total_receipts, 1)
        self.assertEqual(sum(1 for o in outcomes if not o["idempotent_replay"]), 1)

    def test_legacy_ledger_migrated_with_idempotency_key(self) -> None:
        """历史旧表结构自动迁移：补幂等键列、回填唯一键并建立唯一索引。"""
        legacy_path = Path(self._tmp.name) / "legacy.sqlite3"
        conn = sqlite3.connect(str(legacy_path))
        conn.executescript(
            """
            CREATE TABLE seed_rewrite_receipts (
                receipt_id TEXT PRIMARY KEY,
                query_id TEXT NOT NULL,
                raw_query TEXT NOT NULL,
                province TEXT NOT NULL,
                thermal_zone TEXT NOT NULL,
                edition_id TEXT NOT NULL,
                edition_fingerprint TEXT NOT NULL,
                verdict_status TEXT NOT NULL,
                blocked_count INTEGER NOT NULL,
                expansion_count INTEGER NOT NULL,
                receipt_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO seed_rewrite_receipts (
                receipt_id, query_id, raw_query, province, thermal_zone,
                edition_id, edition_fingerprint, verdict_status,
                blocked_count, expansion_count, receipt_json, created_at
            ) VALUES ('RCPT-LEGACY1', 'ORD-OLD', '先玉335', '吉林', 'NORTHEAST_COLD',
                      'NAT-2025-Q4', 'fp', 'REWRITTEN_APPROVED', 0, 1, '{}', '2026-01-01T00:00:00Z')
            """
        )
        conn.commit()
        conn.close()

        store = CatalogSQLiteStore(legacy_path)
        with store.connect() as check:
            cols = {
                str(row["name"])
                for row in check.execute("PRAGMA table_info(seed_rewrite_receipts)").fetchall()
            }
            self.assertIn("idempotency_key", cols)
            row = check.execute(
                "SELECT idempotency_key FROM seed_rewrite_receipts WHERE receipt_id = 'RCPT-LEGACY1'"
            ).fetchone()
            self.assertTrue(str(row["idempotency_key"]).startswith("ORD-OLD|legacy|"))
            indexes = {
                str(r["name"])
                for r in check.execute(
                    "PRAGMA index_list(seed_rewrite_receipts)"
                ).fetchall()
            }
            self.assertIn("ux_receipts_idempotency", indexes)


class TestReceiptInvalidationAfterRollbackAndQuarantine(unittest.TestCase):
    """目录遭回退/隔离后，历史存证回查结果显式标为失效。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_inval_")
        self.db_path = Path(self._tmp.name) / "inval.sqlite3"
        self.runtime = SeedQueryRuntime(
            db_path=self.db_path,
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rollback_marks_historical_receipts_invalidated(self) -> None:
        """v1->v2 升级后回滚 v1：v2 时期凭证在列表/详情/导出回查中均显式标失效。"""
        self.runtime.activate_catalog(catalog_path=SAMPLE_DIR / "approval_catalog_v2.json")
        v2_outcome = self.runtime.rewrite_query(
            raw_query="新先玉 抗茎腐", province="河南", query_id="ORD-V2-ERA"
        )
        v2_receipt_id = v2_outcome["receipt"]["receipt_id"]

        # 回滚前：生效版本凭证为 VALID
        pre = self.runtime.receipt_service.get_receipt_view(v2_receipt_id)
        self.assertEqual(pre["evidence_validity"], "VALID")

        rollback = self.runtime.catalog_service.rollback("NAT-2025-Q4")
        self.assertEqual(rollback.action, "ROLLBACK")

        # 回滚后：v2 被标记 ROLLED_BACK，其历史存证显式失效
        states = self.runtime.catalog_service.get_edition_states(["NAT-2026-Q1"])
        self.assertEqual(states["NAT-2026-Q1"], "ROLLED_BACK")

        detail = self.runtime.receipt_service.get_receipt_view(v2_receipt_id)
        self.assertEqual(detail["evidence_validity"], "INVALIDATED_CATALOG_ROLLBACK")
        self.assertEqual(detail["edition_state"], "ROLLED_BACK")
        self.assertIn("失效", detail["validity_note"])

        listed = self.runtime.receipt_service.list_receipt_views(edition_id="NAT-2026-Q1")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["evidence_validity"], "INVALIDATED_CATALOG_ROLLBACK")

        export_path = Path(self._tmp.name) / "audit" / "snapshot.json"
        self.runtime.receipt_service.export_audit_json(export_path)
        exported = json.loads(export_path.read_text(encoding="utf-8"))
        invalidated = [
            r for r in exported["receipts"]
            if r["evidence_validity"] == "INVALIDATED_CATALOG_ROLLBACK"
        ]
        self.assertEqual(len(invalidated), 1)

        # 回滚后新生效的 v1 凭证仍为 VALID
        v1_outcome = self.runtime.rewrite_query(
            raw_query="先育三三五耐密", province="吉林", query_id="ORD-V1-BACK"
        )
        v1_view = self.runtime.receipt_service.get_receipt_view(
            v1_outcome["receipt"]["receipt_id"]
        )
        self.assertEqual(v1_view["evidence_validity"], "VALID")

    def test_quarantined_catalog_invalidates_its_receipts(self) -> None:
        """目录版本被隔离（指纹篡改）后，其历史存证回查显式标为失效且禁止再激活。"""
        outcome = self.runtime.rewrite_query(
            raw_query="先育三三五耐密", province="吉林", query_id="ORD-PRE-QUAR"
        )
        receipt_id = outcome["receipt"]["receipt_id"]
        edition_id = outcome["receipt"]["edition_id"]

        # 模拟离线篡改持久化载荷（不同步指纹）
        with self.runtime.store.connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM catalog_editions WHERE edition_id = ?",
                (edition_id,),
            ).fetchone()
            tampered = json.loads(str(row["payload_json"]))
            tampered["varieties"][0]["status"] = "REVOKED"
            conn.execute(
                "UPDATE catalog_editions SET payload_json = ? WHERE edition_id = ?",
                (json.dumps(tampered, ensure_ascii=False), edition_id),
            )

        with self.assertRaises(FingerprintMismatchError):
            self.runtime.catalog_service.activate(edition_id, canary_ratio=1.0)

        states = self.runtime.catalog_service.get_edition_states([edition_id])
        self.assertEqual(states[edition_id], "QUARANTINED")

        view = self.runtime.receipt_service.get_receipt_view(receipt_id)
        self.assertEqual(view["evidence_validity"], "INVALIDATED_CATALOG_QUARANTINED")
        self.assertEqual(view["edition_state"], "QUARANTINED")
        self.assertIn("失效", view["validity_note"])

        # 隔离版本禁止重新激活（即使载荷被改回一致）
        with self.runtime.store.connect() as conn:
            original = json.loads(
                (SAMPLE_DIR / "approval_catalog_v1.json").read_text(encoding="utf-8")
            )
            conn.execute(
                "UPDATE catalog_editions SET payload_json = ? WHERE edition_id = ?",
                (json.dumps(original, ensure_ascii=False, sort_keys=True), edition_id),
            )
        with self.assertRaises(ValueError):
            self.runtime.catalog_service.activate(edition_id, canary_ratio=1.0)


if __name__ == "__main__":
    unittest.main()
