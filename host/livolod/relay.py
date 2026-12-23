"""Read-only evidence for one observed forwarded EC state-report layout.

This classifier does not authenticate a frame, establish its physical path, or
admit it as device state, command confirmation, or a request for transmission.
The EC application CRC does not cover the link and route fields.
"""

import math

from .config import hex_value, identity
from .protocol import decode

CONFIRMATION_WINDOWS = (4, 5, 6, 8)


def classify_forwarded_report(raw, *, gateway, tag, devices):
    """Classify the observed single-relay layout without changing service state.

    @param raw Complete received bytes including application CRC.
    @param gateway Explicit local gateway identity in wire-order hexadecimal.
    @param tag Explicit local network tag in hexadecimal.
    @param devices Registered Device mapping indexed by wire-order identity.
    @return A detached evidence mapping, or None when the layout is not recognized.
    """
    gateway = identity(gateway)
    tag = hex_value(tag, 2, "tag")
    if tag in ("00", "ff"):
        raise ValueError("Invalid network tag")
    try:
        packet = decode(raw)
    except (ValueError, TypeError):
        return None
    if len(raw) != 39 or packet.family != 0x9E or packet.opcode != 5:
        return None
    relay = devices.get(packet.source)
    origin = devices.get(packet.subject)
    if (
        relay is None
        or origin is None
        or relay.id != packet.source
        or origin.id != packet.subject
        or packet.source == packet.subject
        or packet.source == gateway
        or packet.subject == gateway
        or packet.source in ("00000000", "ffffffff")
        or packet.subject in ("00000000", "ffffffff")
        or packet.destination != gateway
        or packet.tag != tag
        or raw[11:15].hex() != packet.subject
        or raw[15:19] != bytes(4)
        or raw[20] not in (0x10, 0x20, 0x22, 0x32, 0x42)
        or packet.suffix != origin.suffix
        or packet.data[:2] != b"\x01\x00"
        or packet.data[2] & ~origin.mask
        or packet.data[3] & ~origin.mask
    ):
        return None
    return {
        "kind": "forwarded_state_candidate",
        "relay": packet.source,
        "origin": packet.subject,
        "suffix": packet.suffix,
        "mask": packet.data[2],
        "state_bits": packet.data[3],
        "counter": packet.data[6],
        "token": packet.data[7],
        "mac_sequence": raw[2],
    }


