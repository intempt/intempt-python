"""The public client.

Copyright 2026 Intempt Technologies
Licensed under the Apache License, Version 2.0.
"""

from __future__ import annotations

import datetime as _dt
import os
import time
import uuid
import weakref
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, cast

from ._buffer import Buffer
from ._choose import Choice, Choose, ChooseContext
from ._config import ResolvedConfig, merge_config, resolve_config
from ._delivery import DeliveryFailure, FlushResult, deliver, event_ids
from ._errors import IntemptConfigError
from ._flags import FlagContext, FlagDetail, FlagMap, Flags
from ._transport import Transport
from ._util import chunk, compact, ensure_timestamp, non_blank, require_identifier

#: Reserved event name the platform interprets as an identity write.
IDENTIFY_EVENT = "Identify"

#: Reserved names the platform recognises for commerce reporting. The only
#: reason this namespace exists is to encode them so callers cannot typo them.
COMMERCE_EVENTS = {
    "product_viewed": "Product viewed",
    "added_to_cart": "Added to cart",
    "ordered": "Product ordered",
}

_RESERVED = {IDENTIFY_EVENT.lower()}


class Consent:
    """Consent records. Timestamps here are epoch **seconds**, not milliseconds."""

    def __init__(self, client: Intempt) -> None:
        self._client = client

    def grant(self, **options: Any) -> bool:
        """True when the server accepted the record. A failure is reported, not raised."""
        return self._record("accept", options)

    def revoke(self, **options: Any) -> bool:
        """True when the server accepted the record. A failure is reported, not raised."""
        return self._record("reject", options)

    def _record(self, action: str, options: Mapping[str, Any]) -> bool:
        name = "consent.grant" if action == "accept" else "consent.revoke"
        user_id = options.get("user_id")
        profile_id = options.get("profile_id")
        if not _present(user_id) and not _present(profile_id):
            raise IntemptConfigError(f"{name}: user_id must be a non-empty string")

        # Deliberately NOT gated on opt-out (ruling D-5, INT-7437): a withdrawal must reach the
        # server precisely when the person has opted out. intempt-js consent() does the same.
        self._client._assert_open()

        config = self._client._config
        if profile_id and not config.source_id:
            raise IntemptConfigError(
                "consent: source_id must be configured to record consent by profile_id; "
                "pass user_id instead, or set source_id on the client"
            )

        raw = options.get("timestamp")
        millis = ensure_timestamp(raw) if raw is not None else _now_ms()
        body = compact(
            {
                "action": action,
                # Seconds, not milliseconds. The consent endpoint compares
                # timestamp * 1000 against millisecond bounds, so sending
                # milliseconds here puts the value far past 2040, where the
                # server silently replaces it with its own clock.
                "timestamp": millis // 1000,
                "userId": user_id,
                "profileId": profile_id,
                "category": options.get("category"),
                "validUntil": options.get("valid_until", "unlimited"),
                "email": options.get("email"),
                "message": options.get("message"),
                "reason": options.get("reason"),
                "method": options.get("method"),
                "deviceInfo": options.get("device_info"),
                "source": "Python tracker",
                # str(), never int(): a 19-digit snowflake loses precision.
                "sourceId": str(config.source_id) if profile_id and config.source_id else None,
            }
        )
        path = config.project_path("/consents/data")
        transport = self._client._transport

        def send() -> None:
            # Returns nothing on purpose: deliver() reads a False return as a deliberate
            # discard, and a 2xx body of `false` must not turn an accepted record into a
            # silent failure (R2).
            transport.post(path, body)

        return self._client._deliver_now(send, 1, (), label=name)


