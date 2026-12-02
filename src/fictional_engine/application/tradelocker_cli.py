from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from fictional_engine.adapters.tradelocker.diagnostic import (
    TradeLockerDemoDiagnostic,
    TradeLockerDiagnosticError,
)
from fictional_engine.config.settings import TradeLockerDiagnosticSettings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only TradeLocker demo account and instrument diagnostic"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("diagnose", help="authenticate and inspect the configured demo account")
    parser.parse_args(argv)

    try:
        settings = TradeLockerDiagnosticSettings()
        with TradeLockerDemoDiagnostic() as diagnostic:
            result = diagnostic.run_diagnostic(
                account_id=settings.tradelocker_account_id,
                broker_symbol=settings.broker_symbol,
                email=(
                    settings.tradelocker_username.get_secret_value()
                    if settings.tradelocker_username
                    else None
                ),
                password=(
                    settings.tradelocker_password.get_secret_value()
                    if settings.tradelocker_password
                    else None
                ),
                server=settings.tradelocker_server,
                refresh_token=(
                    settings.tradelocker_refresh_token.get_secret_value()
                    if settings.tradelocker_refresh_token
                    else None
                ),
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except TradeLockerDiagnosticError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        print("TradeLocker diagnostic failed; check local settings and retry.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
