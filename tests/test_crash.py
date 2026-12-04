import pytest

from scripts.crash_test import run


@pytest.mark.parametrize("policy", ["always", "everysec"])
def test_kill_9_loses_no_acknowledged_writes(policy):
    result = run(cycles=5, seed=1, policy=policy)
    assert result["problems"] == []
    assert result["acked"] > 0  # the test actually did some writing