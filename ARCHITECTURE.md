# Architecture — diddi-go-backend

> Inside view of this module. Read this before touching code.
> Last checked against code: 2026-12-08 (commission and destination change, tickets 315 and 316; payment access, 299; driver status outbox, 285; FISSA trace, 282). Before that 2026-12-07 (ticket 281; the rest of the file was last checked 2026-11-25). Anything not checked is marked "not verified".

## 1. Purpose
DiddiGo is the ride-hailing (VTC) backend of DiddiFree. It owns quotes, rides, driver matching, driver KYC/vehicles, partners/fleets, the ride payment record and the driver wallet/ledger.
It does NOT own identity (DiddiFreeID), payment execution (DiddiPay), maps/routing (DiddiMap), file storage (DiddiFiles), campaigns/discount rules (DiddiRewards) or chat/calls (DiddiComms).

## 2. Stack
- Language: Python >= 3.11 (`pyproject.toml`).
- Framework: FastAPI + uvicorn, one process, modular monolith (`app_base/main.py`). FastAPI is pinned `<0.166` in `pyproject.toml` (ticket 351, PM decision 2026-12-09: 0.166 / Starlette 1.10 loses the router prefix in `scope["route"].path`). Locked today: FastAPI 0.140.8, Starlette 1.3.1. Docker (`uv sync --frozen`) and CI (`uv sync --frozen --all-groups`) install from `uv.lock`. Lifting the pin is a PM decision.
- Database: PostgreSQL 16 + PostGIS (`postgis/postgis:16-3.4-alpine`), SQLAlchemy 2 async + asyncpg, GeoAlchemy2.
- Migrations: Alembic (`alembic/`), run at container start (`docker/start.sh`).
- Redis 7: driver locations, ride offers, idempotency stores, payment return contexts, caches, (the Rewards Redis stream is no longer written: facts protocol).
- HTTP client: httpx. JWT: PyJWT (HS256 local, RS256 via JWKS).
- Observability: OpenTelemetry OTLP HTTP, Prometheus text on `/metrics` (`app_base/core/observability/`, `metrics.py`).
- Tooling: uv (`uv.lock`), ruff, pytest + pytest-asyncio. Docs portal: mkdocs (`mkdocs.yml`, `Dockerfile.docs`).

## 3. Layout
| Path | What lives there |
|---|---|
| `app_base/main.py` | App creation, middleware, error handlers, all router mounts, `/health`, `/ready`, `/metrics`. |
| `app_base/core/` | Settings, DB engine, Redis, auth dependencies, identity/JWT checks, errors, DI wiring (`deps.py`), lifespan, telemetry. |
| `app_base/modules/auth/` | Local users ("shadow users"), OTP, local JWT session. |
| `app_base/modules/ride/` | Quotes, rides, matching, drivers, vehicles, KYC, scoring, WebSocket, internal S2S routers, FISSA price route (`fissa_router.py`, `fissa_estimate.py`), clients for DiddiMap / DiddiFiles / DiddiRewards / DiddiFreeID capabilities. |
| `app_base/modules/payment/` | Ride payment, DiddiPay client and webhook, driver wallet, top-ups, withdrawals, passenger debts, reconciliation, Rewards outbox. |
| `app_base/modules/partner/` | Partners, fleets, members, vehicle assignment (public admin + internal S2S routers). |
| `app_base/modules/notification/` | Device registration, FCM push, SMS providers. |
| `app_base/modules/observability/` | Admin log search through Loki. |
| `app_base/modules/audit/` | Backoffice audit events (model + repository only). |
| `app_base/shared_kernel/` | Small cross-module contracts and types (`GeoPoint`, routing, payment, sms, capabilities). |
| `app_base/tools/` | CLI helpers: `create_admin.py`, `reconcile_payments.py`. |
| `alembic/versions/` | 42 migration files (2026-07-28 to 2026-11-23). |
| `tools/` | API contract generator (`generate_api_contract.py`, `contract_artifacts.py`). |
| `docs/` | Generated API contract (`docs/api/`), integration notes, admin manifest, frontend briefs. `docs/archive/` is old. |
| `tests/` | 77 test files; mix of `unit`-marked tests and integration tests needing Postgres + Redis. |
| `docker/`, `docker-compose*.yml`, `Dockerfile*` | Build and deployment. |
| `bruno/` | Bruno API collection (not verified in detail). |

