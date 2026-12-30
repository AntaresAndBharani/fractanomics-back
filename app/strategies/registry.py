from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StrategyDescriptor:
    """Public descriptor of an implemented strategy."""

    strategy_id: str
    name: str
    short_name: str


@dataclass(frozen=True, slots=True)
class ImplementedStrategy:
    """Registry entry for a strategy that can produce recent entries."""

    descriptor: StrategyDescriptor


STRATEGIES: tuple[ImplementedStrategy, ...] = (
    ImplementedStrategy(
        descriptor=StrategyDescriptor(
            strategy_id="norm200_1s",
            name="Norm200 ±1σ Mean Reversion",
            short_name="Norm200 1σ",
        )
    ),
    ImplementedStrategy(
        descriptor=StrategyDescriptor(
            strategy_id="ha_ma_1m",
            name="Monthly HA + MA Stack",
            short_name="HA MA 1M",
        )
    ),
)
STRATEGY_IDS: tuple[str, ...] = tuple(s.descriptor.strategy_id for s in STRATEGIES)


def get_all_strategies() -> tuple[StrategyDescriptor, ...]:
    return tuple(s.descriptor for s in STRATEGIES)


def get_strategy(strategy_id: str) -> StrategyDescriptor | None:
    for s in STRATEGIES:
        if s.descriptor.strategy_id == strategy_id:
            return s.descriptor
    return None
