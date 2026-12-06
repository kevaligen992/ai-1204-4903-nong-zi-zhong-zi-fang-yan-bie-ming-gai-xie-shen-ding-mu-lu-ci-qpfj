"""M4 积温带路由与温度校准 OOD 拒识公开门面。"""

from __future__ import annotations

from .contracts import (
    CalibratedCandidateScore,
    ClimateRoutingDecision,
    ProvinceMatchMethod,
    ProvinceResolution,
    RoutingStatus,
    ThermalZoneSpec,
)
from .service import ClimateZoneRouterService

__all__ = [
    "CalibratedCandidateScore",
    "ClimateRoutingDecision",
    "ClimateZoneRouterService",
    "ProvinceMatchMethod",
    "ProvinceResolution",
    "RoutingStatus",
    "ThermalZoneSpec",
]
