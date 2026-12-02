# fictional-engine

Stateful Telegram-to-TradeLocker trading engine.

The first release reads messages from an authorized Telegram user session, classifies and parses Trading Busters signals, maintains session/order state, and executes only against a TradeLocker demo account. Promotional and informational messages never create broker actions.

## Safety defaults

- `EXECUTION_MODE=shadow`
- `ALLOW_LIVE_TRADING=false`
- unresolved or ambiguous messages become `MANUAL_REVIEW`
- every broker command is idempotent and audited
- secrets belong in local `.env` files or GCP Secret Manager, never in Git
- live trading is outside the MVP and requires an explicit reviewed change

## Planned stack

- Python 3.12
- asyncio
- Telethon-compatible Telegram adapter
- Pydantic domain models
- HTTP client behind a TradeLocker adapter interface
- PostgreSQL in GCP; SQLite is allowed for local tests
- pytest, Ruff and mypy
- Docker deployment on GCP

## Documentation

- [Copilot instructions](.github/copilot-instructions.md)
- [Project specification](docs/PROJECT_SPEC.md)
- [Domain model and state machine](docs/DOMAIN_MODEL.md)
- [Milestones](docs/MILESTONES.md)
- [Test plan](docs/TEST_PLAN.md)
- [Representative messages](docs/SAMPLE_MESSAGES.md)
- [GCP deployment](docs/DEPLOYMENT_GCP.md)

## Intended processing flow

```text
Telegram update
  -> immutable raw-message store
  -> message classifier
  -> deterministic parser
  -> state-machine validation
  -> optional quality scorer
  -> risk gate
  -> TradeLocker adapter
  -> execution and reconciliation log
```

The future quality model is advisory-only until walk-forward and shadow-mode evidence supports any policy change.

## M0 quickstart

1. Install Python 3.12.
2. Create a local env file from `.env.example`.
3. Install development dependencies:

```bash
python3 -m pip install -e .[dev]
```

4. Run all repository checks with one command:

```bash
make check
```

Optional local guardrails:

```bash
pre-commit install
```

## M1 replay

M1 adds immutable raw Telegram message storage, message versioning, fixture replay, and an Alembic migration for the raw-message table.

Replay the sanitized sample fixtures into a local SQLite database:

```bash
fictional-engine-replay fixtures/replay/september-9-m1.json --database-url sqlite:///./data/replay.sqlite3
```

The replay command applies database migrations, sorts fixture inputs by occurrence timestamp and message order, stores exact duplicates idempotently, and creates linked immutable versions for edited messages.

## M3 state machine

M3 adds persistent session, order, position, processed-event, manual-review, and command-outbox tables. The stateful processing path resolves context-dependent parser events such as replacement orders with missing instruments and `TP.` status messages against the persisted session state.

For the September 9 fixture sequence, the state machine:

- creates the initial pending orders
- marks the triggered sell order as an active position
- cancels only the matching pending buy order
- resolves the replacement buy order from session context
- records `TP.` as a state transition without creating a close-position command
- ends the session without implicitly closing positions or canceling unspecified orders

The transactional outbox persists broker intents atomically with state mutations and processed-event markers so replay and restart do not create duplicate commands.

## Development automation

The `development_automation` package now includes:

- append-only control messages and run events under `control/`
- deterministic workflow projection and dispatcher intent recovery
- a live GitHub/Copilot task adapter
- a live OpenAI Responses API review adapter
- a portable dispatcher entrypoint for GitHub Actions or local replay

The authoritative append-only control ref for both agents is `refs/heads/copilot/development-automation-control`, while workflow code and policy still come from `main`. Increment C still enforces a hard stop after `SECOND_TASK_CREATED`: the first follow-up task may be created as an auditable artifact, but it is never dispatched in this milestone.

See [docs/DEVELOPMENT_AUTOMATION_OPERATIONS.md](docs/DEVELOPMENT_AUTOMATION_OPERATIONS.md) for required environment variables and the dispatcher entrypoint command.

## M4 Telegram user-session adapter

M4 adds a read-only MTProto adapter with deterministic catch-up and restart-safe processing.

- only the configured channel is processed during listen
- new and edited messages are stored as immutable versions before parsing
- duplicate versions resume parsing and state application idempotently
- live ingestion atomically records pending processing, recovered in ingestion order before catch-up
- bounded catch-up with overlap recovers late edits
- handlers buffer live messages while catch-up runs, then process updates sequentially
- reconnect/backoff and flood-wait paths preserve idempotency
- runtime is shadow-only and never calls TradeLocker in M4

CLI commands:

```bash
fictional-engine-telegram login
fictional-engine-telegram list-dialogs
fictional-engine-telegram listen
```

Required Telegram configuration:

- `TELEGRAM_API_ID`
- `TELEGRAM_API_HASH`
- `TELEGRAM_PHONE_NUMBER` (login only)
- `TELEGRAM_SESSION_PATH`
- `TELEGRAM_CATCHUP_LIMIT`
- `TELEGRAM_CHANNEL_ID` (required for listen only)

For local setup, configure these values in an uncommitted `.env`, run `login` interactively
to authorize the user session (including 2FA when requested), then use `list-dialogs` to
identify the channel ID and start `listen`. The session file is private credential material;
back it up securely and never commit or share it. The listener is non-interactive and must
be restarted after its session is revoked. Catch-up is bounded by the configured limit and
overlap; outages longer than that window or edits outside the overlap require manual review
and reconciliation if they were not stored. Stored pending live versions are recovered without
Telegram redelivery, including edits outside the overlap. Run only one listener per channel:
the processing queue does not coordinate concurrent listeners. The migration does not backfill
pre-upgrade raw versions because historical fixture data and completed messages cannot be
distinguished reliably from stranded updates. Manually reconcile potentially stranded pre-upgrade
data before relying on recovery; do not blindly replay the raw history. If pending processing
fails, the listener stops before catch-up and retries on restart. Recovery leaves the checkpoint
unchanged so catch-up cannot skip older updates, even if another restart occurs before catch-up.
If more messages than the
configured limit are found after a checkpoint,
the listener stops instead of advancing past a gap. No broker execution is enabled.

## M5a TradeLocker demo diagnostic

The opt-in `fictional-engine-tradelocker diagnose` command authenticates only against the
fixed TradeLocker demo API host. It lists demo accounts, requires an exact configured
`TRADELOCKER_ACCOUNT_ID`, resolves only an exact `BROKER_SYMBOL` name in that account,
and reports the instrument identifiers, available INFO/TRADE routes, and available lot
metadata. The command performs no order, position, or outbox operations.

Set `TRADELOCKER_USERNAME`, `TRADELOCKER_PASSWORD`, `TRADELOCKER_SERVER`,
`TRADELOCKER_ACCOUNT_ID`, and `BROKER_SYMBOL` in an uncommitted local `.env`, then run:

```bash
fictional-engine-tradelocker diagnose
```

For refresh-token authentication, set `TRADELOCKER_REFRESH_TOKEN` instead of the
username/password/server values. Keep all TradeLocker credentials and tokens local;
the command never prints tokens. This diagnostic is read-only and its mocked tests do
not verify broker-specific symbol mappings. CI does not call the external API.

## Container

- Build and run with Docker Compose:

```bash
docker compose up --build
```

- The container runs as a non-root user (`app`).
