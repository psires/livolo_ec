"""Offline relay capture verification and compatibility exports for wire helpers."""

from __future__ import annotations

from pathlib import Path
import sys

# Standalone use from a source checkout needs no installed daemon.
if "livolod" not in sys.modules:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "host"))

from livolod.relay_frames import (
    _ZERO,
    expected_forward,
    expected_two_forwards,
    matches_forward,
    relay_request,
    two_relay_request,
)

__all__ = [
    "expected_forward",
    "expected_two_forwards",
    "matches_forward",
    "relay_request",
    "two_relay_request",
    "relay_log_records",
    "verify_two_relay_chain",
]


def relay_log_records(path, adapter_id):
    """Read one filtered RX log in capture order, ignoring host receipt times.

    @param path Local text file of host timestamp followed by gateway RX fields.
    @param adapter_id Unique clock identifier for this recording.
    """
    with open(path, encoding="ascii") as stream:
        for line_no, line in enumerate(stream, 1):
            if not line.strip():
                continue
            fields = line.split()
            if len(fields) != 8 or fields[1] != "RX":
                raise ValueError(f"Malformed RX line {line_no}")
            raw = bytes.fromhex(fields[7])
            if len(raw) != int(fields[6]):
                raise ValueError(f"RX length mismatch on line {line_no}")
            yield adapter_id, int(fields[2]), int(fields[3]), raw


def _native_response(request, raw):
    """Recognize the observed native 33 broadcast with matching output and token.

    @param request Validated two-relay output command.
    @param raw Candidate 39-byte packet including its application CRC.
    """
    import binascii

    return (
        len(raw) == 39
        and raw[:2] == request[:2]
        and raw[3:7] == b"\xff" * 4
        and raw[7:11] == request[23:27]
        and raw[11:19] == _ZERO * 2
        and raw[19] == request[19]
        and raw[20:23] == b"\x33\x9e\x05"
        and raw[23:32] == request[23:32]
        and raw[32] < 1 << request[28]
        and raw[32] & request[31] == request[32]
        and raw[36] == request[36]
        and binascii.crc_hqx(raw[21:37], 65535) == int.from_bytes(raw[37:], "big")
    )


def verify_two_relay_chain(
    request: bytes, records, *, ticks_hz: int, hop_us=20000, response_us=4000000
) -> dict:
    """Verify one captured 3e request, both directed hops and optional replies.

    @param request Exact first-hop bytes, including actual sequence and trailer.
    @param records Ordered (adapter ID, RX ID, uint32 ticks, raw bytes) tuples.
    @param ticks_hz Adapter counter frequency, independent of host log time.
    @param hop_us Maximum positive time between adjacent transmissions.
    @param response_us Native response window measured from the first hop.
    @return Evidence for one unambiguous request. A 32 return requires a matching
        native retransmission, including sequence and CRC, on the same clock.
    """
    expected = expected_two_forwards(request)
    if any(type(n) is not int or n <= 0 for n in (ticks_hz, hop_us, response_us)):
        raise ValueError("Expected positive integer frequency and windows")
    result = dict(
        adapter=None,
        chain_verified=False,
        response_verified=False,
        return_verified=False,
        command=None,
        forwards=[],
        response=None,
        return_origin=None,
        return_hop=None,
    )
    previous = None
    clock = 0
    start = last = None
    origins = {}
    response_body = None
    for adapter, number, ticks, raw in records:
        if not isinstance(adapter, str) or not adapter or not isinstance(raw, bytes):
            raise ValueError("Expected named adapter and raw bytes")
        if result["adapter"] is None:
            result["adapter"] = adapter
        if adapter != result["adapter"]:
            raise ValueError("Cannot combine adapter clocks")
        if any(type(n) is not int or not 0 <= n < 2**32 for n in (number, ticks)):
            raise ValueError("Expected unsigned 32-bit RX ID and ticks")
        if previous is not None:
            step = (ticks - previous[1]) & 0xFFFFFFFF
            sequence_step = (number - previous[0]) & 0xFFFFFFFF
            if step >= 2**31 or not 0 < sequence_step < 2**31:
                raise ValueError("Out-of-order or restarted adapter")
            clock += step
        previous = number, ticks
        if raw == request:
            if start is not None:
                raise ValueError("Ambiguous repeated first hop")
            start = last = clock
            result["command"] = dict(rx_id=number, ticks=ticks, elapsed_us=0)
            continue
        if start is None:
            continue
        elapsed = (clock - start) * 1000000
        evidence = dict(rx_id=number, ticks=ticks, elapsed_us=elapsed / ticks_hz)
        if not result["chain_verified"]:
            delay = (clock - last) * 1000000
            if (
                0 < delay <= hop_us * ticks_hz
                and len(raw) == 41
                and raw[:38] == expected[len(result["forwards"])][:38]
            ):
                evidence.update(hop_us=delay / ticks_hz, trailer=raw[38:].hex())
                result["forwards"].append(evidence)
                last = clock
                result["chain_verified"] = len(result["forwards"]) == 2
            continue
        if clock <= last or result["return_verified"]:
            continue
        if elapsed <= response_us * ticks_hz and _native_response(request, raw):
            if result["response"] is None:
                result["response"] = evidence
                result["response_verified"] = True
                response_body = raw[21:]
            if raw[21:] == response_body:
                origins[raw[2], raw[21:]] = clock, evidence
        elif (
            len(raw) == 39
            and raw[:2] == request[:2]
            and raw[3:7] == request[7:11]
            and raw[7:11] in (request[3:7], request[11:15])
            and raw[11:19] == request[23:27] + _ZERO
            and raw[19] == request[19]
            and raw[20] == 0x32
        ):
            origin = origins.get((raw[2], raw[21:]))
            if origin and 0 < (clock - origin[0]) * 1000000 <= hop_us * ticks_hz:
                result["return_origin"] = origin[1]
                evidence.update(
                    hop_us=(clock - origin[0]) * 1000000 / ticks_hz,
                    relay=raw[7:11].hex(),
                )
                result["return_hop"] = evidence
                result["return_verified"] = True
    return result
