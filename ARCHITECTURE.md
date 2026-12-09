# Server SDK architecture

One contract, three implementations: `intempt-node`, `intempt-python`, `intempt-php`.

This file is the same in all three repos. Change it in one, change it in all, or the
SDKs drift and a customer switching languages gets different delivery semantics for
the same call.

## Where this came from

The shape is derived from [mixpanel-node] / [mixpanel-python] / [mixpanel-php]: the
consumer/buffer split, the chunking, the keep-alive connection reuse and the bounded
concurrency are theirs. Both projects are Apache 2.0 and this one retains their
notices; see `NOTICE`.

What is **not** inherited is the delivery guarantees. mixpanel-node has no request
timeout, no retry, and discards errors when no callback is passed
(`lib/mixpanel-node.js:80`, `callback = callback || function () {}`). mixpanel-python
is stronger — it has real backoff — but its retry policy is still not ours. Every
guarantee below was added deliberately.

[mixpanel-node]: https://github.com/mixpanel/mixpanel-node
[mixpanel-python]: https://github.com/mixpanel/mixpanel-python
[mixpanel-php]: https://github.com/mixpanel/mixpanel-php

## The surface

Identical across all three, allowing for language idiom (`snake_case` in Python,
`camelCase` in Node/PHP).

| call | endpoint |
| ---- | -------- |
| `track(event, options)` | `POST /v1/track` |
| `track_batch(events)` | same, chunked at `max_request_events` |
| `identify(options)` | same, reserved event `Identify` |
| `group(options)` | same, reserved event `Identify` |
| `consent.grant(options)` / `consent.revoke(options)` | `POST /v1/consents/data` |
| `ecommerce.product_viewed / added_to_cart / ordered` | `POST /v1/track` |
| `recommend(options)` | `POST /v1/feeds/{feedId}/data` (feed id URL-encoded) |
| `choose(context, names=, groups=)` | `POST /v1/choose`, always `exposure: false`; exposure queued when a choice's `body` is read |
| `variation` / `variation_detail` / typed `*_variation` | `POST /v1/choose` with `names: [key]`; value read from the answer's `flags` map; exposure queued on read |
| `all_flags(context)` | `POST /v1/choose` with no `names`; first read of a served key queues its exposure |
| exposures (choices and flags) | batched `POST /v1/expose`, at most 100 items per request, 1 s timer, flushed by `flush()` / `close()` |
| `postfork()` | — |
| `opt_in()` / `opt_out()` / `is_opted_in()` / `has_opted_out()` | — |
| `flush()` / `close()` | — |
| `set_config(patch)` / `config` / `buffered` | — |

Every request carries `Authorization: Source <token>` and no org, project or `sourceId`: the
gateway resolves them from the token (contracts.md C-7.2b). `path`, if set, prefixes `/v1`.
The choose answer's `flags` shape is unverified until audience-service builds it.

### Deliberately absent

- **Web experiences that modify a page.** A server has no page; these belong to the
  browser SDK. API-channel experiments and personalizations are `choose()`.
- **`profile_id` and `master_id`.** `profile_id` is the anonymous id the browser SDK
  mints on the device; a server that invents one creates an orphan profile that never
  stitches to a real visitor. `master_id` is assigned internally after identity
  resolution, cannot be read from here, and breaks the moment two profiles merge.
  The only identifiers are `user_id` and `account_id`, both values the caller owns.
- **Console and configuration operations.** Journeys, dashboards, segments and brand
  belong to the CLI and MCP server, not to a data-plane SDK.

## Delivery guarantees

### Failed sends are reported, not raised (INT-7444)

A write never raises for a delivery problem, in batch or direct mode: it returns
whether the event was accepted, and the `on_delivery_failure` listener hears each
batch's final outcome once. `flush()`/`close()` return `FlushResult(sent, failed)`.
Bad arguments and a closed client still raise. Ruling: CONTRACT-R2 S2, the same in
every Intempt SDK.

### Send policy (INT-7436)