## 4. Layers and rules
Each module is a vertical slice: `presentation/` (routers, schemas) → `application/` (services) → `domain/` (entities, interfaces) ← `infra/` (SQLAlchemy models, repositories, HTTP clients).
- Routers get services through FastAPI `Depends` factories in `app_base/core/deps.py`. Add new wiring there.
- Long-lived clients (DiddiMap, DiddiPay, DiddiRewards, DiddiFiles, identity capabilities, SMS, Redis) are created once in `app_base/core/lifespan.py` and stored on `app.state`.
- All business errors are raised as `ApiError(status, code, message, details)` (`app_base/core/errors.py`); codes live in `app_base/core/error_codes.py`.
- Structured logs go through `log_event()` (`app_base/core/observability/events.py`).
- **Request correlation P1-P6** (standard section 10, ticket 179), in `app_base/core/observability/`, copied from the reference skeleton (`coord/standards/reference/service-skeleton`, decision 2026-12-02), one wiring call `setup_observability(app, ...)` in `main.py`:
  - P1 `request_logging.py`: pure ASGI middleware outside Starlette's error middleware. `X-Request-ID` kept if it matches `[A-Za-z0-9._-]{1,128}`, `X-Correlation-ID` used only when it is absent, else a new UUID; W3C `traceparent` read; `X-Request-ID` on every response, crash 500 included; one access line `http.request.completed` / `http.request.failed` (route template, method, status, `duration_ms`, user id and role) and the HTTP metrics.
  - P2 `context.py`: the one ContextVar, reset in `finally`. Presentation reads it with `get_request_id()`; domain and application never do.
  - P3 `logging.py`: one JSON line per log on the root logger (every library), `request_id` / `trace_id` / `span_id` when known, absent ones omitted. `log_event()` keeps its API. Uvicorn access log off (`--no-access-log` in `docker/start.sh`). `otlp_logs.py` sends the same lines to DiddiObserve when `OTEL_LOGS_ENABLED=true`.
  - P4 `http_client.py`: every `httpx` client sends `X-Request-ID` (bound id, else a new one; a header set by the caller is kept), tracing on or off. `traceparent` added by the httpx instrumentation when tracing is on. One place (`_propagate_to`) for a later allow-list (D9: all hosts for now).
  - P5 `async_context.py`, `workers.py`: each worker run gets an execution id `<job>-<16 hex>` (`worker_iteration`). Rewards facts keep the ids of the request that queued them under `_ctx` in the outbox payload (captured in `payment/infra/repositories.py`, removed and restored in `DiddiRewardsClient.report_fact`), never sent to Rewards. The capability outbox keeps its `request_id` column (captured in the repository).
  - P6 `tracing.py`: OTLP HTTP/protobuf, off when `OTEL_EXPORTER_OTLP_ENDPOINT` is empty, ParentBased (10 % in production, 100 % elsewhere, `OTEL_TRACES_SAMPLER_ARG` overrides), only allow-listed span attributes exported (no URL, query, header). An empty certificate setting never turns HTTPS verification off.
  - Tests: `tests/test_correlation.py` (the 16 reference cases).
- The layering is not strict in practice: `ride/application/services.py` imports `ride/infra/diddirewards_client.py`, `core/auth_deps.py` imports module repositories, and the payment service reads and saves rides. The graph reports no import cycles (`graphify-out/GRAPH_REPORT.md`).
- **The rules are now checked** (standard section 9, ticket 161). `pyproject.toml` (`[tool.ruff.lint]`: TID251 banned imports, C901 max 15, T20, ERA001) and `tests/test_architecture.py` (domain imports, application -> infra/presentation, settings read, files over 800 lines; marked `unit`, static). Today's violations are the baseline: `per-file-ignores` lines marked `# baseline` and `tests/architecture_baseline.txt`. The check fails on a new violation, and on a baseline line that is no longer a violation. The list may only shrink.

