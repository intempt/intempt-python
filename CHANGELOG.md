# Changelog

## 5.1.0 — 2026-12-16

### Added

- `choose` reads `variantKey` from each `/v1/choose` row (str or None) as `Choice.variant_key`; the
  exposure item sends `variantKey` with `variantId` when present. A row without it sends the same item as before.

## 5.0.0 — 2026-12-06 — breaking

The SDK takes only the per-source short token and calls the short gateway routes
(contracts.md C-7.2b; plan.md Decisions 6 Dec 7, 17-24, 30). Installed older versions are
unaffected.

### Removed — breaking

- **`org`, `project`, `api_key` and `source_id`.** `Intempt(token)` / `Intempt(token=...)` is the
  only init. Passing a removed option raises `IntemptConfigError`, so a stale config fails at
  construction instead of sending to a route that no longer exists. `ApiKeyCredentials` and the
  `a.b.c` long-token parsing are gone with them; there is no API key anywhere in the SDK.
- **The org/project routes** (`/v1/{org}/projects/{project}/...`, `/sources/{id}/track`,
  `/flags/*`) and the **flag stream** (`GET /flags/stream`, its cache freshness and invalidation).
  There is no handshake and no SSE: the SDK stays per call.
- `ResolvedConfig.org`, `.project`, `.source_id` and `project_path()`; `gateway_path(route)`
  replaces it.
- `ChooseContext` / `FlagContext` with only a `profile_id`: a read needs a `user_id`, as in
  intempt-node, because the gateway now supplies the source.

### Changed — breaking

- **Every call sends `Authorization: Source <token>`** (24 chars, lowercase Crockford base32, no
  dots; anything else is refused at construction):
  `POST /v1/track`, `POST /v1/choose`, `POST /v1/expose`, `POST /v1/feeds/{feedId}/data` (feed id
  URL-encoded), `POST /v1/consents/data`. No body carries `sourceId`.
- **Flags ride on `/v1/choose`.** `variation*` sends one choose with `names: [key]` and
  `exposure: false` and reads `flags[key]` from the answer; `all_flags` sends no `names`. A key
  missing from the answer is `FLAG_NOT_FOUND`. `variation(..., disable_exposure=True)` queues no
  exposure. The 24 h outage fallback cache stays.
- **`choose()` always sends `exposure: false`.** The exposure is queued when the code reads a
  choice's `body`, once. `Choice.name` is the answer's `selectorName` (falling back to `name`);
  `Choice` is no longer a frozen dataclass; every `body` is kept, empty included.
- **Exposure goes through a batch.** One daemon thread posts at most 100 items per
  `POST /v1/expose`, on a 1 s timer, fire-and-forget; `flush()` and `close()` send what is queued,
  nothing is queued after `close()`, `postfork()` drops the parent's queue.

### Not available

- The choose answer's `flags` map and the `experienceId` / `variantId` / `selectorName` fields are
  UNVERIFIED: audience-service does not build them yet (NSDK-5-N1). `/v1/choose`, `/v1/expose`,
  `/v1/feeds` and `/v1/consents` are not on the gateway yet; against it only `track` works until
  they land.

## 4.0.0 — 2026-12-02 — breaking

Aligns flags and experiments with intempt-node (SDK-ALIGN). Flags move off
`/optimization/choose-api` onto the flag routes, because audience-service stops serving
flags through choose-api (D20): on the released versions `variation` and `all_flags`
would then return only the default.

### Changed — breaking

- **`opt_out()` discards the buffered events at once** (SDK-API-CONTRACT optOut). Before,
  they were dropped only at send, so an `opt_in()` before the next flush still sent events
  captured before the `opt_out()`. A batch already being sent is dropped by the send-time
  gate.
- **`variation` and friends read flags only.** `variation`, `variation_detail`,
  `bool_variation`, `string_variation`, `number_variation` and `json_variation` read
  `POST /flags/evaluate` (one key; the server records the exposure), or `/flags/all` for
  that key with `disable_exposure=True`. They no longer resolve an experiment or a
  personalization by key: read those with the new `choose()`. There is no fallback to
  choose-api.
- **`all_flags(context)` reads `POST /flags/all` and returns a `FlagMap`**, not a `dict`.
  The call records nothing; the first read of each served key from the map
  (`m[key]`, `m.get(key)`, or anything that reads every value) sends `/flags/expose` once,
  in the background. Listing keys, `len` and `in` expose nothing. `json.dumps(m)` needs
  `dict(m)`, which exposes every served key. A key the server returns with nothing served
  maps to `None` (it used to be left out). The `log_exposure` argument is removed.
