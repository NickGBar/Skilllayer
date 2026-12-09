from rules import clamp


def test_clamps_above_ceiling():
    assert clamp(101) == 100
