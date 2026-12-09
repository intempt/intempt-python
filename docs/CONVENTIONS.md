# Conventions

**The cross-SDK surface is not decided here.** Every Intempt SDK conforms to
`intempt-swift/docs/SDK-API-CONTRACT.md`, which is the single authority on method names, argument
order, defaults and what is deliberately withheld. This file covers what is specific to Python and
to this repo. Where the two disagree, the contract wins and this file is the bug.

## The rules that come from the contract

- **A flag is read by key; experiments and personalizations by `choose()`** (D13, D20). `variation`
  and friends read flags and `choose()` reads experiences, both from `POST /v1/choose` (flags
  come from the answer's `flags` map by key, in one parse function). There is no `/flags/*` call,
  no stream and no handshake (plan.md Decisions 6 Dec 17-18).
- **`defaultValue` is REQUIRED, everywhere, and is never optional.** It is what a caller receives on
  a network failure, a timeout, an unknown key or a malformed response. A flag SDK that throws when
  the service is unreachable takes the application down with it, which is the opposite of what a
  kill switch is for.
- **A wrong-typed value falls back; it is never coerced** (F30). The default's type is the expected
  type, and the server's declared `valueType` decides when sent: a mismatch returns the default with
  `reason="error"`, `error_code="TYPE_MISMATCH"`. A `None` default expects nothing in particular.
- **`variation_detail` passes the server's answer through** (F6): `reason` (`targeted`,
  `not_targeted`, `not_in_rollout`, `off`, `killed`, `not_client_side`, or one added later),
  `variation_id`, `value_type`, `rule`, `variant`. `error` means the default came back for a known
  cause, with an OpenFeature `error_code`; `cached` means a failed read served the last-known value.
- **Evaluation is REMOTE only.** No local rule engine, no flag store to poll, and no hashing
  utility: the server buckets, so no second implementation can disagree with it. `check-no-local-bucketing.mjs`
  enforces this in CI and a new bucketing helper will fail the build.
- **No flag read raises; `choose()` raises only for a malformed call** (S11). A flag read with a bad
  key, an unusable context or a wrong type returns the default and logs one warning per key, so a
  typo stays visible without taking a request down. `choose()` raises `IntemptConfigError` for a
  context with no identity or a name the service would refuse, as intempt-node rejects. A closed
  client raises on both.

## What the flag path checks before it sends

Each check below returns the default instead of sending a request the service would refuse, because
a refused request is the caller's default, returned forever, indistinguishable from a flag
deliberately serving it. The warning, once per key, is what makes it findable.

- **The identity must be one the service can answer.** The flag routes take choose-api's
  `Identification` and answer 400 unless it names a visitor: a non-blank `user_id` (as intempt-node's).
  Otherwise `TARGETING_KEY_MISSING`. The gateway supplies the source, so no `sourceId` is sent.
- **The key must match `^[a-zA-Z0-9_-]+$`** (`fullmatch`: `$` alone also matches before a trailing
  newline). Otherwise `FLAG_NOT_FOUND`, as the server answers an unknown key.
- **`device` is sent on every request and is load-bearing.** A null device becomes the SQL
  predicate `"0"` server-side, which is false for every row, so omitting it returns nothing rather
  than an error. `tests/test_flags_choose.py` asserts it goes over the wire.

`session_id` is never an identifier. On a flag read it is recorded on the exposure; on `choose()`
it also gates a `once` / `once_per_visit` experience, so without one the second read of such an
experience returns nothing.

## Cache, exposure and fork (F15)

One cache per process, used only as the outage fallback: a read that fails for a reason that may
recover (timeout, network, 408, 429, 5xx, unparseable) serves the last-known value for up to 24 h
with reason `cached`; a missing key forgets it. At most 10,000 entries, oldest dropped. Flag and
choose reads use `flag_timeout` (2 s), tracking keeps `timeout` (10 s).

Exposure is sent when code reads a variant or flag value, never on fetch: one daemon thread posts
batches to `/v1/expose`, so a read never waits on the network. `flush()` and `close()` send what is
queued; nothing is queued after `close()`.

`Intempt.postfork()` starts the connection pool and the exposure queue over (queued items are the
parent's to send) and the event buffer with a new timer; it also runs by itself after `os.fork()`
on POSIX.

## Credentials

One credential: the 24-character short source token (lowercase Crockford base32, no dots), sent as
`Authorization: Source <token>` on every request (contracts.md C-7.2b). It is a backend-type
source's secret: never log it, never put it in a URL, never ship it in an app or a page. The wrong
channel is refused by the auth service (403). API keys, org, project and `source_id` are removed
(plan.md Decisions 6 Dec 7).