def match_relay_confirmation(
    raw,
    *,
    request,
    gateway,
    tag,
    devices,
    baseline,
    tx_ok,
    sent_at,
    received_at,
    confirmation_seconds=4,
    return_relay=None,
    direct_broadcast=False,
):
    """Match one observed two-hop return without changing operational state.

    @param raw Complete candidate return frame including application CRC.
    @param request Complete original two-relay 3e output frame.
    @param gateway Explicit local gateway identity in wire order.
    @param tag Explicit local network tag in hexadecimal.
    @param devices Registered Device mapping indexed by wire-order identity.
    @param baseline Prior (state bits, counter, token) tuple, or None when unknown.
    @param tx_ok True only after positive confirmation of the original radio send.
    @param sent_at Monotonic time of the successful transmission attempt.
    @param confirmation_seconds Experimental attempt window in seconds. The caller
        must also enforce the overall cutoff from the first submission.
    @param received_at Monotonic time of the candidate return.
    @param return_relay Optional distinct registered additional return relay.
    @param direct_broadcast Permit a strictly validated native target broadcast.
    @return Detached matching evidence, or None for any unrecognized input.
    """
    try:
        gateway = identity(gateway)
        tag = hex_value(tag, 2, "tag")
        if (
            tx_ok is not True
            or type(direct_broadcast) is not bool
            or type(sent_at) not in (int, float)
            or type(received_at) not in (int, float)
            or not math.isfinite(sent_at)
            or not math.isfinite(received_at)
            or type(confirmation_seconds) is not int
            or confirmation_seconds not in CONFIRMATION_WINDOWS
            or not 0 <= received_at - sent_at < confirmation_seconds
            or not isinstance(request, bytes)
            or len(request) != 41
        ):
            return None
        outgoing = decode(request)
        first = request[3:7].hex()
        second = request[11:15].hex()
        target = outgoing.subject
        if return_relay is not None:
            return_relay = identity(return_relay)
            if (
                return_relay in ("00000000", "ffffffff", gateway, first, second, target)
                or return_relay not in devices
                or devices[return_relay].id != return_relay
            ):
                return None
        if (
            outgoing.family != 0x8C
            or outgoing.opcode != 2
            or outgoing.source != gateway
            or outgoing.tag != tag
            or request[20] != 0x3E
            or request[15:19].hex() != target
            or len({gateway, first, second, target}) != 4
            or any(
                value in ("00000000", "ffffffff") for value in (first, second, target)
            )
            or first not in devices
            or second not in devices
            or target not in devices
            or devices[first].id != first
            or devices[second].id != second
            or devices[target].id != target
            or outgoing.suffix != devices[target].suffix
            or outgoing.data[:2] != b"\x01\x00"
            or not outgoing.data[2]
            or outgoing.data[2] & ~devices[target].mask
            or outgoing.data[3] & ~outgoing.data[2]
            or outgoing.data[4:7] != bytes(3)
            or not outgoing.data[7]
        ):
            return None
        if baseline is not None and (
            not isinstance(baseline, tuple)
            or len(baseline) != 3
            or any(
                type(value) is not int or not 0 <= value <= 255 for value in baseline
            )
        ):
            return None
        if confirmation_seconds > 4 and (
            baseline is None
            or baseline[2] == outgoing.data[7]
            or received_at <= sent_at
        ):
            return None
        if direct_broadcast and isinstance(raw, bytes) and len(raw) == 39:
            packet = decode(raw)
            if packet.destination == "ffffffff":
                if (
                    packet.source != target
                    or packet.subject != target
                    or raw[11:19] != bytes(8)
                    or raw[20] != 0x33
                    or packet.family != 0x9E
                    or packet.opcode != 5
                    or tag in ("00", "ff")
                    or packet.tag != tag
                    or packet.suffix != devices[target].suffix
                    or packet.data[:2] != b"\x01\x00"
                    or packet.data[2] != outgoing.data[2]
                    or packet.data[3] & ~devices[target].mask
                    or packet.data[3] & outgoing.data[2] != outgoing.data[3]
                    or packet.data[4:6] != bytes(2)
                    or packet.data[7] != outgoing.data[7]
                    or baseline is None
                    or baseline[0] & ~devices[target].mask
                    or baseline[1] == packet.data[6]
                    or baseline[2] == packet.data[7]
                    or received_at <= sent_at
                ):
                    return None
                return dict(
                    kind="direct_broadcast",
                    relay=None,
                    origin=target,
                    suffix=packet.suffix,
                    mask=packet.data[2],
                    state_bits=packet.data[3],
                    counter=packet.data[6],
                    token=packet.data[7],
                    mac_sequence=raw[2],
                )
        evidence = classify_forwarded_report(
            raw, gateway=gateway, tag=tag, devices=devices
        )
        if (
            evidence is None
            or raw[20] != 0x32
            or evidence["relay"] not in (first, second, return_relay)
            or evidence["origin"] != target
            or evidence["mask"] != outgoing.data[2]
            or evidence["state_bits"] & outgoing.data[2] != outgoing.data[3]
            or evidence["token"] != outgoing.data[7]
            or (
                baseline is not None
                and (evidence["state_bits"], evidence["counter"], evidence["token"])
                == baseline
            )
        ):
            return None
        if evidence["relay"] == return_relay and (
            baseline is None
            or baseline[2] == outgoing.data[7]
            or evidence["counter"] == baseline[1]
            or received_at <= sent_at
        ):
            return None
        return evidence
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
