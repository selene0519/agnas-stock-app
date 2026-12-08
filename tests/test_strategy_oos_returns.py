from dataclasses import replace

from scripts import audit_strategy_oos_returns as replay


def _signal(symbol="AAA", day="2026-09-14", score=75):
    return replay.Signal("us", symbol, "balanced", "short", day, 100, 95, 110, score)


def test_core_replay_windows_match_production_paper_rules():
    from app.services import virtual_trade_journal

    assert replay.CORE_WINDOWS == {horizon: (entry, virtual_trade_journal.EVALUATION_WINDOWS[horizon])
                                   for horizon, entry in virtual_trade_journal.ENTRY_WINDOWS.items()}


def test_intraday_fill_cannot_claim_earlier_target_and_gap_stop_fills_at_open():
    days = ["2026-09-15", "2026-09-16", "2026-09-17"]
    bars = {
        days[0]: replay.Bar(106, 115, 98, 103),
        days[1]: replay.Bar(90, 111, 88, 101),
        days[2]: replay.Bar(100, 101, 99, 100),
    }
    trade = replay._replay(_signal(), days, bars, 1)
    assert trade is not None
    assert trade.fill_day == days[0]
    assert trade.exit_day == days[1]
    assert trade.net_return < -.10


def test_cash_is_not_reused_on_same_day_exit(tmp_path):
    day = "2026-09-15"
    trades = [
        replay.Trade(_signal("AAA", score=90), day, day, 100, .10, .05),
        replay.Trade(_signal("BBB", score=80), day, day, 100, .10, .05),
    ]
    metrics = replay._simulate(tmp_path, [day], trades, replay.Policy("one_slot", .10))
    assert metrics["trades"] == 1
    assert metrics["capacitySkips"] == 1
    assert metrics["netReturnPct"] == 1.0


def test_training_excludes_signals_needing_bars_after_split(tmp_path):
    days = ["2026-09-14", "2026-09-15", "2026-09-16",
            "2026-09-17", "2026-09-18", "2026-09-21"]
    row = _signal()
    result = replay._evaluate(tmp_path, [row], days, {}, days[0], days[3], replay.POLICIES[0])
    assert result["trades"] == 0
    assert result["excluded"] == {"outside_mature_window": 1}


def test_smaller_loss_does_not_qualify_as_positive_edge():
    baseline = {"netReturnPct": -5, "maxDrawdownPct": 6}
    trial = {"trades": 30, "signalDates": 12, "netReturnPct": -1,
             "meanNetTradePct": -.5, "maxDrawdownPct": 2}
    assert not replay._qualifies(trial, baseline)


def test_confirmation_cannot_fill_until_after_reclaim_close():
    days = ["2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21"]
    bars = {
        days[0]: replay.Bar(104, 106, 98, 99),   # touch with no reclaim
        days[1]: replay.Bar(99, 104, 98, 101),   # confirmation at the close
        days[2]: replay.Bar(101, 105, 100, 104),
        days[3]: replay.Bar(104, 112, 103, 110),
        days[4]: replay.Bar(110, 112, 109, 111),
    }
    trade = replay._replay(_signal(), days, bars, 1, entry_confirmation=True)
    assert trade is not None
    assert trade.fill_day == days[2]
    assert trade.exit_day == days[3]
    bars[days[2]] = replay.Bar(103, 105, 100, 104)
    assert replay._replay(_signal(), days, bars, 1, entry_confirmation=True) is None


def test_break_even_protection_waits_for_next_session():
    days = ["2026-09-15", "2026-09-16", "2026-09-17"]
    bars = {
        days[0]: replay.Bar(100, 107, 99, 106),  # closes above +1R, traded below breakeven earlier
        days[1]: replay.Bar(104, 106, 99, 101),
        days[2]: replay.Bar(101, 111, 100, 109),
    }
    protected = replay._replay(_signal(), days, bars, 1, protect_after_r=1)
    original = replay._replay(_signal(), days, bars, 1)
    assert protected is not None and protected.exit_day == days[1]
    assert abs(protected.net_return) < 1e-9
    assert original is not None and original.exit_day == days[2]
    assert original.net_return > 0


def test_close_fill_ignores_the_entry_days_earlier_high_and_low():
    days = ["2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"]
    bars = {
        days[0]: replay.Bar(101, 115, 92, 100),
        days[1]: replay.Bar(102, 112, 98, 109),
        days[2]: replay.Bar(109, 111, 97, 104),
        days[3]: replay.Bar(104, 105, 97, 102),
    }
    trade = replay._replay(replace(_signal(), entry_method="NEXT_CLOSE"), days, bars, 1)
    assert trade is not None
    assert trade.fill_day == days[0] and trade.fill_timing == "CLOSE"
    assert trade.exit_day == days[1] and trade.net_return > 0
    open_trade = replay._replay(replace(_signal(), entry_method="NEXT_OPEN"), days, bars, 1)
    assert open_trade is not None and open_trade.exit_day == days[0] and open_trade.net_return < 0


def test_breakout_wick_is_not_a_confirmation_and_next_open_has_a_chase_limit():
    days = ["2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18", "2026-09-21"]
    bars = {
        days[0]: replay.Bar(101, 105, 99, 102),   # crosses 104 intraday only
        days[1]: replay.Bar(103, 106, 102, 105),  # first confirmed close
        days[2]: replay.Bar(105, 111, 104, 110),
        days[3]: replay.Bar(108, 110, 103, 108),
        days[4]: replay.Bar(108, 109, 105, 107),
    }
    signal = replace(_signal(), entry_method="BREAKOUT_CONFIRM_CLOSE", breakout_trigger=104)
    trade = replay._replay(signal, days, bars, 1)
    assert trade is not None and trade.fill_day == days[2]
    bars[days[2]] = replay.Bar(107, 111, 104, 110)
    assert replay._replay(signal, days, bars, 1) is None