class Ecommerce:
    """Commerce events, with the reserved names filled in."""

    def __init__(self, client: Intempt) -> None:
        self._client = client

    def product_viewed(self, *, product_id: str, **ids: Any) -> bool:
        non_blank(product_id, "product_viewed", "product_id")
        require_identifier(ids, "product_viewed")
        return self._client._track_lines(
            COMMERCE_EVENTS["product_viewed"], ids, [{"productId": product_id}]
        )

    def added_to_cart(self, *, product_id: str, quantity: int, **ids: Any) -> bool:
        non_blank(product_id, "added_to_cart", "product_id")
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise IntemptConfigError("added_to_cart: quantity must be a positive integer")
        require_identifier(ids, "added_to_cart")
        return self._client._track_lines(
            COMMERCE_EVENTS["added_to_cart"],
            ids,
            [{"productId": product_id, "quantity": quantity}],
        )

    def ordered(self, *, products: Sequence[Mapping[str, Any]], **ids: Any) -> bool:
        if not isinstance(products, Sequence) or isinstance(products, (str, bytes)) or not products:
            raise IntemptConfigError("ordered: products must be a non-empty sequence")
        lines = []
        for index, product in enumerate(products):
            product_id = product.get("product_id") if isinstance(product, Mapping) else None
            non_blank(product_id, f"ordered: products[{index}]", "product_id")
            quantity = product.get("quantity")
            if quantity is not None and (
                not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0
            ):
                raise IntemptConfigError(
                    f"ordered: products[{index}].quantity must be a positive integer"
                )
            lines.append(compact({"productId": product_id, "quantity": quantity}))
        require_identifier(ids, "ordered")
        return self._client._track_lines(COMMERCE_EVENTS["ordered"], ids, lines)