One table in `_delivery.py` for batch mode, direct mode and consent:

| response | behaviour |
| -------- | --------- |
| 2xx | sent |
| 503, 429 | resend once after `Retry-After` clamped to 1–60 s (1 s when absent); a wait over 5 s drops instead of sleeping |
| any other status (400, 401–404, 408, 413, 500, 502, 504, …) | drop and report |
| timeout or broken connection after the request was written | drop and report; the server may already have it |
| never reached the server (DNS, refused, connect timeout) | batch mode keeps the batch until the next timed flush (`flush_ms`) or an explicit `flush()`, and reaching `size` meanwhile sends nothing; direct mode drops and reports |
| a pooled keep-alive socket the server already closed | reconnect once at once and send on the fresh socket |

At `max_queue` the oldest queued event that no send is carrying is dropped and reported
`dropped`, and the new event is queued.

The earlier backoff, circuit breaker and 413 halving were removed by ruling
(R-retry, CONTRACT-R2 S1): every one of them resent requests the server had answered.

### Timestamps

Client timestamps are honoured by the platform between 2010 and 2040. Below
`LOW_TIMESTAMP_LIMIT` the request is rejected; **above `UP_TIMESTAMP_LIMIT` the server
silently replaces the value with its own clock**. Send milliseconds. `/track` is
milliseconds, `/consents/data` is **seconds** — the consent path divides.

### Platform ids are strings, never numbers

A 19-digit snowflake exceeds every language's safe integer range.
`Number("1841710181319290880")` rounds to `1841710181319290900` and addresses a
different source. Never coerce an id numerically, in any language, at any layer.

### Delivery is at-least-once

Ingestion has no idempotency key. Inside one request, payload items that share an
`event_id` are stored as one row: measured 2026-11-16 (INT-5415, INT-5410), an order
with two lines and one shared id stored one row, and with an id per line it stored two.
So every payload item carries its own `event_id`. Whether a resend of a request that
already landed is collapsed is not measured, so the SDK assumes it is not. That is why
nothing that may have landed is resent.

### close() is bounded

`close()` drains for at most 30 seconds, then drops, reports and logs how many events
it abandoned. Unbounded, a shutdown hook blocks for minutes against a failing
endpoint. `flush()` is **not** bounded — a caller who is not shutting down has not
asked to give up.

Enforce the deadline in two places, because one leaks: before starting the one resend
wait and at the top of each drain iteration (sends that succeed but are slow never
reach the wait check).

### opt-out gates buffered events too

`opt_out()` discards the queue (SDK-API-CONTRACT optOut), so an `opt_in()` before the
next flush does not send events captured before the objection. It keeps a batch already
being sent, because the flush deletes that batch by position when the send returns; the
gate in the send path drops it instead.

## Quality bar

Every implementation ships with:

| gate | threshold |
| ---- | --------- |
| unit tests, HTTP intercepted | full method surface |
| integration tests, real socket | framing, keep-alive, timeout, concurrency |
| statement coverage | 100% |
| mutation score | **≥ 85%, enforced in CI as its own job** |
| lint + format + type check | clean, tests included in the type check |
| contract test against production | every method, negative controls included |

Mutation testing is not optional decoration. On the Node SDK it found two defects that
100% statement coverage did not: a 413 that permanently halved throughput because the
recovery condition was unreachable, and four dead conditionals that could not fail.
It also found three assertions that were green and asserted nothing.

Read the mutation score from CI, never from a developer machine. A timed-out mutant is
scored as killed, so a loaded laptop inflates the number — 86.19% locally against
84.70% on CI for the same commit, with a gate at 85.

## Contract test inputs

Every id must be real. Ingestion returns **201 for unknown accounts and products**, so
a fabricated `product_id` is a green test that proves nothing. Any missing input makes
its step SKIP, never silently pass.

Read endpoints need a negative control. A missing feed and a real feed with no matches
both answer 200 with an empty array, so an empty result proves nothing on its own. A
bogus feed id answers 400, and that is what makes the 200 meaningful.
