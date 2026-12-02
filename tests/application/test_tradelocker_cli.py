from __future__ import annotations

from collections.abc import Iterator

import pytest

from fictional_engine.application import tradelocker_cli


@pytest.fixture(autouse=True)
def clear_tradelocker_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for key in (
        "TRADELOCKER_ENV",
        "TRADELOCKER_USERNAME",
        "TRADELOCKER_PASSWORD",
        "TRADELOCKER_SERVER",
        "TRADELOCKER_REFRESH_TOKEN",
        "TRADELOCKER_ACCOUNT_ID",
        "BROKER_SYMBOL",
    ):
        monkeypatch.delenv(key, raising=False)
    yield


def test_cli_rejects_live_environment_without_leaking_credentials(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TRADELOCKER_ENV", "live")
    monkeypatch.setenv("TRADELOCKER_PASSWORD", "distinctive-local-secret")

    assert tradelocker_cli.main(["diagnose"]) == 1
    captured = capsys.readouterr()
    assert "distinctive-local-secret" not in captured.out
    assert "distinctive-local-secret" not in captured.err
    assert "TradeLocker diagnostic failed" in captured.err
