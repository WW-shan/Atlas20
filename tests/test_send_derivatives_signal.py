from __future__ import annotations

import json

import pandas as pd
import pytest


def _book() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "signal_date": "2026-10-08 00:00:00+00:00",
                "execution_hint": "2026-10-09 01:05:00+00:00",
                "asset": "near",
                "target_weight": 0.7768,
                "target_notional_per_1k": 776.78,
                "change_weight": 0.1447,
                "change_notional_per_1k": 144.67,
                "action": "BUY",
            },
            {
                "signal_date": "2026-10-08 00:00:00+00:00",
                "execution_hint": "2026-10-09 01:05:00+00:00",
                "asset": "zcash",
                "target_weight": 0.2138,
                "target_notional_per_1k": 213.77,
                "change_weight": 0.0,
                "change_notional_per_1k": 0.0,
                "action": "HOLD",
            },
        ]
    )


def test_format_derivatives_message_labels_utc_close_and_execution() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    message = format_derivatives_message(
        _book(),
        signal_date=pd.Timestamp("2026-10-08", tz="UTC"),
        execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
    )

    assert "Atlas20 合约信号 · PR2026-11-LS45-H5-LS23-PROFITLOCK-STRONGER21" in message
    assert "信号日线（UTC）: 2026-10-08" in message
    assert "数据收盘: 2026-10-09 00:00 UTC / 北京时间 2026-10-09 08:00" in message
    assert "建议执行: 北京时间 2026-10-09 09:05（UTC 2026-10-09 01:05，T+1 +1h5m）" in message
    assert "名义上限 1.25x" in message
    assert "每腿隔离保证金 = 名义 × 51.5%" in message


def test_format_derivatives_message_show_trades_notional_and_margin() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    message = format_derivatives_message(
        _book(),
        signal_date=pd.Timestamp("2026-10-08", tz="UTC"),
        execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
    )

    assert "今日调仓（按权益 1000.00 USDT）:" in message
    assert "  BUY NEAR 名义 +144.70 USDT（+14.47pp 权重）" in message
    assert "SELL" not in message
    assert "  NEAR 名义 776.80 USDT（77.68%）· 参考隔离保证金 400.05 USDT" in message
    assert "  ZCASH 名义 213.80 USDT（21.38%）· 参考隔离保证金 110.11 USDT" in message
    assert "合计名义 990.60 USDT（99.06% 权益，上限 125%）" in message
    assert "占用隔离保证金 510.16 USDT（51.02%） · 剩余可用 489.84 USDT" in message


def test_format_derivatives_message_flags_stale_execution() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    message = format_derivatives_message(
        _book(),
        signal_date=pd.Timestamp("2026-10-08", tz="UTC"),
        execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
        now=pd.Timestamp("2026-10-09 15:38", tz="UTC"),
    )

    assert "该执行时点已过去" in message
    assert "请勿追单" in message


def test_format_derivatives_message_shows_the_early_execution_lag() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    message = format_derivatives_message(
        _book(),
        signal_date=pd.Timestamp("2026-10-08", tz="UTC"),
        execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
    )

    assert "UTC 2026-10-09 01:05，T+1 +1h5m" in message


def test_format_derivatives_message_does_not_show_a_second_research_clock() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    message = format_derivatives_message(
        _book(),
        signal_date=pd.Timestamp("2026-10-08", tz="UTC"),
        execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
        research_execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
    )

    assert "建议执行: 北京时间 2026-10-09 09:05（UTC 2026-10-09 01:05，T+1 +1h5m）" in message
    assert "研究回测成交口径" not in message
    assert message.count("建议执行:") == 1


def test_format_derivatives_message_reports_no_trade_when_book_is_unchanged() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    book = _book()
    book["change_weight"] = 0.0
    book["change_notional_per_1k"] = 0.0

    message = format_derivatives_message(
        book,
        signal_date=pd.Timestamp("2026-10-08", tz="UTC"),
        execution_hint=pd.Timestamp("2026-10-09 01:05", tz="UTC"),
    )

    assert "  今日无需调仓" in message


