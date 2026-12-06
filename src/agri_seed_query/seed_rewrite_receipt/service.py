"""M7 审定品种改写与跨区禁推阻断凭证台账服务门面。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from agri_seed_query.agronomy_query_expander.contracts import QueryExpansionPlan
from agri_seed_query.approval_catalog_ver.contracts import CatalogEditionSnapshot
from agri_seed_query.banned_seed_shield.contracts import ShieldAssessment
from agri_seed_query.climate_zone_router.contracts import ClimateRoutingDecision
from agri_seed_query.core import CatalogSQLiteStore
from agri_seed_query.crop_variety_equivalents.contracts import AliasResolutionResult
from agri_seed_query.dialect_token_mapper.contracts import NormalizedQueryView

from .contracts import (
    IssuedReceipt,
    ReceiptLedgerStats,
    ReceiptQueryFilter,
    ReceiptVerdictStatus,
    SeedRewriteReceipt,
)
from .ledger_store import ReceiptLedgerStore, make_idempotency_key, make_receipt_id


class SeedRewriteReceiptService:
    """将全链路改写方案与禁推阻断结果合成凭证，落盘 SQLite WAL 并支持原子导出。"""

    def __init__(self, store: CatalogSQLiteStore) -> None:
        self._store = store
        self._ledger = ReceiptLedgerStore(store)

    def _compose_receipt(
        self,
        query_id: str,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        resolutions: Sequence[AliasResolutionResult],
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        expansion: QueryExpansionPlan,
        span_evidence: Sequence[dict[str, Any]],
    ) -> SeedRewriteReceipt:
        """根据各模块契约结果确定最终处置状态并合成待落账凭证。"""
        has_cycle = any(item.cycle_detected for item in resolutions)
        tags: list[str] = [f"edition:{snapshot.edition_id}", f"zone:{routing.resolved_zone_id}"]

        if has_cycle and not shield.allowed_codes:
            status = ReceiptVerdictStatus.QUARANTINED_CYCLE
            blocking_notice = "亲本或别名替代链存在有向环，已隔离环状品种并拒绝自动改写。"
            tags.append("cycle_quarantined")
        elif shield.blocked_verdicts and not shield.allowed_codes:
            status = ReceiptVerdictStatus.BLOCKED_REGULATORY
            reasons = "；".join(v.reason for v in shield.blocked_verdicts[:2])
            blocking_notice = f"跨区禁推阻断单生效：{reasons}"
            tags.append("regulatory_blocked")
        elif routing.is_ood:
            status = ReceiptVerdictStatus.REJECTED_OOD
            blocking_notice = "；".join(routing.rejection_reasons) or "触发 OOD 置信拒识，不输出品种改写。"
            tags.append(routing.status.value.lower())
        elif not expansion.candidates:
            status = ReceiptVerdictStatus.EMPTY_SAFE_FALLBACK
            blocking_notice = shield.advisory_message or "未命中可用审定品种，已安全降级为空结果。"
            tags.append("empty_hit")
        else:
            status = ReceiptVerdictStatus.REWRITTEN_APPROVED
            blocking_notice = shield.advisory_message
            tags.append("approved_rewrite")

        if shield.warning_verdicts:
            tags.append("trial_warning")

        province_resolution = dict(routing.province_resolution)
        if province_resolution.get("zone_borrowed"):
            tags.append("borrowed_zone_conservative")
        elif province_resolution.get("match_method") in {"alias", "fuzzy"}:
            tags.append("province_normalized")

        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        receipt_id = make_receipt_id(
            query_id=query_id,
            raw_query=query_view.raw_query,
            edition_fingerprint=snapshot.config_fingerprint,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            created_at=created_at,
        )

        return SeedRewriteReceipt(
            receipt_id=receipt_id,
            query_id=query_id,
            raw_query=query_view.raw_query,
            cleaned_query=query_view.cleaned_query,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            edition_id=snapshot.edition_id,
            edition_fingerprint=snapshot.config_fingerprint,
            verdict_status=status,
            span_evidence=tuple(span_evidence),
            alias_resolutions=tuple(r.to_dict() for r in resolutions),
            routing_summary=routing.to_dict(),
            shield_summary=shield.to_dict(),
            expansions=tuple(c.to_dict() for c in expansion.candidates),
            blocking_notice=blocking_notice,
            created_at=created_at,
            audit_tags=tuple(tags),
            province_resolution=province_resolution,
        )

    def issue_or_replay(
        self,
        query_id: str,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        resolutions: Sequence[AliasResolutionResult],
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        expansion: QueryExpansionPlan,
        span_evidence: Sequence[dict[str, Any]] = (),
    ) -> IssuedReceipt:
        """签发凭证：同单号同内容跨秒重试返回已存凭证（幂等重放），不重复落账。"""
        receipt = self._compose_receipt(
            query_id=query_id,
            query_view=query_view,
            snapshot=snapshot,
            resolutions=resolutions,
            routing=routing,
            shield=shield,
            expansion=expansion,
            span_evidence=span_evidence,
        )
        idempotency_key = make_idempotency_key(
            query_id=query_id,
            raw_query=query_view.raw_query,
            province=routing.province,
            thermal_zone=routing.resolved_zone_id,
            edition_fingerprint=snapshot.config_fingerprint,
        )
        stored, inserted = self._ledger.save_receipt(receipt, idempotency_key)
        return IssuedReceipt(receipt=stored, replayed=not inserted)

    def issue_and_record_receipt(
        self,
        query_id: str,
        query_view: NormalizedQueryView,
        snapshot: CatalogEditionSnapshot,
        resolutions: Sequence[AliasResolutionResult],
        routing: ClimateRoutingDecision,
        shield: ShieldAssessment,
        expansion: QueryExpansionPlan,
        span_evidence: Sequence[dict[str, Any]] = (),
    ) -> SeedRewriteReceipt:
        """根据各模块契约结果确定最终处置状态并持久化台账凭证。"""
        return self.issue_or_replay(
            query_id=query_id,
            query_view=query_view,
            snapshot=snapshot,
            resolutions=resolutions,
            routing=routing,
            shield=shield,
            expansion=expansion,
            span_evidence=span_evidence,
        ).receipt

    def get_receipt(self, receipt_id: str) -> SeedRewriteReceipt | None:
        return self._ledger.get_receipt(receipt_id)

    def get_receipt_view(self, receipt_id: str) -> dict[str, Any] | None:
        """按凭证编号回查并附加目录回退/隔离失效标注。"""
        found = self._ledger.get_receipt(receipt_id)
        if found is None:
            return None
        return self._ledger.annotate_receipt_views([found])[0]

    def list_receipts(
        self,
        edition_id: str | None = None,
        province: str | None = None,
        verdict_status: str | None = None,
        limit: int = 20,
    ) -> list[SeedRewriteReceipt]:
        flt = ReceiptQueryFilter(
            edition_id=edition_id,
            province=province,
            verdict_status=verdict_status,
            limit=limit,
        )
        return self._ledger.query_receipts(flt)

    def list_receipt_views(
        self,
        edition_id: str | None = None,
        province: str | None = None,
        verdict_status: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """检索台账并为每条凭证附加目录回退/隔离失效标注。"""
        return self._ledger.annotate_receipt_views(
            self.list_receipts(
                edition_id=edition_id,
                province=province,
                verdict_status=verdict_status,
                limit=limit,
            )
        )

    def ledger_stats(self) -> ReceiptLedgerStats:
        return self._ledger.compute_stats()

    def export_audit_json(
        self,
        target_path: str | Path,
        edition_id: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        flt = ReceiptQueryFilter(edition_id=edition_id, limit=limit)
        return self._ledger.export_audit_snapshot(target_path, flt)
