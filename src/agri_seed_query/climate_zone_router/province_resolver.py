"""来单省份规范化、偏远/错写省份裁定与未知产区处置口径引擎。

系统裁定口径（确定性，不随调用变化）：

1. 来单省份先做规范化：剥离行政后缀（省/市/自治区等）、别名映射、
   错别字模糊归一（编辑距离不超过阈值且唯一命中）。命中配置省份后按
   正常积温带路由处理，判别依据写入存证。
2. 偏远省份（配置 ``remote_province_zone_map``）借用邻近主产区积温带，
   减少空查；完全无法识别的省份借用默认主产区 ``fallback_zone_id``，
   不一律拒答，以保春耕服务连续性。
3. 凡属借用场景（偏远映射或未知兜底），合规层一律启用保守禁推并集：
   省级禁推规则按借用积温带内全部省份的并集强制执行，撤销审定与跨区
   禁推规则照常生效，从机制上杜绝跨区禁推品种被误放入寒区；存证显式
   标注借用事实、判别依据与人工复核提示。
"""

from __future__ import annotations

from typing import Any

from .contracts import ProvinceMatchMethod, ProvinceResolution, ThermalZoneSpec

_ZERO_WIDTH_CHARS = ("\u200b", "\u200c", "\u200d", "\ufeff")

# 行政区划后缀按长度降序剥离，保证 "内蒙古自治区" -> "内蒙古"。
_ADMIN_SUFFIXES: tuple[str, ...] = (
    "壮族自治区",
    "回族自治区",
    "维吾尔自治区",
    "特别行政区",
    "自治区",
    "省",
    "市",
)


def _levenshtein(a: str, b: str) -> int:
    """计算两个短字符串的编辑距离（确定性动态规划）。"""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            curr.append(
                min(
                    prev[j] + 1,
                    curr[j - 1] + 1,
                    prev[j - 1] + (0 if ca == cb else 1),
                )
            )
        prev = curr
    return prev[-1]


def normalize_province_text(raw: str) -> str:
    """剥离空白、零宽字符与行政区划后缀，得到可比较的省份核心名。"""
    text = str(raw or "").strip()
    for ch in _ZERO_WIDTH_CHARS:
        text = text.replace(ch, "")
    text = "".join(text.split())
    stripped = True
    while stripped and text:
        stripped = False
        for suffix in _ADMIN_SUFFIXES:
            if text.endswith(suffix) and len(text) > len(suffix):
                text = text[: -len(suffix)]
                stripped = True
                break
    return text