@pytest.mark.parametrize('issue', ['duplicate', 'weight', 'time', 'change', 'missing asset'])
def test_load_latest_targets_validates_the_history_that_precedes_cash(tmp_path, issue):
    from atlas20.derivatives.live_targets import load_latest_targets

    frame = _book()
    if issue == 'duplicate':
        frame.loc[0, 'asset'] = 'ZCASH'
    elif issue == 'weight':
        frame.loc[0, 'target_weight'] = float('inf')
    elif issue == 'change':
        frame.loc[0, 'change_weight'] = float('nan')
    elif issue == 'time':
        frame['execution_hint'] = '2026-10-09 00:00:00+00:00'
    else:
        frame.loc[0, 'asset'] = '  '
    last = _book().assign(signal_date='2026-10-09', execution_hint='2026-10-10T01:05:00Z',
                          target_weight=0, action='CLOSE')
    path = tmp_path / 'frozen.csv'
    pd.concat([frame, last]).to_csv(path, index=False)
    with pytest.raises(SystemExit, match='targets file'):
        load_latest_targets(path)


def test_load_latest_targets_picks_last_signal_date(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    second = _book().assign(
        signal_date="2026-10-09 00:00:00+00:00",
        execution_hint="2026-10-10 01:05:00+00:00",
    )
    frame = pd.concat([_book(), second])
    frame.to_csv(path, index=False)

    signal_date, execution_hint, book = load_latest_targets(path)

    assert signal_date == pd.Timestamp("2026-10-09", tz="UTC")
    assert execution_hint == pd.Timestamp("2026-10-10 01:05", tz="UTC")
    assert len(book) == 2


def test_load_latest_targets_can_parse_the_same_snapshot_that_was_hashed(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    snapshot = _book().to_csv(index=False).encode("utf-8")
    path.write_text(
        pd.DataFrame(
            {
                "signal_date": ["2026-10-10 00:00:00+00:00"],
                "execution_hint": ["2026-10-11 01:05:00+00:00"],
                "asset": ["zcash"],
                "target_weight": [-0.25],
                "change_weight": [-1.0],
                "action": ["SELL"],
            }
        ).to_csv(index=False),
        encoding="utf-8",
    )

    signal_date, _, book = load_latest_targets(path, content=snapshot)

    assert signal_date == pd.Timestamp("2026-10-08", tz="UTC")
    assert set(book["asset"]) == {"near", "zcash"}


def test_load_latest_targets_rejects_missing_columns(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    pd.DataFrame({"signal_date": ["2026-10-08"]}).to_csv(path, index=False)

    with pytest.raises(SystemExit):
        load_latest_targets(path)


def test_main_uses_the_single_0105_execution_clock(tmp_path, monkeypatch) -> None:
    from atlas20.derivatives.live_chain import LS45_G125_SPEC
    from scripts import send_derivatives_signal

    path = tmp_path / "oos_targets.csv"
    frame = _book().copy()
    frame["signal_date"] = "2026-09-01 00:00:00+00:00"
    frame["execution_hint"] = "2026-09-02 01:05:00+00:00"
    frame.to_csv(path, index=False)
    seen: list[tuple[pd.Timestamp, pd.Timestamp | None]] = []

    def capture(book, *, signal_date, execution_hint, research_execution_hint, **kwargs):
        seen.append((execution_hint, research_execution_hint))
        return "signal"

    monkeypatch.setattr(send_derivatives_signal, "format_derivatives_message", capture)
    send_derivatives_signal.main(
        [
            "--targets-file",
            str(path),
            "--spec",
            LS45_G125_SPEC,
            "--state-file",
            str(tmp_path / "state.json"),
            "--dry-run",
            "--allow-stale-signal",
        ]
    )

    assert seen == [
        (
            pd.Timestamp("2026-09-02 01:05", tz="UTC"),
            None,
        )
    ]


def test_main_uses_the_selected_ls104_profile_for_message_caps(
    tmp_path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC
    from scripts import send_derivatives_signal

    path = tmp_path / "oos_targets.csv"
    frame = _book().copy()
    frame["signal_date"] = "2026-09-01 00:00:00+00:00"
    frame["execution_hint"] = "2026-09-02 01:05:00+00:00"
    frame.to_csv(path, index=False)
    seen: dict[str, object] = {}

    def capture(_book, **kwargs):
        seen.update(kwargs)
        return "signal"

    monkeypatch.setattr(send_derivatives_signal, "format_derivatives_message", capture)
    send_derivatives_signal.main(
        [
            "--targets-file",
            str(path),
            "--spec",
            LS104_G175_M090_SPEC,
            "--state-file",
            str(tmp_path / "state.json"),
            "--dry-run",
            "--allow-stale-signal",
        ]
    )

    assert seen["spec"] == LS104_G175_M090_SPEC
    assert seen["leverage"] == 1.75
    assert seen["long_buffer"] == 0.50
    assert seen["short_buffer"] == 0.50
    assert seen["short_stop_loss_pct"] == 0.20


def test_main_uses_the_active_event_equity_for_the_ls104_fallback_message(
    tmp_path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC
    from scripts import send_derivatives_signal

    path = tmp_path / "oos_targets.csv"
    frame = _book().copy()
    frame["signal_date"] = "2026-09-01 00:00:00+00:00"
    frame["execution_hint"] = "2026-09-02 01:05:00+00:00"
    frame.to_csv(path, index=False)
    key = f"{LS104_G175_M090_SPEC}|2026-09-01|target-hash|2026-09-02"
    execution_state = tmp_path / "execution_state.json"
    execution_state.write_text(
        json.dumps(
            {
                "last_key": key,
                "last_status": "ok",
                "runs": [{"key": key}],
                "active_event": {
                        "track_spec": LS104_G175_M090_SPEC,
                    "signal_date": "2026-09-01",
                    "targets_sha256": "target-hash",
                    "target_weights": {"near": 0.7768, "zcash": 0.2138},
                    "equity_at_execution": 507.94333735,
                },
            }
        ),
        encoding="utf-8",
    )
    seen: dict[str, object] = {}

    def capture(_book, **kwargs):
        seen.update(kwargs)
        return "signal"

    monkeypatch.setattr(send_derivatives_signal, "format_derivatives_message", capture)
    send_derivatives_signal.main(
        [
            "--targets-file",
            str(path),
            "--spec",
            LS104_G175_M090_SPEC,
            "--state-file",
            str(tmp_path / "telegram_state.json"),
            "--execution-state-file",
            str(execution_state),
            "--dry-run",
            "--allow-stale-signal",
        ]
    )

    assert seen["capital"] == pytest.approx(507.94333735)


def test_main_skips_the_fallback_when_the_executor_already_notified(
    tmp_path, monkeypatch
) -> None:
    from atlas20.derivatives.live_chain import LS104_G175_M090_SPEC
    from scripts import send_derivatives_signal

    path = tmp_path / "oos_targets.csv"
    frame = _book().copy()
    frame["signal_date"] = "2026-09-01 00:00:00+00:00"
    frame["execution_hint"] = "2026-09-02 01:05:00+00:00"
    frame.to_csv(path, index=False)
    key = f"{LS104_G175_M090_SPEC}|2026-09-01|target-hash|2026-09-02"
    execution_state = tmp_path / "execution_state.json"
    execution_state.write_text(
        json.dumps(
            {
                "last_key": key,
                "last_status": "ok",
                "telegram_sent_key": key,
                "runs": [{"key": key}],
                "active_event": {
                        "track_spec": LS104_G175_M090_SPEC,
                    "signal_date": "2026-09-01",
                    "targets_sha256": "target-hash",
                    "target_weights": {"near": 0.7768, "zcash": 0.2138},
                    "equity_at_execution": 507.94333735,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "123")
    monkeypatch.setenv("ATLAS20_TELEGRAM_BOT_TOKEN", "token")
    monkeypatch.setattr(
        send_derivatives_signal,
        "send_telegram_message",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("fallback must not resend after executor notification")
        ),
    )

    send_derivatives_signal.main(
        [
            "--targets-file",
            str(path),
            "--spec",
            LS104_G175_M090_SPEC,
            "--state-file",
            str(tmp_path / "telegram_state.json"),
            "--execution-state-file",
            str(execution_state),
            "--allow-stale-signal",
        ]
    )


def test_main_refuses_to_send_a_long_stale_signal(tmp_path, monkeypatch) -> None:
    from scripts import send_derivatives_signal

    path = tmp_path / "oos_targets.csv"
    frame = _book().copy()
    frame["signal_date"] = "2026-09-01 00:00:00+00:00"
    frame["execution_hint"] = "2026-09-02 01:05:00+00:00"
    frame.to_csv(path, index=False)
    monkeypatch.setenv("ATLAS20_TELEGRAM_CHAT_ID", "123")

    with pytest.raises(SystemExit, match="refusing to send"):
        send_derivatives_signal.main(
            ["--targets-file", str(path), "--state-file", str(tmp_path / "state.json")]
        )


def test_format_derivatives_message_preserves_short_side_and_uses_gross_notional() -> None:
    from scripts.send_derivatives_signal import format_derivatives_message

    book = pd.DataFrame(
        [
            {
                "signal_date": "2026-11-06 00:00:00+00:00",
                "execution_hint": "2026-11-07 01:05:00+00:00",
                "asset": "bitcoin",
                "target_weight": 0.50,
                "change_weight": 0.50,
                "action": "OPEN",
            },
            {
                "signal_date": "2026-11-06 00:00:00+00:00",
                "execution_hint": "2026-11-07 01:05:00+00:00",
                "asset": "ethereum",
                "target_weight": -0.25,
                "change_weight": -0.25,
                "action": "OPEN",
            },
        ]
    )

    message = format_derivatives_message(
        book,
        signal_date=pd.Timestamp("2026-11-06", tz="UTC"),
        execution_hint=pd.Timestamp("2026-11-07 01:05", tz="UTC"),
    )

    assert "SELL ETHEREUM 名义 -250.00 USDT" in message
    assert "ETHEREUM 名义 -250.00 USDT（-25.00%）· SHORT" in message
    assert "BITCOIN 名义 500.00 USDT（50.00%）· LONG" in message
    assert "合计名义 750.00 USDT（75.00% 权益 gross，上限 125%）" in message
    assert "占用隔离保证金 386.25 USDT" in message
    assert "空头止损 20% · mark-price" in message


def test_load_latest_targets_rejects_duplicate_assets(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    pd.concat([_book(), _book().iloc[[0]]]).to_csv(path, index=False)

    with pytest.raises(SystemExit, match="duplicate asset"):
        load_latest_targets(path)

    frame = _book()
    frame.loc[1, "asset"] = "NEAR"
    frame.to_csv(path, index=False)
    with pytest.raises(SystemExit, match="duplicate asset"):
        load_latest_targets(path)


def test_load_latest_targets_rejects_inconsistent_execution_hints(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    frame = _book()
    frame.loc[1, "execution_hint"] = "2026-10-09 04:00:00+00:00"
    frame.to_csv(path, index=False)

    with pytest.raises(SystemExit, match="execution_hint"):
        load_latest_targets(path)


def test_load_latest_targets_rejects_a_non_finite_weight(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    frame = _book()
    frame.loc[0, "target_weight"] = float("nan")
    frame.to_csv(path, index=False)

    with pytest.raises(SystemExit, match="target_weight"):
        load_latest_targets(path)


def test_load_latest_targets_requires_the_single_0105_execution_hint(tmp_path) -> None:
    from scripts.send_derivatives_signal import load_latest_targets

    path = tmp_path / "oos_targets.csv"
    frame = _book()
    frame["execution_hint"] = "2026-10-09 01:05:00+00:00"
    frame.to_csv(path, index=False)

    _, execution_hint, _ = load_latest_targets(path)
    assert execution_hint == pd.Timestamp("2026-10-09 01:05", tz="UTC")

    frame["execution_hint"] = "2026-10-09 03:00:00+00:00"
    frame.to_csv(path, index=False)
    with pytest.raises(SystemExit, match="01:05"):
        load_latest_targets(path)


def test_main_refuses_to_default_to_the_legacy_ls45_book() -> None:
    """Require an explicit profile and give operators the current live example."""
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC
    from scripts import send_derivatives_signal

    with pytest.raises(SystemExit) as excinfo:
        send_derivatives_signal.main([])

    message = str(excinfo.value)
    # Must be rejected by the track gate itself, not incidentally by the
    # stale-signal or file guards, otherwise this test proves nothing.
    assert f"--spec {L106_PURELONG_G125_M090_SPEC}" in message
    assert "stale" not in message.lower()


def test_main_still_accepts_an_explicit_ls45_rollback_track(tmp_path) -> None:
    """The rollback profile must remain usable when named explicitly."""
    from atlas20.derivatives.live_chain import LS45_G125_SPEC
    from scripts import send_derivatives_signal

    path = tmp_path / "oos_targets.csv"
    frame = _book().copy()
    frame["signal_date"] = "2026-09-01 00:00:00+00:00"
    frame["execution_hint"] = "2026-09-02 01:05:00+00:00"
    frame.to_csv(path, index=False)

    # Must pass the track gate and reach the normal message path.
    send_derivatives_signal.main(
        [
            "--targets-file",
            str(path),
            "--spec",
            LS45_G125_SPEC,
            "--state-file",
            str(tmp_path / "state.json"),
            "--dry-run",
            "--allow-stale-signal",
        ]
    )


@pytest.mark.parametrize(
    ("column", "value"),
    [("asset", ""), ("signal_date", "2026-10-08T03:00:00Z"), ("side", "short"),
     ("target_weight", True), ("change_weight", False)],
)
def test_invalid_ledger_rows_cannot_silently_change_the_book(tmp_path, column, value):
    from scripts.send_derivatives_signal import load_latest_targets

    frame = _book()
    frame[column] = value
    if column == "asset":
        frame.loc[1, column] = "zcash"
    if column == "signal_date":
        frame.loc[1, column] = "2026-10-08T00:00:00Z"
    path = tmp_path / "targets.csv"
    frame.to_csv(path, index=False)
    with pytest.raises(SystemExit, match=column):
        load_latest_targets(path)


def _alias_notification_args(tmp_path, *, weights=None):
    from atlas20.derivatives.live_chain import L106_PURELONG_G125_M090_SPEC as spec

    book = _book()
    book["asset"] = ["matic-network", "polygon-ecosystem-token"]
    book["target_weight"] = [0.20, 0.30]
    book["change_weight"] = [0.10, 0.15]
    targets = tmp_path / "targets.csv"
    book.to_csv(targets, index=False)
    symbol_map = tmp_path / "symbol_map.csv"
    symbol_map.write_text(
        "coin_id,bitget_symbol,reason\n"
        "matic-network,POLUSDT,alias\n"
        "polygon-ecosystem-token,POLUSDT,direct\n"
        "near,NEARUSDT,direct\n"
    )
    state_file = tmp_path / "execution.json"
    key = f"{spec}|2026-10-08|digest|2026-10-09"
    state = {
        "last_key": key, "last_status": "ok", "runs": [{"key": key}],
        "active_event": {
            "track_spec": spec, "signal_date": "2026-10-08", "targets_sha256": "digest",
            "target_quantities": {"POLUSDT": 100}, "equity_at_execution": 500,
            "target_weights": weights if weights is not None else {"polygon-ecosystem-token": 0.5},
        },
    }
    state_file.write_text(json.dumps(state))
    return ["--spec", spec, "--targets-file", str(targets), "--execution-state-file", str(state_file),
            "--symbol-map", str(symbol_map)]


def test_fallback_uses_executor_contract_aliases_and_frozen_equity(tmp_path, capsys):
    from scripts import send_derivatives_signal as sender

    args = _alias_notification_args(tmp_path)
    sender.main([*args, "--dry-run"])
    message = capsys.readouterr().out
    assert "按权益 500.00 USDT" in message and "合计名义 250.00 USDT" in message
    assert "MATIC-NETWORK" not in message
    assert "BUY POLYGON-ECOSYSTEM-TOKEN 名义 +125.00 USDT" in message
    assert "空头止损" not in message
    state_file = tmp_path / "execution.json"
    state = json.loads(state_file.read_text())
    state_file.write_text(json.dumps({**state, "telegram_sent_key": state["last_key"]}))
    sender.main(args)
    assert "skipping fallback send" in capsys.readouterr().out


@pytest.mark.parametrize("weights", [
    {"near": 0.5}, {"polygon-ecosystem-token": 0.51}, {"polygon-ecosystem-token": float("nan")},
    {"polygon-ecosystem-token": True}, {},
])
def test_fallback_rejects_mismatched_frozen_weights_after_alias_resolution(tmp_path, weights):
    from scripts import send_derivatives_signal as sender

    with pytest.raises(SystemExit, match="target_weights"):
        sender.main([*_alias_notification_args(tmp_path, weights=weights), "--dry-run"])


def test_fallback_rejects_negative_weight_before_aliases_can_offset_it(tmp_path):
    from scripts import send_derivatives_signal as sender

    args = _alias_notification_args(tmp_path)
    targets = tmp_path / "targets.csv"
    book = pd.read_csv(targets)
    book["target_weight"] = [-0.10, 0.60]
    book.to_csv(targets, index=False)
    with pytest.raises(SystemExit, match="negative target weight"):
        sender.main([*args, "--dry-run"])