- **No flag read raises for a caller mistake** (S11). A bad key returns the default with
  `reason="error"`, `error_code="FLAG_NOT_FOUND"`; a context with no usable identity (or
  not a `FlagContext`) returns it with `TARGETING_KEY_MISSING`; each logs one warning per
  key. They used to raise `IntemptConfigError`. A closed client still raises.
- **A wrong-typed value is `TYPE_MISMATCH`** (F30), checked against the server's declared
  `valueType` when sent. `json_variation` accepts any JSON value, arrays and scalars
  included. A 404 is `FLAG_NOT_FOUND`; a 500 is `GENERAL`.
- **`FlagDetail` carries the server's answer** (F6): `reason` is passed through
  (`targeted`, `not_targeted`, `not_in_rollout`, `off`, `killed`, `not_client_side`), plus
  `error_code`, `variation_id`, `value_type`, `rule` and `variant`. `FlagReason` is now
  `str`; `holdout` is gone.
- **408 is `timeout` and 429 is `server`** in `FlagError.kind` (they were `bad_request`).
- **Flag and choose reads time out at `flag_timeout`, 2 s by default** (S11, D19), and
  wait for a request slot no longer than that. Tracking keeps `timeout`.

### Deprecated

- **`wait_for_initialization()`** does nothing (there is nothing to load) and now emits a
  `DeprecationWarning`; removed in the next major.

### Added

- **`choose(context, names=, groups=, disable_exposure=)`** (D13): experiments and
  personalizations over `/optimization/choose-api`, returning `list[Choice]` (`name`,
  `body`, `group`, `experience_id`, `variant_id`, `reason`). A runtime failure returns
  `[]` after one log line; a context with no identity or a name the service would refuse
  raises `IntemptConfigError`. `ChooseContext` or `FlagContext` is accepted.
- **Flag cache and stream** (F15): one `GET /flags/stream` connection per process
  (reconnects 1 s doubling to 60 s); while it is connected an answer younger than 60 s is
  served from memory and a `flags_changed` event drops the named keys at once. A read that
  fails for a reason that may recover serves the last-known value for up to 24 h with
  reason `cached`. At most 10,000 entries. A `disable_exposure` answer never serves a
  read that owes an exposure; a read served from memory sends nothing, as in Node. A flag read
  of the wrong type logs one `TYPE_MISMATCH` warning per key.
- **`postfork()`**: starts the flag stream, cache trust and connection pool over in a
  forked worker (gunicorn `post_fork`, uWSGI `@postfork`), as LaunchDarkly Python 9.11+.
  On POSIX it also runs by itself after `os.fork()`.
- **`flag_timeout`** option, settable with `set_config`.
- `FlagContext.session_id` is sent on `/flags/evaluate` and `/flags/expose`.
- **`IntemptFlags(**config)`**, the flags-only client, after intempt-node's
  `IntemptFlagsClient`: `variation`, `variation_detail`, the typed variations, `all_flags`,
  `postfork`, `close()` and `with`. It builds the transport and the flag cache and stream
  only: no event buffer, no exit hook, and `from intempt import IntemptFlags` imports none
  of the tracking modules (the package now loads `Intempt` and the other tracking names on
  first use). Takes `Intempt`'s options and credential; `batch`, `max_request_events`,
  `max_concurrent_requests` and `on_delivery_failure` raise `IntemptConfigError`, as Node's
  `IntemptFlagsConfig` leaves out the same four.

### Fixed

- **A batching client survives a fork.** A client made before `os.fork()` (gunicorn or
  uWSGI preload, `multiprocessing`) gave each child a buffer whose flush timer was dead, so
  the child auto-flushed nothing, could block on a lock a parent thread held, and its
  `flush()` re-sent the events the parent had queued. `postfork()`, which also runs by
  itself after `os.fork()` on POSIX, now starts the child's buffer empty with new locks and
  a new timer; events queued before the fork are sent by the parent only.

## 3.1.0 — unreleased

### Added

- **`has_opted_out()`** (INT-5416), the inverse of `is_opted_in()`: true after
  `opt_out()` and after `close()`. The public docs already name it.

### Changed — behaviour