class ProvinceResolverEngine:
    """按策略配置对来单省份执行规范化裁定并输出未知产区处置口径。"""

    def __init__(self, policy: dict[str, Any], zones: dict[str, ThermalZoneSpec]) -> None:
        cfg = policy.get("province_resolution", {})
        self._zones = zones
        self._fallback_zone_id = str(cfg.get("fallback_zone_id", "")).strip()
        if self._fallback_zone_id not in self._zones:
            self._fallback_zone_id = next(iter(self._zones), "")
        self._max_fuzzy_distance = int(cfg.get("max_fuzzy_distance", 1))
        self._aliases = {
            normalize_province_text(k): str(v).strip()
            for k, v in cfg.get("province_aliases", {}).items()
        }
        self._remote_map = {
            normalize_province_text(k): str(v).strip()
            for k, v in cfg.get("remote_province_zone_map", {}).items()
        }
        # 配置省份 -> 所属积温带（按配置顺序首个命中，与 resolve_zone 语义一致）
        self._configured: dict[str, str] = {}
        for spec in self._zones.values():
            for prov in spec.provinces:
                self._configured.setdefault(prov, spec.zone_id)

    def _zone_label(self, zone_id: str) -> str:
        spec = self._zones.get(zone_id)
        return spec.label if spec else zone_id

    def _zone_provinces(self, zone_id: str) -> tuple[str, ...]:
        spec = self._zones.get(zone_id)
        return tuple(spec.provinces) if spec else ()

    def _fuzzy_match(self, clean: str) -> tuple[str, str, int] | None:
        """在配置省份、别名与偏远省份全空间内做唯一最小编辑距离匹配。"""
        candidates: dict[str, tuple[str, str]] = {}
        for prov in self._configured:
            candidates[prov] = ("configured", prov)
        for alias_key, target in self._aliases.items():
            candidates.setdefault(alias_key, ("alias", target))
        for remote_key in self._remote_map:
            candidates.setdefault(remote_key, ("remote", remote_key))

        best: list[tuple[int, str, str]] = []
        for cand, (kind, target) in candidates.items():
            dist = _levenshtein(clean, cand)
            if 0 < dist <= self._max_fuzzy_distance and abs(len(clean) - len(cand)) <= self._max_fuzzy_distance:
                best.append((dist, kind, target))
        if not best:
            return None
        best.sort(key=lambda item: (item[0], item[2]))
        if len(best) > 1 and best[0][0] == best[1][0]:
            return None  # 并列最小距离存在歧义，宁可落入未知兜底也不误判
        dist, kind, target = best[0]
        return kind, target, dist

    def resolve(self, province: str, requested_zone: str | None = None) -> ProvinceResolution:
        """裁定来单省份的规范化结果、积温带来源与保守拦截口径。"""
        raw = str(province or "").strip()
        clean = normalize_province_text(raw)
        explicit_zone = bool(requested_zone and requested_zone in self._zones)

        method = ProvinceMatchMethod.UNKNOWN_BORROWED
        matched_configured = False
        normalized = clean or raw
        mapped_zone = ""
        basis = ""

        # 1) 精确命中配置省份
        if clean in self._configured:
            method = ProvinceMatchMethod.EXACT
            matched_configured = True
            normalized = clean
            mapped_zone = self._configured[clean]
            basis = f"省份“{raw}”精确命中审定配置产区“{clean}”，按所属积温带正常路由。"
        # 2) 别名映射（如“内蒙”->“内蒙古”）
        elif clean in self._aliases and self._aliases[clean] in self._configured:
            target = self._aliases[clean]
            method = ProvinceMatchMethod.ALIAS
            matched_configured = True
            normalized = target
            mapped_zone = self._configured[target]
            basis = f"省份“{raw}”经别名表归一至配置产区“{target}”，按所属积温带正常路由。"
        # 3) 偏远省份映射邻近主产区
        elif clean in self._remote_map and self._remote_map[clean] in self._zones:
            mapped_zone = self._remote_map[clean]
            method = ProvinceMatchMethod.REMOTE_MAPPED
            normalized = clean
            basis = (
                f"省份“{raw}”属偏远未配置产区，按裁定口径借用邻近主产区"
                f"“{self._zone_label(mapped_zone)}”规则，并启用保守禁推并集拦截。"
            )
        else:
            # 4) 错别字/异体模糊归一（唯一最小编辑距离）
            fuzzy = self._fuzzy_match(clean) if clean else None
            if fuzzy is not None:
                kind, target, dist = fuzzy
                if kind == "configured":
                    method = ProvinceMatchMethod.FUZZY
                    matched_configured = True
                    normalized = target
                    mapped_zone = self._configured[target]
                    basis = (
                        f"省份“{raw}”未精确命中，按错别字模糊匹配归一至配置产区“{target}”"
                        f"（编辑距离 {dist}），按所属积温带正常路由。"
                    )
                elif kind == "alias" and target in self._configured:
                    method = ProvinceMatchMethod.FUZZY
                    matched_configured = True
                    normalized = target
                    mapped_zone = self._configured[target]
                    basis = (
                        f"省份“{raw}”未精确命中，模糊归一至别名对应产区“{target}”"
                        f"（编辑距离 {dist}），按所属积温带正常路由。"
                    )
                elif kind == "remote" and self._remote_map.get(target) in self._zones:
                    mapped_zone = self._remote_map[target]
                    method = ProvinceMatchMethod.REMOTE_MAPPED
                    normalized = target
                    basis = (
                        f"省份“{raw}”模糊归一至偏远产区“{target}”（编辑距离 {dist}），"
                        f"按裁定口径借用邻近主产区“{self._zone_label(mapped_zone)}”规则，"
                        f"并启用保守禁推并集拦截。"
                    )

        # 5) 完全未知：借用默认主产区，不一律拒答
        if not mapped_zone:
            mapped_zone = self._fallback_zone_id
            method = ProvinceMatchMethod.UNKNOWN_BORROWED
            basis = (
                f"省份“{raw}”无法识别为任何配置或偏远产区，按系统裁定口径借用默认主产区"
                f"“{self._zone_label(mapped_zone)}”规则继续服务（不一律拒答，以保春耕），"
                f"并启用保守禁推并集拦截，放行结果需人工复核。"
            )

        # 积温带来源：显式指定 > 省份映射/借用
        if explicit_zone:
            zone_id = str(requested_zone)
            zone_source = "requested"
            zone_borrowed = False
        elif matched_configured:
            zone_id = mapped_zone
            zone_source = "province_mapping"
            zone_borrowed = False
        elif method == ProvinceMatchMethod.REMOTE_MAPPED:
            zone_id = mapped_zone
            zone_source = "remote_mapping"
            zone_borrowed = True
        else:
            zone_id = mapped_zone
            zone_source = "fallback_default"
            zone_borrowed = True

        # 保守拦截口径：凡未精确命中配置省份（偏远借用/未知兜底），
        # 禁推规则按借用带内全部省份并集执行，杜绝跨区禁推种误放。
        conservative = not matched_configured
        shield_provinces = self._zone_provinces(zone_id) if conservative else ()

        if explicit_zone and conservative:
            basis += (
                f"用户显式指定积温带“{zone_id}”，但省份未精确命中配置产区，"
                f"仍按保守口径执行禁推并集。"
            )

        return ProvinceResolution(
            raw_province=raw,
            normalized_province=normalized,
            match_method=method,
            matched_configured=matched_configured,
            zone_id=zone_id,
            zone_source=zone_source,
            zone_borrowed=zone_borrowed,
            conservative_shield=conservative,
            shield_provinces=shield_provinces,
            basis=basis,
        )