class Intempt:
    """Server-side Intempt client. Data in, decisions out.

    Stateless by design: one instance is safe to share across threads and
    requests for every user, because every call carries its own identifier.
    """

    def __init__(self, **options: Any) -> None:
        self._config = resolve_config(**options)
        self._transport = Transport(self._config, self._config.credentials)
        self._opted_in = True
        self._closed = False
        #: Injectable so a test can assert the resend wait without taking it.
        self._sleep = time.sleep
        self._flags = Flags(self._transport, lambda: self._config)
        self._chooser = Choose(self._transport, lambda: self._config)

        self._buffer: Buffer | None = None
        if self._config.batch is not None:
            self._buffer = Buffer(
                options=self._config.batch,
                max_request_events=self._config.max_request_events,
                logger=self._config.logger,
                send=self._send,
                report=self._report_delivery_failure,
            )

        if hasattr(os, "register_at_fork"):
            # A weak reference: the hook outlives the client, and must not keep it alive. Registered
            # last, because postfork() reads every part above.
            ref = weakref.ref(self)
            os.register_at_fork(after_in_child=lambda: _postfork(ref))

        self.consent = Consent(self)
        self.ecommerce = Ecommerce(self)

    # -- data in ----------------------------------------------------------

    def track(self, event: str, **options: Any) -> bool:
        """Queue (batch mode) or send (direct mode) one event.

        Returns whether it was accepted: queued, or delivered when batching is off. A delivery
        problem never raises (INT-7444); it reaches ``on_delivery_failure``. A bad argument or a
        closed client still raises, because those are programming errors.
        """
        self._assert_event_name(event, "track")
        require_identifier(options, "track")
        return self._submit([self._build_event(event, options)])

    def track_batch(self, events: Sequence[Mapping[str, Any]]) -> bool:
        """Send many events, chunked so one oversized call is not one oversized request.

        True when every event was accepted; see :meth:`track`.
        """
        if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
            raise IntemptConfigError("track_batch: events must be a sequence")
        if not events:
            return True

        wire = []
        for index, item in enumerate(events):
            if not isinstance(item, Mapping):
                raise IntemptConfigError(f"track_batch[{index}]: each event must be a mapping")
            name = self._assert_event_name(item.get("event"), f"track_batch[{index}]")
            require_identifier(item, f"track_batch[{index}]")
            rest = {k: v for k, v in item.items() if k != "event"}
            wire.append(self._build_event(name, rest))

        if self._buffer is not None or not self.is_opted_in():
            return self._submit(wire)

        groups = chunk(wire, self._config.max_request_events)
        if self._config.max_concurrent_requests <= 1:
            return all([self._send_now(group) for group in groups])

        workers = min(self._config.max_concurrent_requests, len(groups))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(self._send_now, groups))
        return all(results)

    def identify(self, **options: Any) -> bool:
        require_identifier(options, "identify")
        event = options.pop("event", None)
        traits = options.pop("traits", None)
        return self._submit(
            [
                self._build_event(
                    self._reserved_name(event, "identify"),
                    {**options, "user_attributes": traits},
                )
            ]
        )

    def group(self, *, account_id: str, **options: Any) -> bool:
        non_blank(account_id, "group", "account_id")
        event = options.pop("event", None)
        attributes = options.pop("attributes", None)
        return self._submit(
            [
                self._build_event(
                    self._reserved_name(event, "group"),
                    {**options, "account_id": account_id, "account_attributes": attributes},
                )
            ]
        )

    # -- decisions out ----------------------------------------------------

    def recommend(
        self,
        *,
        feed_id: str,
        fields: Sequence[str],
        user_id: str | None = None,
        account_id: str | None = None,
        limit: int | None = None,
        product_id: str | None = None,
    ) -> Any:
        """Product recommendations from a feed. Experiments and personalizations are
        :meth:`choose`."""
        self._assert_open()
        non_blank(feed_id, "recommend", "feed_id")
        if not isinstance(fields, Sequence) or isinstance(fields, (str, bytes)) or not fields:
            raise IntemptConfigError("recommend: fields must be a non-empty sequence")
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
        ):
            raise IntemptConfigError("recommend: limit must be a positive integer")

        # The feeds API resolves a single {id, type} entity, so exactly one.
        if _present(user_id) and _present(account_id):
            raise IntemptConfigError(
                "recommend: pass user_id or account_id, not both — the feeds API "
                "resolves a single entity"
            )
        if _present(user_id):
            identity = {"id": user_id, "type": "user"}
        elif _present(account_id):
            identity = {"id": account_id, "type": "account"}
        else:
            raise IntemptConfigError("recommend: one of user_id or account_id is required")

        body = compact(
            {
                **identity,
                "fields": list(fields),
                "limit": limit,
                "productId": product_id,
                "sourceId": str(self._config.source_id) if self._config.source_id else None,
            }
        )
        return self._transport.post(self._config.project_path(f"/feeds/{feed_id}/data"), body)

    # -- experiments and personalizations ----------------------------------

    def choose(
        self,
        context: ChooseContext | FlagContext,
        *,
        names: Sequence[str] | None = None,
        groups: Sequence[str] | None = None,
        disable_exposure: bool = False,
    ) -> list[Choice]:
        """The experiments and personalizations served to this person (D13).

        Reads ``/optimization/choose-api``; flags are read with :meth:`variation`. Pass ``names``
        or ``groups``: with neither, every API-channel experience the person is eligible for is
        evaluated and exposed. Returns ``[]`` when the service cannot answer; raises only for a
        closed client, a context with no usable identity or a malformed name.
        """
        self._assert_open()
        return self._chooser.choose(
            context, names=names, groups=groups, disable_exposure=disable_exposure
        )

    # -- flags ------------------------------------------------------------

    def variation(
        self, key: str, context: FlagContext, default_value: Any, *, disable_exposure: bool = False
    ) -> Any:
        """The value of flag ``key`` for this person, or ``default_value``.

        Reads ``/flags/evaluate``, which records the exposure; ``disable_exposure=True`` reads
        ``/flags/all`` for this one key instead, which records nothing (a pre-render or prefetch).
        Never raises except on a closed client (S11).
        """
        return self.variation_detail(
            key, context, default_value, disable_exposure=disable_exposure
        ).value

    def variation_detail(
        self, key: str, context: FlagContext, default_value: Any, *, disable_exposure: bool = False
    ) -> FlagDetail:
        """The value plus why (INT-7454, F6): the server's reason and answer fields, or
        ``reason="error"`` with an ``error_code`` when ``default_value`` came back for a known
        cause, or ``reason="cached"`` when a failed read served the last-known value."""
        self._assert_open()
        return self._flags.detail(key, context, default_value, disable_exposure=disable_exposure)

    def all_flags(self, context: FlagContext) -> FlagMap:
        """Every flag returned for this person, in one call to ``/flags/all``.

        The call records nothing; reading a served key from the map records its exposure once
        (see :class:`FlagMap`), so a page that prefetches twelve flags and shows one exposes one.
        """
        self._assert_open()
        return self._flags.all(context)

    # A typed read is ``variation`` with a typed default: the default's type is the expected type,
    # so a wrong-typed value comes back as the default and is never coerced (bool("false") is
    # True). The casts carry that guarantee to mypy; they convert nothing.

    def bool_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: bool,
        *,
        disable_exposure: bool = False,
    ) -> bool:
        return cast(
            bool, self.variation(key, context, default_value, disable_exposure=disable_exposure)
        )

    def string_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: str,
        *,
        disable_exposure: bool = False,
    ) -> str:
        return cast(
            str, self.variation(key, context, default_value, disable_exposure=disable_exposure)
        )

    def number_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: float,
        *,
        disable_exposure: bool = False,
    ) -> float:
        return cast(
            float, self.variation(key, context, default_value, disable_exposure=disable_exposure)
        )

    def json_variation(
        self,
        key: str,
        context: FlagContext,
        default_value: Any,
        *,
        disable_exposure: bool = False,
    ) -> Any:
        """Any JSON value, arrays and scalars included (F30 #4)."""
        return self.variation(key, context, default_value, disable_exposure=disable_exposure)

    def wait_for_initialization(self, timeout_ms: int | None = None) -> None:
        """Returns immediately. ``timeout_ms`` is ACCEPTED AND IGNORED.

        Present so the cross-SDK surface is the same everywhere. Evaluation here is remote: a read
        asks the server unless the flag stream vouches for a recent answer, so there is no local
        store to wait for and nothing a timeout could bound.
        """
        self._assert_open()
        del timeout_ms

    def postfork(self) -> None:
        """Call in each worker after a pre-fork server forks it (gunicorn ``post_fork``, uWSGI
        ``@postfork``), as LaunchDarkly Python 9.11+ asks.

        F15 is one flag stream and cache per process. A forked child inherits the parent's stream
        state but not its reader thread, so it would trust cached answers no stream can drop any
        more, and it shares the parent's pooled sockets. This starts both over; the child's stream
        opens on its next flag read. On POSIX it also runs by itself after ``os.fork()``, so
        calling it again is harmless. The event buffer starts empty: events queued before the fork
        are the parent's to send.
        """
        self._transport.postfork()
        self._flags.postfork()
        if self._buffer is not None:
            self._buffer.postfork()

    # -- privacy ----------------------------------------------------------

    def opt_in(self) -> None:
        self._opted_in = True

    def opt_out(self) -> None:
        """Suppress all outbound tracking writes: track, batch and commerce.

        Consent is still sent, so a withdrawal reaches the server (ruling D-5).

        ``recommend()`` is unaffected — it sends an identifier the caller already
        holds and returns a decision rather than storing anything.
        """
        self._opted_in = False

    def is_opted_in(self) -> bool:
        return self._opted_in and not self._closed

    def has_opted_out(self) -> bool:
        return not self.is_opted_in()

    # -- config -----------------------------------------------------------

    def set_config(self, **patch: Any) -> None:
        self._config = merge_config(self._config, patch)
        self._transport.set_config(self._config)

    @property
    def config(self) -> ResolvedConfig:
        """A frozen snapshot. Mutating it cannot change the client."""
        return self._config

    @property
    def buffered(self) -> int:
        return self._buffer.size if self._buffer else 0

    # -- lifecycle --------------------------------------------------------

    def flush(self) -> FlushResult:
        """Drain the buffer and say how many events were sent and how many were given up on.

        Never raises for a delivery problem. Zeroes when batching is off.
        """
        if self._buffer is not None:
            return self._buffer.flush()
        return FlushResult()

    def close(self) -> FlushResult:
        """Flush within the close budget, then release the connection. Unusable after.

        This SDK's ``shutdown()``: anything still queued when the budget runs out counts as
        failed and is reported as ``dropped``.
        """
        if self._closed:
            return FlushResult()
        result = self._buffer.close() if self._buffer is not None else FlushResult()
        self._closed = True
        self._flags.close()
        self._transport.close()
        return result

    def __enter__(self) -> Intempt:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- internals --------------------------------------------------------

    def _assert_open(self) -> None:
        if self._closed:
            raise IntemptConfigError(
                "Intempt client is closed. Calls after close() are not sent; create a new client."
            )

    def _assert_event_name(self, event: Any, method: str) -> str:
        """Validate and return the name.

        Returns rather than asserting so the caller gets a narrowed `str`. A
        validator that only raises leaves `Any | None` flowing into a `str`
        parameter, which type checking catches and readers do not.
        """
        if not isinstance(event, str) or not event.strip():
            raise IntemptConfigError(f"{method}: event name is required")
        if event.strip().lower() in _RESERVED:
            raise IntemptConfigError(f'{method}: "{event}" is reserved; use identify() or group()')
        return event

    @staticmethod
    def _reserved_name(event: Any, method: str) -> str:
        if event is None:
            return IDENTIFY_EVENT
        return non_blank(event, method, "event")

    def _track_path(self) -> str:
        source_id = self._config.source_id
        if source_id:
            from urllib.parse import quote

            return self._config.project_path(f"/sources/{quote(str(source_id), safe='')}/track")
        return self._config.project_path("/track")

    def _build_event(self, name: str, options: Mapping[str, Any]) -> dict[str, Any]:
        raw = options.get("timestamp")
        item = compact(
            {
                "eventId": str(uuid.uuid4()),
                "timestamp": ensure_timestamp(raw) if raw is not None else _now_ms(),
                "profileId": options.get("profile_id"),
                "userId": options.get("user_id"),
                "accountId": options.get("account_id"),
                "data": options.get("properties"),
                "userAttributes": options.get("user_attributes"),
                "accountAttributes": options.get("account_attributes"),
            }
        )
        return {"name": name, "payload": [item]}

    def _track_lines(
        self, name: str, ids: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]
    ) -> bool:
        """One event carrying several payload items, one per line.

        Each line gets its own eventId (INT-5415): with a shared id the server
        kept only one line of a multi-product order.
        """
        raw = ids.get("timestamp")
        millis = ensure_timestamp(raw) if raw is not None else _now_ms()
        payload = [
            compact(
                {
                    "eventId": str(uuid.uuid4()),
                    "timestamp": millis,
                    "profileId": ids.get("profile_id"),
                    "userId": ids.get("user_id"),
                    "accountId": ids.get("account_id"),
                    "data": dict(line),
                }
            )
            for line in lines
        ]
        return self._submit([{"name": name, "payload": payload}])

    def _submit(self, events: list[dict[str, Any]]) -> bool:
        # A closed client raises; an opted-out client returns False. Silently
        # discarding a write after close is how events get lost without anyone
        # being told.
        self._assert_open()
        if not self.is_opted_in() or not events:
            return False
        if self._buffer is not None:
            return all([self._buffer.enqueue(event) for event in events])
        return self._send_now(events)

    def _send_now(self, events: list[dict[str, Any]]) -> bool:
        return self._deliver_now(lambda: self._send(events), len(events), event_ids(events))

    def _deliver_now(
        self, send: Any, count: int, ids: tuple[str, ...], *, label: str = "send"
    ) -> bool:
        """Direct mode: the same send table as the buffer, with no queue to keep a batch in."""
        outcome, failure = deliver(send, count=count, ids=ids, sleep=self._sleep)
        if failure is not None and outcome != "sent":
            if outcome == "kept":
                failure = DeliveryFailure(
                    kind="dropped",
                    event_count=failure.event_count,
                    event_ids=failure.event_ids,
                    terminal=True,
                )
            self._config.logger.error(
                "[intempt] %s failed; %d event(s) dropped",
                label,
                count,
                extra={"status": failure.status, "kind": failure.kind},
            )
            self._report_delivery_failure(failure)
        return outcome == "sent"

    def _report_delivery_failure(self, failure: DeliveryFailure) -> None:
        listener = self._config.on_delivery_failure
        if listener is None:
            return
        try:
            listener(failure)
        except Exception:
            self._config.logger.error("[intempt] on_delivery_failure raised", exc_info=True)

    def _send(self, events: list[dict[str, Any]]) -> bool:
        """Post one request. Also the buffer's send callback.

        The opt-out gate is repeated here because the buffer calls this directly.
        Without it, events captured before opt_out() are still transmitted by a
        later flush(), close() or the exit hook.
        """
        if not self.is_opted_in():
            self._config.logger.warning(
                "[intempt] opted out; discarding %d buffered event(s) rather than sending",
                len(events),
            )
            return False
        self._transport.post(self._track_path(), {"track": events})
        return True


def _present(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _postfork(ref: weakref.ReferenceType[Intempt]) -> None:
    client = ref()
    if client is not None:
        client.postfork()


def _now_ms() -> int:
    return int(_dt.datetime.now(_dt.timezone.utc).timestamp() * 1000)
