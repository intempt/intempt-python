# Conventions

**The cross-SDK surface is not decided here.** Every Intempt SDK conforms to
`intempt-swift/docs/SDK-API-CONTRACT.md`, which is the single authority on method names, argument
order, defaults and what is deliberately withheld. This file covers what is specific to Python and
to this repo. Where the two disagree, the contract wins and this file is the bug.

## The rules that come from the contract

- **A flag is read by key; experiments and personalizations by `choose()`** (D13, D20). `variation`
  and friends read only flags, from the flag routes (`/flags/evaluate`, `/flags/all`,
  `/flags/expose`, `/flags/stream`); `choose()` is the one call for `/optimization/choose-api`. A
  flag read never falls back to choose-api: once audience-service stops serving flags there, such a
  fallback would only ever return defaults while looking like it worked.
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
  `Identification` and answer 400 unless it names a visitor: a non-blank `user_id`, or a non-blank
  `profile_id` with a configured `source_id`. Otherwise `TARGETING_KEY_MISSING`.
- **The key must match `^[a-zA-Z0-9_-]+$`** (`fullmatch`: `$` alone also matches before a trailing
  newline). Otherwise `FLAG_NOT_FOUND`, as the server answers an unknown key.
- **`device` is sent on every request and is load-bearing.** A null device becomes the SQL
  predicate `"0"` server-side, which is false for every row, so omitting it returns nothing rather
  than an error. `tests/test_flags.py` asserts it goes over the wire.

`session_id` is never an identifier. On a flag read it is recorded on the exposure; on `choose()`
it also gates a `once` / `once_per_visit` experience, so without one the second read of such an
experience returns nothing.

## Cache, stream and fork (F15)

One `/flags/stream` connection and one cache per process. While the stream is connected, an answer
younger than 60 s is served without asking, because a `flags_changed` event drops the named keys at
once; without a stream every read asks. A read that fails for a reason that may recover (timeout,
network, 408, 429, 5xx, unparseable) serves the last-known value for up to 24 h with reason
`cached`; a 404 forgets it. At most 10,000 entries, oldest dropped. Flag and choose reads use
`flag_timeout` (2 s), tracking keeps `timeout` (10 s), and a flag read waits for a request slot no
longer than its own timeout.

A pre-fork server copies the parent's stream state into each worker but not its reader thread, so
`Intempt.postfork()` starts the flag state and the connection pool over; it also runs by itself
after `os.fork()` on POSIX. It also starts the event buffer over, empty, with a new timer: events
queued before the fork are the parent's to send, so a child that kept them would send them twice.

## Credentials

**What this SDK does, which is the only part settled here.** One `api_key` in `<prefix>.<secret>`
form serves ingest and evaluation alike, sent as HTTP **Basic** — not Bearer — on every request
including the flag routes and `POST /optimization/choose-api`. Never log the credential and never put it in a URL.

**What is NOT settled: whether evaluation should require a credential distinct from the ingest
one.** An earlier draft of this file asserted that the endpoint takes a *server* credential and
refuses a public key. That assertion is withdrawn: it was never verified against the service, and
it contradicted this SDK's own transport, which accepts a key its error text calls public and then
sends it to that endpoint. If it had been true, the flag surface could not work at all.

The question behind it is real — the evaluation response describes how every experience in the
project targets, which is not obviously public — but it is a **product decision about the
credential model, and it is unruled**. It is not settleable inside an SDK repo, and this file must
not settle it by describing a rule nobody made. **Owner: Sid.** Until it is ruled, treat the
paragraph above as the contract and do not re-add a claim about what the endpoint refuses without
a reading of the service's security configuration to cite.

## Python specifics

- **Naming follows the language, not the contract's spelling.** The contract's `allFlags` is
  `all_flags` here, `variationDetail` is `variation_detail` (public since INT-7454),
  `onFlagError` is `on_flag_error`, `onDeliveryFailure` is `on_delivery_failure` and
  `disableExposure` is `disable_exposure`; the shape is identical, the case is not. A contract
  `shutdown()` is `close()` here, the name this SDK already had.
- **The mutation threshold is 70, not 85.** That is a measured decision, not an oversight: mutmut's
  operator set produces a materially different denominator from Stryker's and Infection's, and 70 here
  was the level at which surviving mutants were genuinely equivalent rather than untested. Raising it
  to match the others without re-measuring would be cargo-culting a number across tools.
