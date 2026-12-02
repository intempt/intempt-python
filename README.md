# Intempt Python SDK

Server-side client for [Intempt](https://intempt.com). **Data in, decisions out.**

- **In** — events, identity, consent, commerce
- **Out** — recommendations from your feeds

This is a server library, not a browser one. It holds no per-user state: every call
takes its identifier explicitly, so one client instance is safe to share across
threads and requests for all users.

```bash
pip install intempt
```

Requires Python 3.9 or newer. No runtime dependencies.

## Quick start

```python
from intempt import Intempt

intempt = Intempt(
    org="my-org",
    project="my-project",
    api_key=os.environ["INTEMPT_API_KEY"],  # "<prefix>.<secret>"
    source_id="684508596718616576",
)

intempt.track("purchase", user_id="user@example.com", properties={"total": 99.99})

feed = intempt.recommend(
    user_id="user@example.com",
    feed_id="5292",
    fields=["id", "title"],
)
```

By default each call sends one request and returns when the server responds. Nothing
is buffered, so there is nothing to lose on exit — which makes this safe in Lambda and
other short-lived processes.

## API

| call | returns | endpoint |
| ---- | ------- | -------- |
| `Intempt(**config)` | client | — |
| `track(event, **options)` | `bool` | `POST …/track` |
| `track_batch(events)` | `bool` | `POST …/track`, chunked |
| `identify(**options)` | `bool` | `POST …/track` (reserved `Identify`) |
| `group(account_id=…, **options)` | `bool` | `POST …/track` (reserved `Identify`) |
| `consent.grant(**options)` | `bool` | `POST …/consents/data` |
| `consent.revoke(**options)` | `bool` | `POST …/consents/data` |
| `ecommerce.product_viewed(product_id=…, **ids)` | `bool` | `POST …/track` |
| `ecommerce.added_to_cart(product_id=…, quantity=…, **ids)` | `bool` | `POST …/track` |
| `ecommerce.ordered(products=[…], **ids)` | `bool` | `POST …/track` |
| `recommend(feed_id=…, fields=[…], **ids)` | `dict` | `POST …/feeds/{id}/data` |
| `opt_in()` / `opt_out()` / `is_opted_in()` / `has_opted_out()` | — | — |
| `flush()` / `close()` | `FlushResult(sent, failed)` | — |
| `set_config(**patch)` / `config` / `buffered` | — | — |

Writes (`track`, `track_batch`, `identify`, `group`, `consent.*`, `ecommerce.*`) return `bool`
— queued in batch mode, delivered in direct mode — and never raise for a delivery problem.
A failed send is reported once per batch to the `on_delivery_failure` callable you pass to
`Intempt(...)`, as a `DeliveryFailure(kind, event_count, event_ids, terminal, status,
retry_after)`. A bad argument or a closed client still raises `IntemptConfigError`, and
`recommend()` still raises `IntemptApiError`. The return values in the table above that say
`None` are `bool` for these write methods.

### Flags only

A backend that only checks flags can use `IntemptFlags`: `Intempt`'s flag methods (`variation`,
`variation_detail`, the typed variations, `all_flags`, `postfork`) on their own transport, with
no event buffer, no exit hook, and no import of the tracking code.

```python
from intempt import FlagContext, IntemptFlags

with IntemptFlags(
    org="my-org", project="my-project", api_key=os.environ["INTEMPT_API_KEY"]
) as flags:
    if flags.bool_variation("new_checkout", FlagContext(user_id="user@example.com"), False):
        ...
```

It takes the same options as `Intempt` except the tracking ones (`batch`,
`max_request_events`, `max_concurrent_requests`, `on_delivery_failure`), which it refuses. `close()` returns `None`.

## Identifiers

Every call takes at least one of two, and both are values you already own:

| | |
| --- | --- |
| `user_id` | your identifier for a person: an email, an internal user id |
| `account_id` | your identifier for a company or account |

That is the whole list. The platform resolves identity from `user_id` itself.

Two platform identifiers are deliberately **not** exposed:

- **`profile_id`** is the anonymous id the browser SDK mints and keeps on the device.
  A server that invents one creates an orphan profile that never stitches to a real
  visitor.
- **`master_id`** is assigned internally after identity resolution. There is no way to
  look one up from here, and a hardcoded one breaks the moment two profiles merge.

## Batching

Off by default. Turn it on for a long-lived process:

```python
from intempt import Intempt, BatchOptions

intempt = Intempt(
    org="my-org",
    project="my-project",
    api_key=key,
    batch=BatchOptions(size=50, flush_ms=5_000, max_queue=10_000),
)

intempt.track("page_view", user_id="u1")  # buffered
intempt.flush()  # send now
intempt.close()  # drain and release
```

`flush()` and `close()` are safe to call when batching is off; they return
`FlushResult(sent=0, failed=0)`. `close()` is this SDK's shutdown.

`close()` drains for at most 30 seconds, then drops what is left, counts it as
`failed`, reports it as `dropped` and logs how many events it gave up on. Without a ceiling a shutdown hook can block for minutes against a
failing endpoint. `flush()` is **not** bounded: a caller who is not shutting down has
not asked to give up.

### Send policy (INT-7436)

Each request is sent once, in batch and direct mode alike.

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

The buffer is in memory. A hard crash loses it.

**Ingestion has no idempotency key.** Payload items of one request that share an
`eventId` are stored as one row (measured, INT-5415), so each item gets its own id.
Whether a resend of a request that already landed is collapsed is not measured. That is why a request that may have landed (a timeout after the write) is
never resent: the SDK trades a possible loss, which it reports, for no duplicates.

## Timestamps

`timestamp` accepts a `datetime` or epoch milliseconds. A naive `datetime` is treated
as UTC, not local time.

A `datetime` or `date` inside `properties` or the attribute maps is sent as an ISO-8601
UTC string with milliseconds (`2026-01-01T09:30:05.123Z`), the same as the other SDKs.
Naive is UTC there too; a `date` is midnight UTC.

It **is** a backfill mechanism, between 2010 and 2040. The event store keeps your value
and records arrival separately, so the two never overwrite each other.

| your timestamp | what happens |
| -------------- | ------------ |
| before 2010-01-01 | request rejected with an error naming the threshold |
| 2010 to 2040 | stored as given |
| after 2040-01-18 | **silently replaced with the server's current time** |

A timestamp in seconds where milliseconds were meant lands in the far future, sails
past the upper bound, and is quietly rewritten to now — no error, and the event looks
like it just happened. The reverse mistake fails loudly.

## Opting out

```python
intempt.opt_out()  # suppresses track, batch and commerce; consent is still sent
intempt.opt_in()
```

`opt_out()` discards the events already buffered, so an `opt_in()` before the next flush
does not send them. The gate is also applied when events are sent, so a batch already
being sent at `opt_out()` is dropped too.

## Not in this SDK

Console and configuration operations — journeys, dashboards, segments, brand — belong
to the CLI and the MCP server, not to a data-plane SDK.

Web experiences that modify a page are absent: a server has no page. API-channel
experiments and personalizations are read with `choose()`, and flags with `variation()`.

## License

Apache 2.0. Contains code derived from
[mixpanel-python](https://github.com/mixpanel/mixpanel-python), also Apache 2.0; see
[NOTICE](./NOTICE) for what was taken and what was changed.
