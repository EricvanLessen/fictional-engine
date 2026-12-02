from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from fictional_engine.adapters.tradelocker.diagnostic import (
    DEMO_API_BASE_URL,
    TradeLockerDemoDiagnostic,
    TradeLockerDiagnosticError,
)


def _success(data: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"s": "ok", "d": data})


def _instrument(name: str = "US30") -> dict[str, object]:
    return {
        "id": 101,
        "name": name,
        "tradableInstrumentId": 901,
        "routes": [{"id": 10, "type": "INFO"}, {"id": 20, "type": "TRADE"}],
    }


def _account_rows() -> list[dict[str, str]]:
    return [{"id": "7001", "accNum": "2", "name": "Demo", "currency": "USD"}]


def _diagnostic(
    handler: Callable[[httpx.Request], httpx.Response],
) -> TradeLockerDemoDiagnostic:
    return TradeLockerDemoDiagnostic(httpx.Client(transport=httpx.MockTransport(handler)))


def test_login_selects_demo_account_and_reports_exact_instrument_metadata() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/auth/jwt/token"):
            assert json.loads(request.content) == {
                "email": "demo@example.invalid",
                "password": "local-secret",
                "server": "DemoServer",
            }
            return _success({"accessToken": "access-secret", "refreshToken": "refresh-secret"})
        if request.url.path.endswith("/auth/jwt/all-accounts"):
            assert request.headers["authorization"] == "Bearer access-secret"
            return _success({"accounts": _account_rows()})
        if request.url.path.endswith("/accounts/7001/instruments"):
            assert request.headers["accnum"] == "2"
            return _success({"instruments": [_instrument()]})
        if request.url.path.endswith("/instruments/901"):
            assert request.url.params["routeId"] == "20"
            assert request.headers["accnum"] == "2"
            return _success(
                {
                    "name": "US30",
                    "lotSize": 1.0,
                    "lotStep": 0.1,
                    "minLot": 0.1,
                    "maxLot": 100.0,
                }
            )
        raise AssertionError(f"Unexpected endpoint: {request.url.path}")

    with _diagnostic(handler) as diagnostic:
        result = diagnostic.run_diagnostic(
            account_id="7001",
            broker_symbol="US30",
            email="demo@example.invalid",
                password="local-secret",
            server="DemoServer",
        )

    assert result == {
        "environment": "demo",
        "account": {
            "account_id": "7001",
            "acc_num": "2",
            "name": "Demo",
            "currency": "USD",
            "status": None,
        },
        "instrument": {
            "name": "US30",
            "instrument_id": "101",
            "tradable_instrument_id": "901",
            "route_ids": {"INFO": 10, "TRADE": 20},
            "lot_metadata": {
                "lotSize": 1.0,
                "lotStep": 0.1,
                "minLot": 0.1,
                "maxLot": 100.0,
            },
        },
    }
    assert all(str(request.url).startswith(DEMO_API_BASE_URL) for request in requests)
    assert len(requests) == 4
    assert all("orders" not in request.url.path for request in requests)
    assert all("positions" not in request.url.path for request in requests)
    assert "access-secret" not in json.dumps(result)
    assert "refresh-secret" not in json.dumps(result)


def test_refresh_uses_refresh_endpoint_and_rotated_access_token() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/auth/jwt/refresh"):
            assert json.loads(request.content) == {"refreshToken": "refresh-input"}
            return _success({"accessToken": "new-access", "refreshToken": "new-refresh"})
        if request.url.path.endswith("/auth/jwt/all-accounts"):
            assert request.headers["authorization"] == "Bearer new-access"
            return _success({"accounts": _account_rows()})
        if request.url.path.endswith("/accounts/7001/instruments"):
            return _success({"instruments": [_instrument()]})
        if request.url.path.endswith("/instruments/901"):
            return _success({"name": "US30", "lotStep": 0.1})
        raise AssertionError(f"Unexpected endpoint: {request.url.path}")

    with _diagnostic(handler) as diagnostic:
        diagnostic.run_diagnostic(
            account_id="7001",
            broker_symbol="US30",
            refresh_token="refresh-input",
        )

    assert requests[0].url.path.endswith("/auth/jwt/refresh")
    assert len(requests) == 4


def test_rejects_redirect_without_following_it() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(302, headers={"location": "https://live.tradelocker.com/"})

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    with TradeLockerDemoDiagnostic(client) as diagnostic:
        with pytest.raises(TradeLockerDiagnosticError, match="rejected an HTTP redirect"):
            diagnostic.login(**{"email": "e", "password": "test-password", "server": "s"})

    assert len(requests) == 1
    assert str(requests[0].url).startswith(DEMO_API_BASE_URL)


@pytest.mark.parametrize(
    ("accounts", "message"),
    [
        ([], "was not found"),
        (_account_rows() * 2, "matched multiple"),
    ],
)
def test_account_selection_fails_closed(
    accounts: list[dict[str, str]],
    message: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/jwt/token"):
            return _success({"accessToken": "a", "refreshToken": "r"})
        return _success({"accounts": accounts})

    with _diagnostic(handler) as diagnostic:
        with pytest.raises(TradeLockerDiagnosticError, match=message):
            diagnostic.run_diagnostic(
                account_id="7001",
                broker_symbol="US30",
                email="e",
                password="test-password",
                server="s",
            )


def test_symbol_matching_is_exact_and_does_not_fall_back_to_near_match() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/jwt/token"):
            return _success({"accessToken": "a", "refreshToken": "r"})
        if request.url.path.endswith("/auth/jwt/all-accounts"):
            return _success({"accounts": _account_rows()})
        return _success({"instruments": [_instrument("us30")]})

    with _diagnostic(handler) as diagnostic:
        with pytest.raises(TradeLockerDiagnosticError, match="exact name"):
            diagnostic.run_diagnostic(
                account_id="7001",
                broker_symbol="US30",
                email="e",
                password="test-password",
                server="s",
            )


def test_duplicate_exact_symbols_are_ambiguous() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/auth/jwt/token"):
            return _success({"accessToken": "a", "refreshToken": "r"})
        if request.url.path.endswith("/auth/jwt/all-accounts"):
            return _success({"accounts": _account_rows()})
        return _success({"instruments": [_instrument(), _instrument()]})

    with _diagnostic(handler) as diagnostic:
        with pytest.raises(TradeLockerDiagnosticError, match="matched multiple instruments"):
            diagnostic.run_diagnostic(
                account_id="7001",
                broker_symbol="US30",
                email="e",
                password="test-password",
                server="s",
            )


@pytest.mark.parametrize(
    ("status_code", "body", "message"),
    [
        (401, {"s": "ok", "d": {}}, "HTTP 401"),
        (200, {"s": "error", "d": {"message": "local-secret"}}, "unsuccessful API envelope"),
    ],
)
def test_http_status_and_api_envelope_errors_are_redacted(
    status_code: int,
    body: dict[str, object],
    message: str,
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=body)

    with _diagnostic(handler) as diagnostic:
        with pytest.raises(TradeLockerDiagnosticError, match=message) as error:
            diagnostic.login(**{"email": "e", "password": "test-password", "server": "s"})

    assert "local-secret" not in str(error.value)
