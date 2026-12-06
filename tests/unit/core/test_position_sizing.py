import pytest

from agentfx.core.position_sizing import configured_leverage


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({}, 30),
        ({"leverage": None}, 30),
        ({"leverage": "invalid"}, 30),
        ({"leverage": 2.5}, 30),
        ({"leverage": True}, 30),
        ({"leverage": 0}, 1),
        ({"leverage": -10}, 1),
        ({"leverage": 20}, 20),
        ({"leverage": "20"}, 20),
        ({"leverage": 50}, 30),
    ],
)
def test_configured_leverage(config, expected):
    assert configured_leverage(config) == expected
