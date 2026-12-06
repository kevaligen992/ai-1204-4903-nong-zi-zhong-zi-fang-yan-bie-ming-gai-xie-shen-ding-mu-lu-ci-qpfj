"""审定品种改写与跨区禁推阻断凭证 SQLite WAL 台账与原子 JSON 快照引擎。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agri_seed_query.core import CatalogSQLiteStore, atomic_write_json

from .contracts import (
    ReceiptLedgerStats,
    ReceiptQueryFilter,
    ReceiptVerdictStatus,
    SeedRewriteReceipt,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_receipt_id(
    query_id: str,
    raw_query: str,
    edition_fingerprint: str,
    province: str,
    thermal_zone: str,
    created_at: str,
) -> str:
    """生成带时间与指纹熵的确定性前缀凭证编号。"""
    seed = f"{query_id}|{raw_query}|{edition_fingerprint}|{province}|{thermal_zone}|{created_at}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12].upper()
    return f"RCPT-{digest}"


def make_idempotency_key(
    query_id: str,
    raw_query: str,
    province: str,
    thermal_zone: str,
    edition_fingerprint: str,
) -> str:
    """生成来单幂等键：同单号同请求内容跨秒重试命中同一键，不重复落账。"""
    content = f"{raw_query}|{province}|{thermal_zone}|{edition_fingerprint}"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16].upper()
    return f"{query_id}|{digest}"


# 目录版本生命周期 -> 存证有效性标注口径（回查时显式交代，不改写历史凭证本体）
EDITION_STATE_VALIDITY: dict[str, tuple[str, str]] = {
    "ACTIVE": ("VALID", "凭证所依据的审定目录版本当前仍在生效。"),
    "CANARY": ("VALID", "凭证所依据的审定目录版本当前处于灰度生效中。"),
    "STAGED": ("VALID", "凭证所依据的审定目录版本已轮换下线，属正常版本更替，凭证作为历史决策记录仍有效。"),
    "ROLLED_BACK": (
        "INVALIDATED_CATALOG_ROLLBACK",
        "凭证所依据的审定目录版本已被回退（ROLLED_BACK），该历史存证显式标记为失效，不得作为推广依据。",
    ),
    "QUARANTINED": (
        "INVALIDATED_CATALOG_QUARANTINED",
        "凭证所依据的审定目录版本已被隔离（QUARANTINED），该历史存证显式标记为失效，不得作为推广依据。",
    ),
}

MISSING_EDITION_VALIDITY: tuple[str, str] = (
    "INVALIDATED_EDITION_MISSING",
    "凭证所依据的审定目录版本记录缺失，历史存证显式标记为失效。",
)


def annotate_validity(receipt_dict: dict[str, Any], edition_state: str | None) -> dict[str, Any]:
    """按目录版本当前状态为回查凭证附加显式有效性标注（回退/隔离即失效）。"""
    validity, note = EDITION_STATE_VALIDITY.get(
        str(edition_state or ""), MISSING_EDITION_VALIDITY
    )
    annotated = dict(receipt_dict)
    annotated["edition_state"] = edition_state if edition_state else "MISSING"
    annotated["evidence_validity"] = validity
    annotated["validity_note"] = note
    return annotated


class ReceiptLedgerStore:
    """将改写方案与禁推阻断凭证写入 SQLite WAL，并支持原子 JSON 审计导出。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store

    def save_receipt(
        self,
        receipt: SeedRewriteReceipt,
        idempotency_key: str,
    ) -> tuple[SeedRewriteReceipt, bool]:
        """持久化单条凭证至 SQLite WAL 表。

        幂等口径：``idempotency_key`` 冲突（同单号同内容跨秒重试）时不覆盖、
        不重复落账，直接回读已存凭证返回；凭证落账后不可改写。
        返回 ``(凭证, 是否新落账)``。
        """
        payload = receipt.to_dict()
        blocked_count = len(receipt.shield_summary.get("blocked_verdicts", []))
        expansion_count = len(receipt.expansions)
        serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True)

        with self._store.connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO seed_rewrite_receipts (
                    receipt_id, query_id, raw_query, province, thermal_zone,
                    edition_id, edition_fingerprint, verdict_status,
                    blocked_count, expansion_count, receipt_json, idempotency_key, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    receipt.receipt_id,
                    receipt.query_id,
                    receipt.raw_query,
                    receipt.province,
                    receipt.thermal_zone,
                    receipt.edition_id,
                    receipt.edition_fingerprint,
                    receipt.verdict_status.value,
                    blocked_count,
                    expansion_count,
                    serialized,
                    idempotency_key,
                    receipt.created_at,
                ),
            )
            if cursor.rowcount == 1:
                return receipt, True
            row = conn.execute(
                "SELECT receipt_json FROM seed_rewrite_receipts WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if row is None:  # 理论上不可达：唯一索引保证冲突行存在
            raise RuntimeError(f"幂等键冲突但回读失败：{idempotency_key}")
        return self._deserialize_receipt(json.loads(str(row["receipt_json"]))), False

    def fetch_edition_states(self, edition_ids: list[str] | tuple[str, ...]) -> dict[str, str]:
        """批量回查凭证所依据目录版本的当前生命周期状态（core 同库表联结）。"""
        unique_ids = sorted({str(e) for e in edition_ids if e})
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._store.connect() as conn:
            rows = conn.execute(
                f"SELECT edition_id, state FROM catalog_editions WHERE edition_id IN ({placeholders})",
                tuple(unique_ids),
            ).fetchall()
        return {str(row["edition_id"]): str(row["state"]) for row in rows}

    def annotate_receipt_views(self, receipts: list[SeedRewriteReceipt]) -> list[dict[str, Any]]:
        """为回查结果批量附加目录回退/隔离失效标注。"""
        states = self.fetch_edition_states([r.edition_id for r in receipts])
        return [
            annotate_validity(r.to_dict(), states.get(r.edition_id))
            for r in receipts
        ]

    def get_receipt(self, receipt_id: str) -> SeedRewriteReceipt | None:
        """按凭证编号精确查询单条审计凭证。"""
        with self._store.connect() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM seed_rewrite_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        if row is None:
            return None
        return self._deserialize_receipt(json.loads(str(row["receipt_json"])))

    def query_receipts(self, query_filter: ReceiptQueryFilter) -> list[SeedRewriteReceipt]:
        """按审定版本、省份或最终状态多条件分页检索台账凭证。"""
        clauses: list[str] = []
        params: list[Any] = []
        if query_filter.edition_id:
            clauses.append("edition_id = ?")
            params.append(query_filter.edition_id)
        if query_filter.province:
            clauses.append("province = ?")
            params.append(query_filter.province)
        if query_filter.verdict_status:
            clauses.append("verdict_status = ?")
            params.append(query_filter.verdict_status)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = max(1, min(int(query_filter.limit), 200))
        params.append(limit_val)

        sql = (
            "SELECT receipt_json FROM seed_rewrite_receipts "
            f"{where_sql} ORDER BY created_at DESC, rowid DESC LIMIT ?"
        )
        with self._store.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._deserialize_receipt(json.loads(str(r["receipt_json"]))) for r in rows]

    def compute_stats(self) -> ReceiptLedgerStats:
        """统计台账中各类处置状态、各审定版本及拦截条目汇总。"""
        with self._store.connect() as conn:
            total_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(blocked_count), 0) AS blk,
                       COALESCE(SUM(expansion_count), 0) AS exp
                FROM seed_rewrite_receipts
                """
            ).fetchone()
            status_rows = conn.execute(
                "SELECT verdict_status, COUNT(*) AS cnt FROM seed_rewrite_receipts GROUP BY verdict_status"
            ).fetchall()
            edition_rows = conn.execute(
                "SELECT edition_id, COUNT(*) AS cnt FROM seed_rewrite_receipts GROUP BY edition_id"
            ).fetchall()

        return ReceiptLedgerStats(
            total_receipts=int(total_row["cnt"]) if total_row else 0,
            by_status={str(r["verdict_status"]): int(r["cnt"]) for r in status_rows},
            by_edition={str(r["edition_id"]): int(r["cnt"]) for r in edition_rows},
            total_blocked_items=int(total_row["blk"]) if total_row else 0,
            total_expansions=int(total_row["exp"]) if total_row else 0,
        )

    def export_audit_snapshot(
        self,
        target_path: str | Path,
        query_filter: ReceiptQueryFilter | None = None,
    ) -> dict[str, Any]:
        """以原子写入方式导出带统计摘要与失效标注的 JSON 审计台账快照。"""
        flt = query_filter or ReceiptQueryFilter(limit=200)
        receipts = self.query_receipts(flt)
        stats = self.compute_stats()
        snapshot_payload = {
            "exported_at": _utc_now_iso(),
            "filter": flt.to_dict(),
            "stats": stats.to_dict(),
            "receipts": self.annotate_receipt_views(receipts),
        }
        written = atomic_write_json(target_path, snapshot_payload)
        return {
            "path": str(written),
            "exported_count": len(receipts),
            "stats": stats.to_dict(),
        }

    @staticmethod
    def _deserialize_receipt(raw: dict[str, Any]) -> SeedRewriteReceipt:
        return SeedRewriteReceipt(
            receipt_id=str(raw["receipt_id"]),
            query_id=str(raw["query_id"]),
            raw_query=str(raw["raw_query"]),
            cleaned_query=str(raw["cleaned_query"]),
            province=str(raw["province"]),
            thermal_zone=str(raw["thermal_zone"]),
            edition_id=str(raw["edition_id"]),
            edition_fingerprint=str(raw["edition_fingerprint"]),
            verdict_status=ReceiptVerdictStatus(str(raw["verdict_status"])),
            span_evidence=tuple(raw.get("span_evidence", ())),
            alias_resolutions=tuple(raw.get("alias_resolutions", ())),
            routing_summary=dict(raw.get("routing_summary", {})),
            shield_summary=dict(raw.get("shield_summary", {})),
            expansions=tuple(raw.get("expansions", ())),
            blocking_notice=str(raw.get("blocking_notice", "")),
            created_at=str(raw["created_at"]),
            audit_tags=tuple(str(t) for t in raw.get("audit_tags", ())),
            province_resolution=dict(raw.get("province_resolution", {})),
        )
