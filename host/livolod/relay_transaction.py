"""Experimental two-relay output transaction for an isolated spare radio.

No HA, storage or scheduler dependencies. Only the transmitting adapter's
receive stream is eligible for confirmation. Sniffers provide independent
evidence of the path, never a substitute for a reply at the sender.
"""

import time

from .relay_frames import expected_two_forwards, two_relay_request
from .protocol import frame
from .relay import CONFIRMATION_WINDOWS, match_relay_confirmation
from .relay_trial import transmit_once


def routed_output(
    command,
    receive,
    *,
    devices,
    gateway,
    tag,
    target,
    relay,
    second_relay,
    mask,
    value,
    sequence,
    token,
    baseline,
    trailer,
    wait,
    clock=time.monotonic,
):
    """Attempt one explicit two-relay route and return the first matching report.

    @param command Exclusive single-attempt spare UART command callback.
    @param receive Iterator factory taking a monotonic deadline and yielding
        (arrival time, raw frame) pairs from that same adapter in arrival order.
    @param devices Registered peers indexed by wire-order ID.
    @param gateway Gateway wire-order ID.
    @param tag Network tag in hexadecimal.
    @param target Registered output device ID.
    @param relay Registered first relay ID.
    @param second_relay Registered final relay ID.
    @param mask One selected output bit.
    @param value Desired masked state.
    @param sequence Fresh MAC sequence octet.
    @param token Fresh nonzero application token, reserved by the caller.
    @param baseline Prior (state bits, counter, token) tuple, or None if unknown.
    @param trailer Three-byte phase estimate for the scheduled transmission.
    @param wait Callback to wait for the intended slot or reject a late send.
    @param clock Monotonic seconds in the receive callback's time domain.
    @return A single terminal result. No automatic retry or state publication.
    """
    request = _request(
        devices=devices,
        gateway=gateway,
        tag=tag,
        target=target,
        relay=relay,
        second_relay=second_relay,
        mask=mask,
        value=value,
        sequence=sequence,
        token=token,
        baseline=baseline,
        trailer=trailer,
    )
    sent_at = accepted_at = None

    def send(text):
        """Timestamp the sole SEND separately from setup and cleanup.

        @param text UART command from the guarded trial transport.
        """
        nonlocal sent_at, accepted_at
        if not text.startswith("SEND "):
            return command(text)
        if sent_at is not None:
            raise RuntimeError("Duplicate SEND")
        sent_at = clock()
        result = command(text)
        if result == "OK TX 0":
            accepted_at = clock()
        return result

    result = transmit_once(
        send,
        request,
        gateway=gateway,
        tag=tag,
        target=target,
        relay=relay,
        second_relay=second_relay,
        mask=mask,
        value=value,
        wait=wait,
    )
    evidence = dict(request=request.hex(), tx_result=result, confirmation=None)
    if accepted_at is None:
        return dict(evidence, status="busy" if result == "ERR TX 2" else "uncertain")
    deadline = sent_at + 4
    for arrival, raw in receive(deadline):
        if arrival > deadline:
            break
        if arrival <= accepted_at:
            continue
        confirmation = match_relay_confirmation(
            raw,
            request=request,
            gateway=gateway,
            tag=tag,
            devices=devices,
            baseline=baseline,
            tx_ok=True,
            sent_at=sent_at,
            received_at=arrival,
        )
        if confirmation is not None:
            evidence.update(
                confirmation=confirmation, elapsed_ms=(arrival - sent_at) * 1000
            )
            return dict(evidence, status="confirmed")
    return dict(evidence, status="unconfirmed")


def _request(
    *,
    devices,
    gateway,
    tag,
    target,
    relay,
    second_relay,
    mask,
    value,
    sequence,
    token,
    baseline,
    trailer,
):
    """Validate a complete route before touching the adapter.

    @param devices Registered peers indexed by wire-order ID.
    @param gateway Gateway wire-order ID.
    @param tag Network tag in hexadecimal.
    @param target Registered output device ID.
    @param relay Registered first relay ID.
    @param second_relay Registered final relay ID.
    @param mask One selected output bit.
    @param value Desired masked state.
    @param sequence Fresh MAC sequence octet.
    @param token Fresh nonzero application token, reserved by the caller.
    @param baseline Prior (state bits, counter, token) tuple, or None if unknown.
    @param trailer Three-byte phase estimate for the scheduled transmission.
    """
    for peer in (target, relay, second_relay):
        if peer not in devices or devices[peer].id != peer:
            raise ValueError("Unregistered route member")
    device = devices[target]
    if mask & ~device.mask or type(token) is not int or not 1 <= token <= 255:
        raise ValueError("Invalid output mask or token")
    if baseline is not None and (
        not isinstance(baseline, tuple)
        or len(baseline) != 3
        or any(type(v) is not int or not 0 <= v <= 255 for v in baseline)
        or baseline[0] & ~device.mask
        or baseline[2] == token
    ):
        raise ValueError("Invalid baseline or reused token")
    if (
        not isinstance(trailer, bytes)
        or len(trailer) != 3
        or trailer[2] >= 12
        or int.from_bytes(trailer[:2], "little") >= 65500
    ):
        raise ValueError("Invalid phase estimate")
    direct = frame(
        gateway,
        tag,
        target,
        device.suffix,
        sequence,
        2,
        bytes((1, 0, mask, value, 0, 0, 0, token)),
    )
    return two_relay_request(direct[:-3] + trailer, relay, second_relay)