- **A `datetime` or `date` inside `properties`, `user_attributes` or
  `account_attributes` is sent as an ISO-8601 UTC string with milliseconds**
  (INT-5418), `YYYY-MM-DDTHH:MM:SS.sssZ`, as the Swift, JS, Node and React Native SDKs
  send it. Before, a `datetime` went out as epoch milliseconds and a `date` raised
  `TypeError`. A naive `datetime` is read as UTC (it was read as local time); a `date`
  is midnight UTC. The event `timestamp` option is unchanged and stays epoch
  milliseconds.

### Fixed

- **`ecommerce.ordered()` gives each product line its own `eventId`** (INT-5415).
  The lines shared one id, and the server kept only one line of a multi-product order.

## 3.0.0 — 2026-11-13

### Changed — breaking

- **Each request is sent once** (INT-7436). 503 and 429 get one resend after
  `Retry-After` clamped to 1–60 s (1 s when absent); a wait over 5 s drops the batch
  instead of sleeping. Every other answered status, 413 included, and a timeout after
  the request was written are dropped and reported. A batch that never reached the
  server stays queued for the next flush. The exponential backoff, the circuit breaker
  and the 413 halving are gone. `IntemptApiError.retryable` is now true for 429 and 503
  only; new `reached` and `timed_out` attributes say how a transport failure happened.
  A pooled keep-alive socket the server already closed is not a lost batch: the
  transport reconnects once at once and sends on the fresh socket.
- **A kept batch waits for the timer, and the queue cap evicts the oldest event**
  (ruling R4). While a batch that never reached the server is kept, reaching `size`
  no longer sends; the batch goes out at the next `flush_ms` tick or an explicit
  `flush()`. At `max_queue` the oldest queued event is dropped and reported `dropped`
  and the new event is queued (`track` returns True); before, the new event was refused.
- **Writes no longer raise for a delivery problem** (INT-7444). `track`, `track_batch`,
  `identify`, `group`, `consent.grant/revoke` and the `ecommerce` methods return `bool`
  (queued in batch mode, delivered in direct mode). A new `on_delivery_failure` option
  receives a `DeliveryFailure` once per batch on its final outcome. `flush()` and
  `close()` return `FlushResult(sent, failed)`. Code that caught `IntemptApiError`
  around a write must read the return value or the listener instead. Bad arguments and
  a closed client still raise; `recommend()` still raises.
- **`all_flags()` no longer records exposures** (INT-7456). It sends `exposure: false`,
  so a bulk read does not count every key as seen; read the key you show with
  `variation()`, or pass `all_flags(..., log_exposure=True)`. Needs the matching
  audience-service change; until then the service ignores the field.

### Added

- **`on_flag_error` and public `variation_detail()`** (INT-7454). A failed evaluation
  still returns the default, and now calls `on_flag_error(FlagError(key, kind, status))`
  with `kind` one of `auth`, `bad_request`, `server`, `timeout`, `network`, `parse`.
  `variation_detail()` returns `FlagDetail(value, reason, error)` with `reason="error"`
  on a failure; a 200 with no choice stays `off`. 401/403 is logged at error level once
  per client, naming the key prefix and `source_id`, then at debug.
- **`disable_exposure=True`** on `variation`, `variation_detail` and the typed variants
  (INT-7456), for a read that does not display the value.

## 2.1.0 — unreleased

### Changed

- **`source_id` is validated at init** (INT-7455). It must be a positive 64-bit
  integer as a string of digits (`^[1-9][0-9]{0,18}$`, at most
  9223372036854775807), which is what the API parses. A value such as `"abc"`,
  `"0"` or a 20-digit id used to pass init and then fail every track and consent
  call; it now raises.
- **Consent is sent while opted out** (INT-7437, ruling D-5). After `opt_out()`
  consent records were dropped silently, so a person who had opted out could not
  withdraw consent. Grant and revoke are now sent regardless of opt-out, as the
  client SDKs do; tracking writes stay suppressed.
- **A flag's detail reason no longer reads `reason` off the choose response**
  (INT-7457). choose-api never sends one; the reason is the fixed `UNANSWERED`,
  as intempt-php already reports. No public effect.

### Fixed

- **Buffer drop diagnostics no longer raise `KeyError` from a stdlib logger**
  (INT-7440). They passed `extra={"name": ...}`, a reserved `LogRecord` key, so
  with ERROR enabled (the default) `track()` on a stopped buffer or full queue,
  and `flush()` on a single-event 413, raised. The key is now `event_name`.