## 5. Main flows
1. **Quote** — `POST /v1/rides/pricing/estimate`: `ride/presentation/router.py` (`estimate_pricing`) → `RideService.create_quote` (`ride/application/services.py`) → DiddiMap route estimate (`ride/infra/routing_client.py`) → optional DiddiRewards quote when `DIDDI_REWARDS_ENABLED=true` and either the app sent `campaign_id` or `DIDDI_REWARDS_AUTO_QUOTE_ENABLED=true` (then Rewards picks the offer, ticket 040) (`ride/infra/diddirewards_client.py`) → row in `ride_quotes`. If Rewards fails, the quote is still returned at full price with `rewards.reason = "rewards_unavailable"`.
2. **Create ride and match** — `POST /v1/rides`: `create_ride` in `ride/presentation/router.py` → `RideService.request_ride` (consumes the quote, reserves the Rewards benefit if any) → `MatchingService.try_match` (`ride/application/matching_service.py`; Redis driver locations in `ride/infra/driver_location.py`, offers in `ride/infra/offer_store.py`) → offer sent to drivers by WebSocket and push. Drivers answer with `POST /v1/rides/{id}/accept|decline`.
3. **Ride lifecycle** — `PATCH /v1/rides/{id}/status`, `/arrive`, `/start` (start code), `/waiting/*`, `/cancel` → `RideService` → state machine `ALLOWED_TRANSITIONS` in `ride/domain/entities.py`. Invalid moves return `409 INVALID_STATUS_TRANSITION`. Cancel releases the Rewards reservation (`_release_rewards_if_needed`).
4. **Realtime** — one socket `/v1/ws?token=<access_token>` (`ride/presentation/websocket.py`). Server events: `ride.status_changed`, `ride.driver_location`, `ride.no_driver_found`, `ride.new_request`. Client events: `driver.location_push`, `ride.subscribe`. No replay after reconnect.
5. **Pay a ride** — `POST /v1/payments/{ride_id}/prepare` → `PaymentService.prepare_payment` (`payment/application/services.py`) → cash path, or `DiddiPayClient.create_payment_intent` (`payment/infra/diddipay_client.py`). Result arrives by signed webhook `POST /internal/webhooks/diddipay` → `apply_diddipay_webhook` (HMAC check, dedupe in `webhook_events`). Cash is confirmed by `POST /v1/payments/{ride_id}/confirm-cash`. Settlement writes the driver ledger (`_record_ride_settlement`), confirms the Rewards benefit and enqueues a Rewards event.
6. **Background workers** (started in `core/lifespan.py`): `payment-reconciliation` (`payment/application/reconciliation.py`, re-reads DiddiPay for late payments), `rewards-events` (`payment/application/rewards_events.py`, when `DIDDI_REWARDS_ENABLED=true`: sends the facts of the SQL outbox to Rewards, pays the bonuses Rewards answers with, re-reads pending actions every 60 s), `capability-projection` (`ride/application/capability_projection_worker.py`, pushes driver status to DiddiFreeID, and since ticket 084 the driver access status queue, when `DRIVER_ACCESS_STATUS_SYNC_ENABLED=true`), `rewards-reservations` (`payment/application/rewards_reservations.py`, every 60 s when `DIDDI_REWARDS_ENABLED=true`: retries failed Rewards confirms and releases on ended rides of the last 7 days). Their health shows in `GET /ready` under `components.workers`.

## 6. Data
- One PostgreSQL database, owned only by this repo. Schemas managed by Alembic: `auth`, `audit`, `ride`, `payment`, `notification`, `partner` (`alembic/env.py`, `INCLUDE_SCHEMAS`).
- Main tables (from `__tablename__` in each `infra/models.py`):
  - auth: `users`, `otp_codes`. notification: `user_devices`. audit: `backoffice_events`.
  - ride: `rides`, `ride_quotes`, `ride_status_history`, `ride_stops`, `ride_supplements`, `ride_ratings`, `ride_route_points`, `ride_location_batches`, `ride_emergency_events`, `driver_profiles`, `vehicles`, `pricing_rules`, `emergency_contacts`, `driver_priority_events`, `dispatch_config`, `driver_capability_projection_states`, `driver_capability_projection_events`, `fissa_searches`, `fissa_daily_summary`.
  - payment: `transactions`, `passenger_debts`, `webhook_events`, `rewards_event_outbox`, `driver_wallets`, `driver_ledger_entries`, `driver_topups`, `driver_withdrawals`, `driver_withdrawal_quotes`, `driver_withdrawal_verifications`.
  - partner: `partners`, `partner_members`, `partner_driver_links`, `vehicle_assignments`.
