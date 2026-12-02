from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

DEMO_API_BASE_URL = "https://demo.tradelocker.com/backend-api/"


class TradeLockerDiagnosticError(RuntimeError):
    pass


@dataclass(frozen=True)
class _Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)


class TradeLockerDemoDiagnostic:
    """Read-only TradeLocker demo account and instrument discovery."""

    def __init__(self, http_client: httpx.Client | None = None) -> None:
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(
            timeout=20.0,
            follow_redirects=False,
        )
        self._http.follow_redirects = False

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> TradeLockerDemoDiagnostic:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def login(self, *, email: str, password: str, server: str) -> _Tokens:
        return self._authenticate(
            "auth/jwt/token",
            {"email": email, "password": password, "server": server},
            "login",
        )

    def refresh(self, refresh_token: str) -> _Tokens:
        return self._authenticate(
            "auth/jwt/refresh",
            {"refreshToken": refresh_token},
            "refresh",
        )

    def run_diagnostic(
        self,
        *,
        account_id: str,
        broker_symbol: str,
        email: str | None = None,
        password: str | None = None,
        server: str | None = None,
        refresh_token: str | None = None,
    ) -> dict[str, object]:
        if refresh_token:
            tokens = self.refresh(refresh_token)
        elif email and password and server:
            tokens = self.login(**{"email": email, "password": password, "server": server})
        else:
            raise TradeLockerDiagnosticError("Demo authentication settings are incomplete.")

        headers = {"Authorization": "Bearer " + tokens.access_token}
        accounts = self._get_data(
            "auth/jwt/all-accounts",
            headers=headers,
            operation="account list",
        )
        account_rows = accounts.get("accounts")
        if not isinstance(account_rows, list):
            raise TradeLockerDiagnosticError("Demo account list has an unexpected response shape.")

        selected = [
            row
            for row in account_rows
            if isinstance(row, dict) and _as_identifier(row.get("id")) == account_id
        ]
        if not selected:
            raise TradeLockerDiagnosticError(
                "Configured TRADELOCKER_ACCOUNT_ID was not found on the demo environment."
            )
        if len(selected) != 1:
            raise TradeLockerDiagnosticError(
                "Configured TRADELOCKER_ACCOUNT_ID matched multiple demo accounts."
            )
        account = selected[0]
        acc_num = _as_identifier(account.get("accNum"))
        if acc_num is None:
            raise TradeLockerDiagnosticError("Selected demo account has no accNum.")

        trade_headers = {**headers, "accNum": acc_num}
        encoded_account_id = quote(account_id, safe="")
        instruments_data = self._get_data(
            f"trade/accounts/{encoded_account_id}/instruments",
            headers=trade_headers,
            operation="instrument discovery",
        )
        instruments = instruments_data.get("instruments")
        if not isinstance(instruments, list):
            raise TradeLockerDiagnosticError("Instrument list has an unexpected response shape.")

        matches = [
            instrument
            for instrument in instruments
            if isinstance(instrument, dict) and instrument.get("name") == broker_symbol
        ]
        if not matches:
            raise TradeLockerDiagnosticError(
                "Configured BROKER_SYMBOL was not found by exact name on the selected account."
            )
        if len(matches) != 1:
            raise TradeLockerDiagnosticError(
                "Configured BROKER_SYMBOL matched multiple instruments on the selected account."
            )
        instrument = matches[0]
        tradable_id = _as_identifier(instrument.get("tradableInstrumentId"))
        instrument_id = _as_identifier(instrument.get("id"))
        if tradable_id is None or instrument_id is None:
            raise TradeLockerDiagnosticError(
                "Selected instrument is missing its broker instrument identifiers."
            )

        routes = _route_ids(instrument.get("routes"))
        detail_route_id = routes.get("TRADE") or routes.get("INFO")
        lot_metadata: dict[str, object] = {}
        if detail_route_id is not None:
            detail_data = self._get_data(
                f"trade/instruments/{quote(tradable_id, safe='')}",
                headers=trade_headers,
                params={"routeId": detail_route_id},
                operation="instrument metadata",
            )
            if detail_data.get("name") != broker_symbol:
                raise TradeLockerDiagnosticError(
                    "Instrument metadata did not match the configured BROKER_SYMBOL."
                )
            lot_metadata = {
                key: detail_data[key]
                for key in ("lotSize", "lotStep", "minLot", "maxLot")
                if key in detail_data
            }

        return {
            "environment": "demo",
            "account": {
                "account_id": account_id,
                "acc_num": acc_num,
                "name": account.get("name"),
                "currency": account.get("currency"),
                "status": account.get("status"),
            },
            "instrument": {
                "name": broker_symbol,
                "instrument_id": instrument_id,
                "tradable_instrument_id": tradable_id,
                "route_ids": routes,
                "lot_metadata": lot_metadata,
            },
        }

    def _authenticate(
        self,
        endpoint: str,
        payload: dict[str, str],
        operation: str,
    ) -> _Tokens:
        data = self._request_json(
            "POST",
            endpoint,
            operation=operation,
            json=payload,
        )
        tokens = _envelope_data(data, operation)
        access_token = tokens.get("accessToken")
        refresh_token = tokens.get("refreshToken")
        if not isinstance(access_token, str) or not access_token:
            raise TradeLockerDiagnosticError(
                f"Demo {operation} response did not contain an access token."
            )
        if not isinstance(refresh_token, str) or not refresh_token:
            raise TradeLockerDiagnosticError(
                f"Demo {operation} response did not contain a refresh token."
            )
        return _Tokens(access_token, refresh_token)

    def _get_data(
        self,
        endpoint: str,
        *,
        headers: dict[str, str],
        operation: str,
        params: dict[str, str | int] | None = None,
    ) -> dict[str, Any]:
        data = self._request_json(
            "GET",
            endpoint,
            operation=operation,
            headers=headers,
            params=params,
        )
        return _envelope_data(data, operation)

    def _request_json(
        self,
        method: str,
        endpoint: str,
        *,
        operation: str,
        headers: dict[str, str] | None = None,
        params: dict[str, str | int] | None = None,
        json: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            response = self._http.request(
                method,
                f"{DEMO_API_BASE_URL}{endpoint}",
                headers=headers,
                params=params,
                json=json,
            )
        except httpx.HTTPError:
            raise TradeLockerDiagnosticError(
                f"TradeLocker demo {operation} request failed (redacted)."
            ) from None

        if 300 <= response.status_code < 400:
            raise TradeLockerDiagnosticError(
                f"TradeLocker demo {operation} rejected an HTTP redirect."
            )
        if not 200 <= response.status_code < 300:
            raise TradeLockerDiagnosticError(
                f"TradeLocker demo {operation} returned HTTP {response.status_code}."
            )
        try:
            body = response.json()
        except ValueError:
            raise TradeLockerDiagnosticError(
                f"TradeLocker demo {operation} returned invalid JSON."
            ) from None
        if not isinstance(body, dict):
            raise TradeLockerDiagnosticError(
                f"TradeLocker demo {operation} returned an unexpected response shape."
            )
        return body


def _envelope_data(body: dict[str, Any], operation: str) -> dict[str, Any]:
    if body.get("s") != "ok":
        raise TradeLockerDiagnosticError(
            f"TradeLocker demo {operation} returned an unsuccessful API envelope."
        )
    data = body.get("d")
    if not isinstance(data, dict):
        raise TradeLockerDiagnosticError(
            f"TradeLocker demo {operation} returned an unexpected API envelope."
        )
    return data


def _as_identifier(value: object) -> str | None:
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        identifier = str(value)
        return identifier if identifier else None
    return None


def _route_ids(value: object) -> dict[str, str | int]:
    if not isinstance(value, list):
        return {}
    routes: dict[str, str | int] = {}
    for route in value:
        if not isinstance(route, dict):
            continue
        route_type = route.get("type")
        route_id = route.get("id")
        if (
            not isinstance(route_type, str)
            or route_type.upper() not in ("INFO", "TRADE")
            or not isinstance(route_id, (str, int))
            or isinstance(route_id, bool)
        ):
            continue
        normalized_type = route_type.upper()
        if normalized_type in routes:
            raise TradeLockerDiagnosticError(
                f"Instrument has multiple {normalized_type} routes; refusing ambiguity."
            )
        routes[normalized_type] = route_id
    return routes