## 2.0.0 — 2026-09-03

### Removed

- **`alias()` — breaking.** Linking two user identities is the platform's job,
  not the caller's. Ingestion already converges two user ids that ever share an
  identifier — device, email, phone — onto one root, with nobody declaring
  anything. `alias()` only reached the case of two ids that never co-occur,
  which is an id-scheme migration and belongs in a server-side backfill. A
  wrong call permanently fused two real people and there is no unmerge.
  `identify()` is unchanged and remains the stitch trigger.

## 1.1.0 — 2026-08-31

Flags, experiments and personalizations become readable from the server. Additive:
nothing in 1.0.0 changed behaviour, and no existing method, argument or export was
touched, so upgrading from 1.0.0 cannot change what an existing integration does.

### Added

- `variation`, `bool_variation`, `string_variation`, `number_variation` and
  `json_variation` read one key; `all_flags` reads every key assigned to a person
  in one call. `wait_for_initialization` is present and inert, because evaluation
  here is remote and there is no local store to wait for.
- `FlagContext(user_id=…, profile_id=…, session_id=…)` says who is being
  evaluated. `session_id` is what makes a key whose display is `once` or
  `once_per_visit` readable more than once; without one the platform stores a
  single shared placeholder session and the second read returns your default.
- `default_value` is required on every read, and is what you receive on a network
  failure, a timeout, an unknown key or a malformed response. A service problem
  never raises out of a flag read; a caller mistake — an unusable context, or a
  key outside `[a-zA-Z0-9_-]` that the platform answers with a 400 — raises
  immediately rather than resolving to your default forever.

### Not exposed

- **`variation_detail`.** It would carry a `reason`, and the platform does not
  send one, so it could not tell a deliberate off state from a request that was
  never answered. `FlagDetail` and `FlagReason` stay internal for the same reason.
- **Local evaluation.** No rule engine, no flag store to poll, and no bucket
  arithmetic — which side derives a bucket is a correctness question rather than a
  performance one, and CI fails the build on a hashing primitive in `src`.

### Corrects 1.0.0

- 1.0.0 listed **experiments and personalizations** under *Deliberately absent*, on
  the reasoning that they resolve a web experience against a page. That holds for
  the `web` channel and not for the `api` one: a server SDK receives a value and
  branches on it in code. The 1.0.0 entry below is left as written — it was true of
  1.0.0 — and this is the correction.

## 1.0.0 — 2026-08-16

First release. Server-side SDK, Apache 2.0, derived from mixpanel-python; see
[NOTICE](./NOTICE) for what was taken and what changed.

### The surface

`track`, `track_batch`, `identify`, `group`, `alias`, `consent.grant/revoke`,
`ecommerce.product_viewed/added_to_cart/ordered`, `recommend`,
`opt_in`/`opt_out`/`is_opted_in`, `flush`, `close`, `set_config`, `config`,
`buffered`.

Identical to `intempt-node` and `intempt-php` allowing for language idiom, so a
customer switching languages gets the same delivery semantics for the same call.
The shared contract is in [ARCHITECTURE.md](./ARCHITECTURE.md).

### Deliberately absent

- **Experiments and personalizations.** They resolve a web experience against a
  page, and a server has no page. Browser SDK territory.
- **`profile_id` and `master_id`.** The only identifiers are `user_id` and
  `account_id`, both values the caller already owns.
- **Console and configuration operations.** Journeys, dashboards, segments and
  brand belong to the CLI and MCP server.

### Delivery guarantees

- Every method raises on failure. Nothing is swallowed.
- Retry policy: 413 halves the batch width and recovers by doubling after ten
  full-width successes; 429 honours `Retry-After`; 5xx/408/timeout back off
  exponentially, floored at 100ms and capped at 10 minutes; other 4xx drop the
  batch; five consecutive failures stop batching and report what is stranded.
- `close()` is bounded at 30 seconds and says how many events it abandoned.
  `flush()` is unbounded.
- Opt-out is enforced in the send path, so events buffered before `opt_out()`
  are discarded rather than transmitted by a later flush.
- A platform id never goes through `int()`. A 19-digit snowflake exceeds float
  precision and a numeric round trip addresses a different source.
- Consent timestamps are epoch **seconds**; `/track` is milliseconds.
- Delivery is at-least-once. Ingestion has no idempotency key, so a retry after
  a lost response duplicates rows.