- Migrations: `alembic/versions/`. The DB URL comes from `DATABASE_URL` (settings), not from `alembic.ini`. The app never calls `create_all` (`app_base/core/database.py`).
- Redis: runtime state only (driver positions, offers, idempotency keys, return contexts, breakdown cache). `DIDDI_REWARDS_EVENTS_REDIS_URL` and `DIDDI_REWARDS_EVENTS_STREAM` are no longer used.
- `users` rows are also written on every authenticated request in identity mode ("shadow user" upsert in `core/auth_deps.py`).

## 7. Run and test
From the repo root (PowerShell). Commands are taken from `README.md`, `app_base/README.md`, `docker-compose.local.yml` and `.github/workflows/tests.yml`. They were not executed during this check.

```powershell
# Postgres (host port 15433) + Redis (host port 16380)
docker compose up -d db redis
# Apply migrations, then run the API
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m uvicorn app_base.main:app --reload
# Or everything in Docker with reload (API on port 18000)
docker compose -f docker-compose.yml -f docker-compose.local.yml up

# Tests
.venv\Scripts\python.exe -m pytest -m unit -q   # no Postgres/Redis needed
.venv\Scripts\python.exe -m pytest -q           # needs Postgres on 15433 and Redis on 16380
.venv\Scripts\ruff check .

# Regenerate the API contract after any HTTP or WebSocket change
.venv\Scripts\python.exe tools\generate_api_contract.py
```
- Integration tests create and drop a `diddi_go_test` database through Alembic and force local HS256 tokens (identity mode off) — see `tests/conftest.py`.
- CI (`.github/workflows/tests.yml`): ruff, compileall, unit tests, full tests, Docker build.

## 8. Critical zones — ask before editing (proposed — human to confirm)
| Path | Why it is critical | What breaks if changed wrongly |
|---|---|---|
| `app_base/core/identity.py` | Verifies DiddiFreeID user and service JWTs (RS256, JWKS, audience, scope, subject). | Every login and every S2S call fails, or unauthorised callers get in. |
| `app_base/modules/ride/domain/driver_access.py`, `ride/application/driver_access_sync.py`, `app_base/tools/backfill_driver_access_status.py` | Driver access status and first validation date sent to DiddiFreeID (ticket 084). | Wrong validation dates: bonuses for new drivers paid to old drivers, or to nobody. |
| `app_base/core/auth_deps.py` | `get_current_user`, role gates, S2S and Backoffice dependencies, shadow-user upsert. | All protected routes; admin and driver gates. |
| `app_base/core/security.py` | Local HS256 token issue/verify (used when identity mode is off, and by all integration tests). | Local auth and the whole test suite. |
| `app_base/core/service_scopes.py` | Names of the S2S scopes other modules request. | DiddiAdmin, Comms, Support, Pilotage, Pro get 403. |
| `app_base/modules/payment/application/services.py` | Payment state, DiddiPay webhook signature check, settlement, debts, Rewards confirm/correct. | Wrong amounts, double settlement, forged callbacks accepted. |
| `app_base/modules/payment/application/wallet_service.py` | Driver wallet, ledger, top-ups, withdrawals and payouts. | Driver money lost or paid twice. |
| `app_base/modules/payment/infra/diddipay_client.py` | Calls to DiddiPay with idempotency keys and S2S tokens. | Payments and payouts stop or duplicate. |
| `app_base/modules/payment/application/reconciliation.py` | Repairs payments whose webhook was lost. | Payments stuck in `requires_action`. |
| `app_base/modules/payment/infra/models.py`, `repositories.py` | Money tables and the outbox/webhook dedupe queries. | Ledger corruption, duplicate events. |
| `app_base/modules/payment/application/rewards_events.py` and `_rewards_fact` in `payment/application/services.py` | Facts sent to Rewards and the bonus lines written in driver wallets (money path). | Facts refused or counted twice; a bonus paid twice or never. |
| `app_base/modules/ride/infra/diddirewards_client.py` | Rewards contract: paths, payloads, idempotency keys, scopes. | Discounts not applied, benefits never released or consumed. |
| `alembic/versions/`, `alembic/env.py` | Schema history. Migrations run automatically at container start. | A bad migration blocks startup on staging or damages data. |
| `app_base/modules/ride/domain/entities.py` | `Ride`, `RideStatus`, `ALLOWED_TRANSITIONS`. `Ride` (161 edges) and `RideStatus` (100 edges) are graph god nodes. | Ride state machine; status values are part of the public API and WebSocket. |
| `app_base/core/errors.py`, `app_base/core/error_codes.py` | `ApiError` is the top god node (369 edges). Error body shape and codes are read by clients. | Every error response in every module. |
| `app_base/core/settings.py` | All env var names and defaults (`Settings`, graph god node). | Renaming a field silently drops a deployed variable. |
| `app_base/modules/ride/presentation/websocket.py` | WebSocket auth and event names used by the mobile app. | Live tracking and driver offers. |
| `app_base/main.py` | Router mounts and prefixes; `/health`, `/ready`, `/metrics`. | Paths change for all consumers; probes and scraping fail. |
| `tools/generate_api_contract.py`, `tools/contract_artifacts.py`, `docs/api/openapi.yaml`, `docs/api/asyncapi.yaml` | Generated public contract. The YAML files are outputs: regenerate, do not hand-edit. | Contract drifts from code; `tests/test_contract_artifacts.py` covers the generator. |
| `docs/diddigo.admin.v1.json` | Admin manifest: command paths and scopes for DiddiAdmin. | Backoffice commands break. |
| `Dockerfile`, `docker/start.sh`, `docker-compose.yml`, `docker-compose.portainer.yml` | Build, startup guards, migrations at boot, Portainer stack (branch `stage`). | Staging deployment fails. |