def bounded_output(
    command,
    receive,
    *,
    devices,
    gateway,
    tag,
    target,
    routes,
    mask,
    value,
    sequence,
    token,
    baseline,
    anchor,
    fast_busy=False,
    adaptive=False,
    stagger_last=False,
    confirmation_seconds=4,
    return_relay=None,
    direct_broadcast=False,
    expected_firmware="0.12",
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Try up to three slots, optionally alternating two approved routes.

    @param command Exclusive single-submission UART callback for the spare.
    @param receive Sender-only iterator factory consuming timestamped frames
        through a monotonic deadline, including buffered UART reports.
        Preserve later arrivals for the next call and return on time even
        during silence. A read overrun can abort the next slot.
    @param devices Registered peers indexed by wire ID.
    @param gateway Gateway wire ID.
    @param tag Hexadecimal network tag.
    @param target Registered switch wire ID.
    @param routes One or two distinct, ordered pairs of registered relay IDs.
    @param mask One output bit.
    @param value Absolute requested state of the selected bit.
    @param sequence First of three reserved consecutive MAC sequences.
    @param token Fresh nonzero token reserved for the whole command.
    @param baseline Last validated (bits, counter, token) tuple.
    @param anchor Monotonic time of the observed gateway heartbeat.
    @param fast_busy Advance the next slot after a definite busy result only
        while no transmission has succeeded.
    @param confirmation_seconds Overall listening window from the first SEND.
        Longer windows leave transmission slots and radio leases unchanged.
    @param adaptive Try a 600 ms interval when the sender has seen neither
        projected forward within 200 ms. Forwarding never confirms an output.
    @param stagger_last Test a 1.6 s final interval after two successful radio
        submissions. Keep initial busy recovery on its original schedule.
    @param return_relay Additional registered return peer for a disjoint path.
    @param direct_broadcast Allow a fresh native state broadcast from the target
        on the sending adapter to stop the transaction after a successful send.
    @param expected_firmware Exact spare TI application version required on each send.
    @param clock Monotonic seconds in the receive time domain.
    @param sleep Wait function in the same time domain.
    @return One logical result with a record of every attempted send.
    """
    if (
        len(routes) not in (1, 2)
        or len({tuple(pair) for pair in routes}) != len(routes)
        or type(fast_busy) is not bool
        or type(adaptive) is not bool
        or type(stagger_last) is not bool
        or type(direct_broadcast) is not bool
        or (stagger_last and adaptive)
        or type(confirmation_seconds) is not int
        or confirmation_seconds not in CONFIRMATION_WINDOWS
        or baseline is None
        or type(sequence) is not int
        or not 0 <= sequence <= 255
        or type(mask) is not int
        or mask not in (1, 2)
        or type(value) is not int
        or value not in (0, mask)
        or not 0 <= clock() - anchor < 0.4
    ):
        raise ValueError("Invalid route plan, state or heartbeat")
    plan = []
    if return_relay is not None and (
        not isinstance(return_relay, str)
        or return_relay not in devices
        or devices[return_relay].id != return_relay
        or return_relay in (target, gateway, "00000000", "ffffffff")
        or any(return_relay in route for route in routes)
    ):
        raise ValueError("Invalid additional return relay")
    for i, units in enumerate((3, 9, 15)):
        first, second = routes[i % len(routes)]
        trailer = (units % 5 * 13100).to_bytes(2, "little") + bytes([units // 5])
        raw = _request(
            devices=devices,
            gateway=gateway,
            tag=tag,
            target=target,
            relay=first,
            second_relay=second,
            mask=mask,
            value=value,
            sequence=(sequence + i) % 256,
            token=token,
            baseline=baseline,
            trailer=trailer,
        )
        plan.append((anchor + units / 5, raw))
    attempts = []
    accepted = []
    result = dict(attempts=attempts, confirmation=None, status="busy")
    deadline = plan[0][0] + confirmation_seconds
    forwarded = False

    def observe(end):
        """Check eligible paths through the monotonic cutoff end.

        @param end Monotonic receive cutoff.
        """
        nonlocal forwarded
        for arrival, raw in receive(end):
            if arrival >= deadline or arrival > end:
                continue
            for request, sent in accepted:
                if arrival <= sent:
                    continue
                if (
                    adaptive
                    and not forwarded
                    and isinstance(raw, bytes)
                    and len(raw) == 41
                    and any(
                        raw[:38] == hop[:38] for hop in expected_two_forwards(request)
                    )
                ):
                    forwarded = True
                    result["forward_ms"] = (arrival - attempts[0]["sent_at"]) * 1000
                match = match_relay_confirmation(
                    raw,
                    request=request,
                    gateway=gateway,
                    tag=tag,
                    devices=devices,
                    baseline=baseline,
                    tx_ok=True,
                    sent_at=sent,
                    confirmation_seconds=confirmation_seconds,
                    return_relay=return_relay,
                    direct_broadcast=direct_broadcast,
                    received_at=arrival,
                )
                if match:
                    result.update(
                        status="confirmed",
                        confirmation=match,
                        elapsed_ms=(arrival - attempts[0]["sent_at"]) * 1000,
                    )
                    return True
        return False

    class CancelSend(Exception):
        """Suppress a pending attempt while still requiring full cleanup."""

    class DeferSend(Exception):
        """Return to the normal slot after late forwarding evidence."""

    def listen(end):
        """Prevent an unnecessary or premature retry.

        @param end Monotonic cutoff for this observation period.
        """
        if observe(end):
            raise CancelSend
        if early and forwarded:
            raise DeferSend

    def wait():
        """Stop on late evidence or missed timing before the next submission."""
        if attempts:
            listen(due)
        sleep(max(0, due - clock()))
        if abs(clock() - due) > 0.008:
            raise TimeoutError("Missed relay slot")

    def send(text):
        """Record the submission time for UART command text.

        @param text UART command.
        """
        nonlocal deadline
        if text.startswith("ARM "):
            # Leave slow setup outside the one-second transmit lease.
            if attempts:
                listen(due - 0.20)
            delay = due - 0.20 - clock()
            if delay > 0:
                sleep(delay)
            if clock() >= due:
                raise TimeoutError("Missed relay arm slot")
        if text.startswith("SEND "):
            now = clock()
            if abs(now - due) > 0.008 or now >= deadline:
                raise TimeoutError("Expired relay slot")
            if not attempts:
                deadline = now + confirmation_seconds
            attempts.append(dict(request=request.hex(), sent_at=now))
            code = command(text)
            if code == "OK TX 0":
                attempts[-1]["accepted_at"] = clock()
            return code
        return command(text)

    advance = 0
    early = False
    while len(attempts) < len(plan):
        index = len(attempts)
        due, request = plan[index]
        delay_slots = 2 if stagger_last and index == 2 and len(accepted) == 2 else 0
        if advance or delay_slots:
            # Keep the trailer aligned to the selected 200 ms heartbeat slot.
            units = 3 + 6 * index - advance + delay_slots
            due = anchor + units / 5
            trailer = (units % 5 * 13100).to_bytes(2, "little") + bytes([units // 5])
            request = request[:-3] + trailer
        try:
            if attempts:
                listen(due - 0.35)
                if clock() >= due:
                    raise TimeoutError("Expired retry slot")
            code = transmit_once(
                send,
                request,
                expected_firmware=expected_firmware,
                gateway=gateway,
                tag=tag,
                target=target,
                relay=request[3:7].hex(),
                second_relay=request[11:15].hex(),
                mask=mask,
                value=value,
                wait=wait,
            )
        except CancelSend:
            return result
        except DeferSend:
            # No SEND was submitted. Restore just this interval once.
            advance -= 3
            early = False
            continue
        early = False
        attempts[-1]["tx_result"] = code
        if code == "OK TX 0":
            accepted.append((request, attempts[-1]["sent_at"]))
            result["status"] = "unconfirmed"
            if adaptive and not forwarded and index < len(plan) - 1:
                if observe(attempts[-1]["sent_at"] + 0.20):
                    return result
                if not forwarded and clock() <= due + 0.25:
                    early = True
                    advance += 3
        elif code == "ERR TX 2":
            if fast_busy and not accepted:
                advance += 4
        else:
            result["status"] = "uncertain"
            return result
    if accepted:
        observe(deadline)
    return result
