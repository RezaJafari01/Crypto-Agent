"""The poll log goes into a public Actions run, so it never shows a full id."""

from monitor import cli


def test_position_line_hides_the_full_token_id(position):
    pos = position(
        token_id=4391533,
        pair="CAKE/USDT",
        tick_lower=6900,
        tick_upper=10950,
        tick=4391,
        value_usd=83.63,
        fees_usd=1.47,
        held_by="0x556bc1e8d4f0a2ae2f5f6f4c4b2f3f7f5e86d59e",
    )
    line = cli._position_line(pos)

    assert "4391533" not in line
    assert line.startswith("#…1533")
    assert "CAKE/USDT" in line
    assert "out of range" in line
    assert "$83.63" in line
    assert "fees $1.47" in line
    assert "tick 4391 · band 6900…10950" in line
    assert "held by 0x556b…d59e" in line


def test_short_id_keeps_four_digits_for_short_ids():
    assert cli._short_id(42) == "…0042"
    assert cli._short_id(4392016) == "…2016"