An agent must NOT edit these without `critical_approved: yes` in the ticket (see `coord/PROTOCOL.md`).

## 9. Known debt and traps
- **Two auth modes.** If `IDENTITY_JWKS_URL` or `IDENTITY_BASE_URL` is set, user tokens are DiddiFreeID RS256. If not, local HS256 tokens are used. Tests force the local mode. Both paths must keep working.
- **Per-request identity cost.** In identity mode `get_current_user` builds a new `IdentityTokenVerifier` (new `PyJWKClient`) per call, fetches the profile from DiddiFreeID over HTTP, then upserts and commits a shadow user. Whether the JWKS cache is really reused is not verified.
- **Role mapping.** A DiddiFreeID `user` becomes a local `passenger`. Being a driver is decided by a local `driver_profiles` row (`require_business_driver`), not by the token.
- **Client defaults frozen at import.** `DiddiPayClient` and `DiddiRewardsClient` are dataclasses whose defaults read `settings` when the module is imported. Changing settings later does not change them.
- **Money is always whole francs (human, 2026-11-28).** One rule, `app_base/core/money.py`: nearest franc, halves up (1234.5 -> 1235). Every amount goes through `xof` / `xof_int` when computed (estimate, final fare, waiting, extras, commission, payable, cash collected, refund share, Rewards amounts), when written by the repositories (rides, quotes, payments, wallet lines and balance, top-ups, withdrawals, debts, extras), and when answered (`xof_int`, never `int()`, which truncates). Driver share = fare - commission, so they add up. Never use `round()` or a bare `quantize` on money (both send halves to the even number). The database is unchanged (`Numeric(10, 2)` holding `.00`). Decision 2026-11-30 (ticket 146): what a driver can withdraw or is shown as available is rounded DOWN (`xof_down`: `available_balance`, `available_balance_xof`, the withdrawal check); an amount typed by a user with decimals is refused, not rounded (supplement `amount`; cash collected, top-ups and withdrawals already require integers).
- **Mobile money number to charge.** Ride payments (`POST /v1/payments/{ride_id}/prepare`), passenger debts and driver top-ups send DiddiPay `customer_phone` from the request, else the account phone (a `+000…` placeholder counts as none). Without one: for `orange`, `mtn`, `moov` no phone is sent and the customer types it on PawaPay's page (DiddiPay ticket 108); for `wave`, 422 `INVALID_PAYMENT_METHOD`, `details.field` = `customer_phone`, before anything is created. An email is not required for `orange` / `mtn` / `moov` either (only Paystack needs one): without phone nor email the intent is sent with both empty and PawaPay's page asks the number. The app can let the customer pick another wallet by sending that number.
- **Refunds (tickets 115, 125).** A `diddipay.refund.*` callback carries the refund's status and amount, not the payment's: DiddiGo re-reads `GET /payment-intents/{id}` and applies `refunded` / `partially_refunded` (Rewards discount corrected, `order.refunded` fact for a full refund). The driver keeps his earnings, unless the refund says `recover_from_payee: true` (admin decision): then one `refund` debit = his ride share × refunded / paid, `reference_type` `diddipay_refund`, once per `refund_id`. A refund still pending changes nothing. A refund of a top-up is answered 2xx and ignored.
- **Driver top-up network.** `POST /v1/drivers/me/wallet/topups` needs `mobile_money_network` (`orange`, `wave`, `mtn`, `moov`), passed to DiddiPay as `network`; the old `method: "wave"` implies `wave`. Without it: 422 before any top-up or payment intent is created (PawaPay cannot charge `network=None`). The mobile money number is `customer_phone` from the request, else the account phone (a `+000…` placeholder counts as none); without one, also 422 (PawaPay needs it).
- **Driver earnings (`GET /v1/drivers/me/wallet/earnings`).** `ride_earnings` comes from completed paid rides (`driver_payout_estimate`), not from the wallet. Bonuses paid by Rewards are counted apart in `bonuses_xof`, from confirmed `rewards_bonus` ledger credits by credit day (ticket 086).
- **Driver access status in DiddiFreeID (ticket 084).** After each KYC approval, rejection or resubmission, `DriverService` queues the driver's DiddiFreeID access status if it changed (`ride/domain/driver_access.py`): active → `enabled`; approved once but not active now → `suspended`; never approved and rejected → `rejected`; still waiting → nothing. DiddiFreeID keeps the first validation date. DiddiGo has no separate suspend or reactivate action for drivers. The real first approval date comes from `kyc_review_history` (`kyc_reviewed_at` and `license_verified_at` only hold the last decision). One-time back-fill for drivers already active: `python -m app_base.tools.backfill_driver_access_status` (dry run by default, `--apply`).
- **Facts protocol (tickets 049, 066, 069).** Every payment transition queues a fact in `payment.rewards_event_outbox` (`order.paid` for every paid ride, `order.refunded` for a full refund, `order.cancelled` for a cancelled payment), even when Rewards is off; the `rewards-events` worker only runs when `DIDDI_REWARDS_ENABLED=true`. A `credit_professional` action becomes one `rewards_bonus` credit (`reference_type` `rewards_action`) in the normal wallet balance: there is no blocked balance, and nothing is taken back after a refund (decision of 2026-11-25, points 9 and 11).
- **Rewards failures are soft on quote and release, hard on reserve.** Quote falls back to full price; release is marked `release_deferred`; a failed reserve raises inside `request_ride`. The request session (`core/database.py`) rolls back on any exception, so no ride is created and the quote is not consumed. Rewards `409 right_used_up` becomes `409 REWARDS_OFFER_ALREADY_USED` (ticket 040).
- **The quoted discount is honoured (ticket 040).** The quote sends `honour_until` (= quote `expires_at`) and stores Rewards' `quote_id` on `ride_quotes.rewards_quote_id`; reserve sends it back and Rewards reserves the quoted amount. `request_ride` still reads `reserved_amount_minor` and lowers `ride.rewards_discount_amount` to it when Rewards did not honour the quote (`right_partly_used`, expired on Rewards side, no `quote_id`; ticket 003). If nothing was reserved the reservation is released and the ride is full price.
- **Offer block.** Rewards' `offer` is stored on `ride_quotes.rewards_offer`, then frozen on `rides.rewards_offer` without `history` when the ride is ordered. Shown in the estimate and in the ride detail for passenger and admin only (not the driver), not in the payment answers (drivers read them).
- **Driver bonuses route (`GET /v1/drivers/me/bonuses`, ticket 049).** Relay of the Rewards read route in `ride/presentation/rewards_router.py`; needs a driver profile of any status (not only active), unlike `require_business_driver`.
- **Offers and referral routes (`/v1/me/offers*`, `/v1/me/referral*`).** Pure relays to Rewards in `ride/application/rewards_offers.py` and `ride/presentation/rewards_router.py`; no local data. Any Rewards failure, or `DIDDI_REWARDS_ENABLED=false`, answers `503 REWARDS_UNAVAILABLE`. The referral `Idempotency-Key` is prefixed with the user id before it goes to Rewards.
- **Every Rewards reservation ends by confirm or release (ticket 014).** `rewards_status` values: `quoted`, `reserved`, `confirmed`, `corrected`, `correction_deferred`, `released`, `release_deferred`, `confirmation_refused`, `release_refused`. A confirm Rewards refuses for good (400/404/409/410/422) is ended by a release with reason `confirmation_refused`: the passenger keeps the discount, nothing is consumed in Rewards. Other failures stay `reserved` / `release_deferred` and the `rewards-reservations` worker retries them. `release_refused` is a dead end that needs a human. Shared helpers: `ride/application/rewards_release.py`. Reserve sends no `expires_at`.
- **Cash ride with a Rewards discount (ticket 039).** The driver collects the discounted amount. Settlement (`_record_ride_settlement` in `payment/application/services.py`) debits the full commission and credits the discount back with ledger type `rewards_discount`, once per ride. Mobile money rides credit the full driver share and need no such line. `WalletService.record_ride_settlement` is an unused older copy of the settlement: it does not have this credit.
- **FISSA price comparison (ticket 281).** `GET /v1/estimate` (`ride/presentation/fissa_router.py`) is for the Ministry of Transport, not for users. Own static Bearer token (`core/operator_token_auth.py`: SHA-256 in `FISSA_TOKEN_SHA256`, kill switch `FISSA_ENABLED`, Redis counter `FISSA_RATE_LIMIT_RPS`). `ride/application/fissa_estimate.py` reuses `RideService.estimate_pricing` for the three ranges (vehicle category `standard`, comfort `standard` / `comfort` / `premium`) with ONE DiddiMap route call (`SharedRouteEstimates`), and `NearbyDriversService` for `available` / `eta_seconds`. It never calls `create_quote`: no `ride_quotes` row, no Rewards. `price_with_toll` is not sent (the toll is a flat driver extra, not a route price). If the availability lookup fails, the price is still answered with `available=false`, `eta_seconds=null`. The Portainer stack lists env vars one by one: the four `FISSA_*` variables are in `docker-compose.portainer.yml` (off by default, empty hash).
- **FISSA search trace (ticket 282).** `FissaEstimateService` writes one `ride.fissa_searches` row per answered call, in its own session with a 1 s limit; a failure is only logged (`fissa.search.record_failed`). The search id goes in the deep links as `fissa_ref`; a quote keeps it in `ride_quotes.fissa_search_id` (no foreign key), and `rides.quote_id` gives the order. The `fissa-retention` worker (`ride/infra/fissa_retention_worker.py`, once a day, always on) adds whole days older than `FISSA_RETENTION_DAYS` to `ride.fissa_daily_summary`, then deletes the searches. Funnel routes: `ride/presentation/fissa_internal_router.py`.
- **Driver status outbox (ticket 285).** One event row is re-sent at every refresh (`CAPABILITY_PROJECTION_REFRESH_SECONDS`); `attempts` restarts at 0 then, so it counts the current delivery only. Errors other than 404 and conflict are retried for ever, the delay growing up to `CAPABILITY_PROJECTION_RETRY_MAX_SECONDS`: nothing would re-queue a parked event unless the driver's status changes. Retry logs: `delivery_failed` on the first failure, `delivery_stalled` (error) when the delay stops growing, `retry_summary` once per batch.
- **Who can touch a ride payment (ticket 299).** The check is in `PaymentService`, not in the router: `get_payment` (passenger, assigned driver, admin), `confirm_cash` (assigned driver only, checked before the ride status), `prepare_payment` (passenger). `ride.driver_id` is the driver profile id, not the user id. A new route on a ride's money must do the same.
- **Commission and supplements (ticket 315).** Commission = rate × (fare − accepted `toll` and `parking` supplements), whole francs (`_commission`, `_settle_fare` in `ride/application/services.py`). When the passenger decides a supplement, `_refresh_driver_share` recomputes `platform_commission` and `driver_payout_estimate` at once (not `final_fare`, set at the end of the ride). Same rule at completion and early stop.
- **Destination change (ticket 316).** `PATCH /v1/rides/{id}/destination` (`RideService.change_destination`): passenger or admin, ride `requested` to `waiting`. The estimate is recomputed over pickup → stops → new destination with today's pricing rules; the Rewards discount keeps its amount. It pushes `ride.destination_changed` (new `dropoff`, `distance_km`, `duration_seconds`, no money) to the ride's passenger and driver, subscribed or not; the app re-reads the ride for the price. Place search (`GET /v1/places/search`) drops same-name results within 300 m (`ride/application/place_search.py`, ticket 325); accent-insensitive search must be done in DiddiMap (ticket 326 to `abidjanmaps-backend`).
- **KYC and vehicle approval (ticket 343).** `DriverService.approve_kyc` and `approve_vehicle_kyv` answer 409 `KYC_REJECTED_NOT_RESUBMITTED` / `VEHICLE_REJECTED_NOT_RESUBMITTED` while the dossier is `rejected`: only the driver's resubmit puts it back to `pending_verification`, then approval works. There is no operator override yet.
- **Wallet push (ticket 340).** `ConnectionManager.broadcast_wallet_changed` sends `wallet.changed` (`reason`: `ride_completed` or `cash_confirmed`, no amount) to all sockets of the driver after the ride is completed by the driver and after `confirm-cash`; the app re-reads `GET /v1/drivers/me/wallet`. Not covered: top-ups and withdrawals settled by webhook. The per-event `delivered` logs of the capability projection and driver access sync are now one summary line per batch.
- **Stops (ticket 328).** `POST /v1/rides/{id}/stops` is for the passenger (or admin) only, so the driver cannot raise the price. `RideService._reprice_with_stops` asks DiddiMap one leg at a time and adds distance and duration, then prices the total and refreshes commission and driver share. Before the trip: pickup, stops, destination. During the trip (ticket 334): the part already driven (GPS trace distance, time minus paid waiting) plus the legs from the last known position through the stops not yet reached (no GPS point within 100 m recorded after the stop was added) to the destination; with no trace, the whole route from the pickup; DiddiMap down = stop refused (503). `ride.stop_added` and `ride.destination_changed` go through `ConnectionManager.send_to_ride_and_users`: the ride's subscribers plus all sockets of its passenger and driver (ids read from the ride row by `RideService.live_update_target`), each socket once. Events carry no money. The manager is in process memory: with several app instances an event only reaches sockets of the same instance.
- **Webhook status code.** `POST /internal/webhooks/diddipay` is declared 204 but returns 200 for a duplicate event. This is intentional (comment in `payment/presentation/router.py`).
- **Browser return pages are not confirmations.** `/payments/return` and `/wallet/return` only show a page; the app must poll DiddiGo.
- **Duplicate admin surface.** Partners and KYC exist twice: user-JWT admin routes (`/v1/admin/partners`, `/v1/drivers/{id}/kyc/*`) and S2S routes (`/internal/v1/...`). `X-User-ID` is a legacy alias of `X-Backoffice-Actor`.
- **Legacy scope alias.** `ride-summary:read` is still accepted for Pilotage (`core/service_scopes.py`).
- **`MAP_PROVIDER`** accepts only `diddimap`; anything else stops startup.
- **Docs drift.** `app_base/README.md` and the docstring at the top of `ride/presentation/websocket.py` describe older states (matching "deferred"). `docs/DIDDIREWARDS-INTEGRATION.md` still lists reserve/confirm as "to implement" although the code calls them. `/openapi.json` at runtime differs from `docs/api/openapi.yaml` (see `docs/api/open-questions.md`).
- **Stray file.** `docs/frontend/DIDDIGO_FRONTEND_BRIEF_2026-10-10 - Copie.md` is a copy.
- A mojibake string ("validÃ©") exists in `core/auth_deps.py` (`DRIVER_NOT_VERIFIED` message).

## 10. Graph
`graphify-out/GRAPH_REPORT.md` = overview. Ask the graph instead of re-reading files:
`graphify query "<question>"`, `graphify explain "<Symbol>"`, `graphify path "A" "B"`.
The graph was built from commit `a921c99b`. God nodes: `ApiError`, `Ride`, `log_event()`, `UserModel`, `RideService`, `GeoPoint`, `RideStatus`, `DriverProfile`.
