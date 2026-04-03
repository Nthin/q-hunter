"""Avoid 策略子包（风险规避策略）。

当前包含 5 个已实现 Avoid 策略，其中 3 个 enabled、2 个 experimental。
"""
from app.domain.strategies.avoid.crowded_momentum import CrowdedMomentumTerminalStrategy
from app.domain.strategies.avoid.false_breakout import FalseBreakoutTrapStrategy
from app.domain.strategies.avoid.high_distribution import HighDistributionDivergenceStrategy
from app.domain.strategies.avoid.machine_oscillation import MachineOscillationHarvestStrategy
from app.domain.strategies.avoid.regulatory_risk import RegulatoryRiskSuppressionStrategy

__all__ = [
    "FalseBreakoutTrapStrategy",
    "HighDistributionDivergenceStrategy",
    "CrowdedMomentumTerminalStrategy",
    "MachineOscillationHarvestStrategy",
    "RegulatoryRiskSuppressionStrategy",
]
