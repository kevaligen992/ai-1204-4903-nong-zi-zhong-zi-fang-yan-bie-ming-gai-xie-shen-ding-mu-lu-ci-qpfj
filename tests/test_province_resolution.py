"""来单省份裁定（偏远/错写/未知产区处置口径）与判别依据落证回归测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agri_seed_query.api import SeedQueryRuntime
from agri_seed_query.approval_catalog_ver import ApprovalCatalogService
from agri_seed_query.climate_zone_router import (
    ClimateZoneRouterService,
    ProvinceMatchMethod,
)
from agri_seed_query.core import CatalogSQLiteStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class TestProvinceResolutionRuling(unittest.TestCase):
    """M4 省份裁定引擎：规范化、偏远映射、未知兜底的确定性口径。"""

    def setUp(self) -> None:
        self.router = ClimateZoneRouterService()

    def test_exact_alias_and_suffix_normalization(self) -> None:
        """精确命中、行政后缀剥离与别名映射均归一至配置产区并交代依据。"""
        exact = self.router.resolve_province("吉林")
        self.assertEqual(exact.match_method, ProvinceMatchMethod.EXACT)
        self.assertEqual(exact.zone_id, "NORTHEAST_COLD")
        self.assertTrue(exact.matched_configured)
        self.assertFalse(exact.conservative_shield)
        self.assertEqual(exact.shield_provinces, ())

        suffixed = self.router.resolve_province("内蒙古自治区")
        self.assertEqual(suffixed.normalized_province, "内蒙古")
        self.assertEqual(suffixed.match_method, ProvinceMatchMethod.EXACT)

        alias = self.router.resolve_province("内蒙")
        self.assertEqual(alias.match_method, ProvinceMatchMethod.ALIAS)
        self.assertEqual(alias.normalized_province, "内蒙古")
        self.assertEqual(alias.zone_id, "NORTHEAST_COLD")
        self.assertIn("别名", alias.basis)

    def test_misspelled_province_fuzzy_matched_with_basis(self) -> None:
        """错写省份（编辑距离 1）模糊归一至配置产区，判别依据注明距离。"""
        fuzzy = self.router.resolve_province("吉琳")
        self.assertEqual(fuzzy.match_method, ProvinceMatchMethod.FUZZY)
        self.assertEqual(fuzzy.normalized_province, "吉林")
        self.assertTrue(fuzzy.matched_configured)
        self.assertFalse(fuzzy.conservative_shield)
        self.assertIn("编辑距离", fuzzy.basis)

    def test_ambiguous_misspelling_falls_back_to_unknown(self) -> None:
        """并列最小编辑距离（河东->河南/山东/河北）存在歧义，不得误判，落未知兜底。"""
        ambiguous = self.router.resolve_province("河东")
        self.assertEqual(ambiguous.match_method, ProvinceMatchMethod.UNKNOWN_BORROWED)
        self.assertFalse(ambiguous.matched_configured)
        self.assertTrue(ambiguous.conservative_shield)

    def test_remote_province_borrows_neighbor_zone_conservatively(self) -> None:
        """偏远省份借用邻近主产区规则并启用保守禁推并集。"""
        remote = self.router.resolve_province("青海")
        self.assertEqual(remote.match_method, ProvinceMatchMethod.REMOTE_MAPPED)
        self.assertEqual(remote.zone_id, "NORTHWEST_IRRIGATED")
        self.assertTrue(remote.zone_borrowed)
        self.assertTrue(remote.conservative_shield)
        self.assertIn("甘肃", remote.shield_provinces)
        self.assertIn("新疆", remote.shield_provinces)
        self.assertIn("借用", remote.basis)

    def test_unknown_province_borrows_default_zone_without_blanket_reject(self) -> None:
        """完全未知省份借用默认主产区继续服务（不一律拒答），保守拦截并提示复核。"""
        unknown = self.router.resolve_province("火星省")
        self.assertEqual(unknown.match_method, ProvinceMatchMethod.UNKNOWN_BORROWED)
        self.assertEqual(unknown.zone_id, "HUANGHUAI_SUMMER")
        self.assertTrue(unknown.zone_borrowed)
        self.assertTrue(unknown.conservative_shield)
        self.assertGreaterEqual(len(unknown.shield_provinces), 3)
        self.assertIn("不一律拒答", unknown.basis)

    def test_explicit_zone_with_unknown_province_stays_conservative(self) -> None:
        """显式指定积温带但省份未知：积温带不属借用，禁推仍按保守并集执行。"""
        res = self.router.resolve_province("火星省", requested_zone="NORTHEAST_COLD")
        self.assertEqual(res.zone_id, "NORTHEAST_COLD")
        self.assertEqual(res.zone_source, "requested")
        self.assertFalse(res.zone_borrowed)
        self.assertTrue(res.conservative_shield)
        self.assertIn("黑龙江", res.shield_provinces)


class TestProvinceRulingEndToEnd(unittest.TestCase):
    """省份裁定贯通寻种入口与存证回查入口：判别依据落证、保守口径防误放。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_prov_e2e_")
        self.runtime = SeedQueryRuntime(
            db_path=Path(self._tmp.name) / "prov.sqlite3",
            bootstrap_catalog=SAMPLE_DIR / "approval_catalog_v1.json",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_misspelled_province_query_served_and_basis_recorded(self) -> None:
        """错写省份来单正常改写放行，判别依据写入存证并可回查。"""
        outcome = self.runtime.rewrite_query(
            raw_query="先育三三五耐密",
            province="吉琳",
            query_id="PROV-FUZZY-01",
        )
        self.assertEqual(outcome["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        resolution = outcome["province_resolution"]
        self.assertEqual(resolution["match_method"], "fuzzy")
        self.assertEqual(resolution["normalized_province"], "吉林")
        self.assertTrue(resolution["basis"])

        view = self.runtime.receipt_service.get_receipt_view(outcome["receipt"]["receipt_id"])
        self.assertIsNotNone(view)
        self.assertEqual(view["province_resolution"]["normalized_province"], "吉林")
        self.assertIn("编辑距离", view["province_resolution"]["basis"])
        self.assertEqual(view["evidence_validity"], "VALID")

    def test_unknown_province_not_blanket_rejected_but_conservative(self) -> None:
        """未知产区来单不一律拒答：合法品种仍放行，但凭证标注保守口径与复核提示。"""
        outcome = self.runtime.rewrite_query(
            raw_query="郑丹九五八抗倒",
            province="火星省",
            query_id="PROV-UNKNOWN-01",
        )
        self.assertEqual(outcome["receipt"]["verdict_status"], "REWRITTEN_APPROVED")
        shield_summary = outcome["receipt"]["shield_summary"]
        self.assertEqual(shield_summary["enforcement_mode"], "CONSERVATIVE_BORROWED_ZONE")
        self.assertIn("人工复核", shield_summary["advisory_message"])
        self.assertIn("borrowed_zone_conservative", outcome["receipt"]["audit_tags"])

    def test_conservative_union_blocks_cross_region_banned_seed(self) -> None:
        """关键防误放：未知省份借用黄淮海规则时，省禁推品种按全带并集拦截。"""
        self.runtime.activate_catalog(catalog_path=SAMPLE_DIR / "approval_catalog_v2.json")
        # 对照：精确吉林来单查先玉335 在 v2 下仍放行（非禁推省份）
        allowed = self.runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="吉林",
            query_id="PROV-CTRL-JL",
        )
        self.assertEqual(allowed["receipt"]["verdict_status"], "REWRITTEN_APPROVED")

        # 未知省份借用黄淮海主产区：先玉335 在河南/安徽禁推，保守并集必须拦截
        blocked = self.runtime.rewrite_query(
            raw_query="大棒335 耐密",
            province="火星省",
            query_id="PROV-UNKNOWN-BLOCK",
        )
        self.assertEqual(blocked["receipt"]["verdict_status"], "BLOCKED_REGULATORY")
        self.assertEqual(
            blocked["receipt"]["shield_summary"]["enforcement_mode"],
            "CONSERVATIVE_BORROWED_ZONE",
        )
        blocked_rules = {
            v["winning_rule_id"]
            for v in blocked["receipt"]["shield_summary"]["blocked_verdicts"]
        }
        self.assertIn("R-PROV-335-HN", blocked_rules)


if __name__ == "__main__":
    unittest.main()
