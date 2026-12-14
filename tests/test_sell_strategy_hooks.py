"""Tests for optional hooks on shared sell strategies."""

import inspect

from custom_components.energy_optimizer.decision_engine.evening_sell import (
    EveningSellStrategy,
)
from custom_components.energy_optimizer.decision_engine.sell_base import (
    BaseSellStrategy,
)


def test_base_declined_sell_hook_is_synchronous_noop() -> None:
    """The default path is sync while Evening Sell keeps an async override."""
    base_hook = BaseSellStrategy._on_sell_decision_declined
    evening_hook = EveningSellStrategy._on_sell_decision_declined

    assert not inspect.iscoroutinefunction(base_hook)
    assert base_hook(None) is None
    assert inspect.iscoroutinefunction(evening_hook)
