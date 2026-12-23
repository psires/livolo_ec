"""Offline byte templates for observed EC one- and two-relay output paths.

No transport or radio access. Supply 41-byte MAC frames without FCS and IDs
in wire order. A forward match is packet evidence, not switch confirmation.
"""

from __future__ import annotations

import re

_ZERO = bytes(4)
_RESERVED = (_ZERO, b"\xff" * 4)
_FORWARD = {0x2E: 0x20, 0x4E: 0x40}


def _validate(raw: bytes) -> None:
    """Check the supported EC output envelope and application checksum.

    @param raw Direct or routed gateway request.
    """
    if not isinstance(raw, bytes) or len(raw) != 41 or raw[:2] != b"\x01\x88":
        raise ValueError("Expected 41-byte EC MAC frame without FCS")
    if raw[21:23] != b"\x8c\x02" or raw[37] != sum(raw[21:37]) & 255:
        raise ValueError("Expected checksum-valid 8c/02")
    identities = (raw[3:7], raw[7:11], raw[23:27])
    if (
        any(i in _RESERVED for i in identities)
        or raw[7:11] in (raw[3:7], raw[23:27])
        or raw[19] in (0, 255)
    ):
        raise ValueError("Invalid gateway, target, destination or network tag")
    mask = {b"\x00\x01": 1, b"\x00\x02": 3}.get(raw[27:29], 0)
    if (
        raw[29:31] != b"\x01\x00"
        or not raw[31]
        or raw[31] & ~mask
        or raw[32] & ~raw[31]
        or raw[33:36] != bytes(3)
        or not raw[36]
    ):
        raise ValueError("Unsupported output payload")


def _relay_id(relay: str) -> bytes:
    """Parse an exact wire-order identifier before comparing addresses.

    @param relay Eight hexadecimal digits.
    """
    if not isinstance(relay, str) or not re.fullmatch(r"[a-fA-F0-9]{8}", relay):
        raise ValueError("Expected wire-order relay ID")
    return bytes.fromhex(relay)


def relay_request(direct: bytes, relay: str, *, flags: int = 0x2E) -> bytes:
    """Derive a first hop without changing sequence, subject, body or trailer.

    @param direct Original direct gateway output request with flags 1e.
    @param relay Eight hexadecimal digits naming a distinct intermediate switch.
    @param flags Observed first-hop form, either 0x2e or 0x4e.
    @return A new gateway-to-relay frame, with both route slots set to the target.
    """
    _validate(direct)
    target = direct[23:27]
    if direct[3:7] != target or direct[11:19] != _ZERO + target or direct[20] != 0x1E:
        raise ValueError("Expected a direct output request")
    via = _relay_id(relay)
    if via in _RESERVED or via in (target, direct[7:11]):
        raise ValueError("Relay must be a distinct unicast peer")
    if type(flags) is not int or flags not in _FORWARD:
        raise ValueError("Expected one-relay flags 0x2e or 0x4e")
    return (
        direct[:3]
        + via
        + direct[7:11]
        + target
        + target
        + direct[19:20]
        + bytes([flags])
        + direct[21:]
    )


def two_relay_request(direct: bytes, relay: str, second_relay: str) -> bytes:
    """Build the observed 3e route with the second relay in A and target in B.

    @param direct Direct 1e gateway output request.
    @param relay Immediate destination in wire order.
    @param second_relay Distinct intermediate peer following the first relay.
    @return A new gateway frame retaining sequence, application bytes and trailer.
    """
    request = bytearray(relay_request(direct, relay))
    second = _relay_id(second_relay)
    if second in _RESERVED or second in (request[3:7], request[7:11], request[23:27]):
        raise ValueError("Second relay must be a distinct unicast peer")
    request[11:15] = second
    request[20] = 0x3E
    return bytes(request)


def expected_two_forwards(request: bytes) -> tuple[bytes, bytes]:
    """Project the 30 and 31 hops in transmission order.

    @param request Observed gateway 3e request with its actual MAC sequence.
    @return Two 41-byte frames. Both retain the request timing trailer as a
        placeholder. Compare bytes 0 through 37 against each observed hop.
    """
    _validate(request)
    first, gateway, second = request[3:7], request[7:11], request[11:15]
    target = request[23:27]
    if (
        request[20] != 0x3E
        or request[15:19] != target
        or second in _RESERVED
        or len({gateway, first, second, target}) != 4
    ):
        raise ValueError("Expected a two-relay first hop")
    middle = bytearray(request)
    middle[3:19] = second + first + target + _ZERO
    middle[20] = 0x30
    final = bytearray(request)
    final[3:19] = target + second + _ZERO + _ZERO
    final[20] = 0x31
    return bytes(middle), bytes(final)


def expected_forward(request: bytes, *, trailer: bytes | None = None) -> bytes:
    """Predict a relay-to-switch frame using the observed first-hop sequence.

    @param request First-hop frame with both route slots equal to the subject.
    @param trailer Three observed relay timing bytes. If omitted, the request
        trailer is copied as a placeholder and cannot predict relay timing.
    @return Frame with the relay as source, target in slot A and slot B cleared.
    """
    _validate(request)
    via, target = request[3:7], request[23:27]
    if via == target or request[11:19] != target * 2 or request[20] not in _FORWARD:
        raise ValueError("Expected a one-relay first hop")
    if trailer is None:
        trailer = request[38:]
    if not isinstance(trailer, bytes) or len(trailer) != 3:
        raise ValueError("Expected a three-byte trailer")
    return (
        request[:3]
        + target
        + via
        + target
        + _ZERO
        + request[19:20]
        + bytes([_FORWARD[request[20]]])
        + request[21:38]
        + trailer
    )


def matches_forward(request: bytes, observed: bytes) -> bool:
    """Compare every forwarded byte except the independent relay timing trailer.

    @param request Observed gateway-to-relay frame, including actual MAC sequence.
    @param observed Candidate second hop without FCS.
    @return True for a matching frame. The caller must separately check timing.
    """
    expected = expected_forward(request)
    return (
        isinstance(observed, bytes)
        and len(observed) == 41
        and observed[:38] == expected[:38]
    )
