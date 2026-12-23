"""Offline-only checks for a two-relay return seen during timing trials.

The sender must never use this analysis as an acknowledgement. Route fields
are outside the application CRC. A replay match only describes packet content.
"""

from livolod.protocol import decode
from livolod.relay import match_relay_confirmation


def return_candidate(
    raw, *, path, request, gateway, tag, devices, baseline, tx_ok, sent_at, received_at
):
    """Check a specified extra return hop against the original transaction.

    @param raw Complete captured frame without FCS.
    @param path Explicit pair of relay IDs in target-to-gateway order.
    @param request Outbound two-relay command bytes.
    @param gateway Gateway wire-order ID.
    @param tag Hexadecimal network tag.
    @param devices Registered peers indexed by wire ID.
    @param baseline Last validated state, counter and token.
    @param tx_ok True for a positively completed send.
    @param sent_at Sender timestamp of the submission.
    @param received_at Sender timestamp of the candidate return.
    @return Diagnostic evidence or None. No state or confirmation is published.
    """
    if (
        not isinstance(raw, bytes)
        or len(raw) != 39
        or not isinstance(request, bytes)
        or len(request) != 41
        or not isinstance(path, tuple)
        or len(path) != 2
        or not isinstance(baseline, tuple)
        or len(baseline) != 3
        or baseline[2] == request[36]
        or type(sent_at) not in (int, float)
        or type(received_at) not in (int, float)
        or received_at <= sent_at
        or raw[20] != 0x32
    ):
        return None
    via, last = raw[11:15].hex(), raw[7:11].hex()
    target = request[23:27].hex()
    if (
        path != (via, last)
        or last != request[3:7].hex()
        or via not in devices
        or devices[via].id != via
        or via in ("00000000", "ffffffff", gateway, target, last, request[11:15].hex())
        or raw[15:19] != request[23:27]
    ):
        return None
    try:
        packet = decode(raw)
    except (ValueError, TypeError):
        return None
    if packet.subject != target or packet.destination != gateway:
        return None
    # The additional route slot has been checked above. Project only the
    # routing header for the shared strict transaction checks; preserve CRC.
    projected = raw[:11] + raw[15:19] + bytes(4) + raw[19:]
    evidence = match_relay_confirmation(
        projected,
        request=request,
        gateway=gateway,
        tag=tag,
        devices=devices,
        baseline=baseline,
        tx_ok=tx_ok,
        sent_at=sent_at,
        received_at=received_at,
    )
    if evidence is None:
        return None
    return dict(evidence, kind="two_relay_return_candidate", path=path)


def return_hops(raw, records, *, ticks_hz, hop_us=20000):
    """Correlate a validated return with upstream broadcasts on one receiver.

    @param raw Complete two-relay return previously accepted by return_candidate.
    @param records Ordered (adapter, RX ID, ticks, bytes) from one sniffer.
    @param ticks_hz Positive adapter tick frequency.
    @param hop_us Maximum duration of a single observed forwarding interval.
    @return RX IDs for the exact return and any independently observed legs.
        A missing intermediate never establishes a complete chain.
    """
    if any(type(n) is not int or n <= 0 for n in (ticks_hz, hop_us)):
        raise ValueError("Invalid clock or window")
    packet = decode(raw)
    if (
        len(raw) != 39
        or raw[20:23] != bytes.fromhex("329e05")
        or raw[15:19] != raw[23:27]
        or len({raw[k : k + 4] for k in (3, 7, 11, 15)}) != 4
        or packet.destination == "ffffffff"
    ):
        raise ValueError("Expected a validated two-relay return")
    # Sequence and the entire checksummed application payload survive forwarding.
    prefix = raw[:3] + bytes([255]) * 4
    suffix = raw[19:20] + bytes([0x33]) + raw[21:]
    origin = prefix + raw[15:19] + bytes(8) + suffix
    intermediate = prefix + raw[11:19] + bytes(4) + suffix
    stamps = {}
    adapter = None
    previous = None
    elapsed = 0
    for name, number, tick, frame in records:
        if (
            not isinstance(name, str)
            or not name
            or (adapter is not None and name != adapter)
        ):
            raise ValueError("Use one clock per trace")
        adapter = name
        if any(type(n) is not int or not 0 <= n < 2**32 for n in (number, tick)):
            raise ValueError("Invalid capture counters")
        if previous is not None:
            delta = (tick - previous[1]) % 2**32
            if delta >= 2**31 or not 0 < (number - previous[0]) % 2**32 < 2**31:
                raise ValueError("Capture clock or sequence restarted")
            elapsed += delta
        previous = (number, tick)
        if frame in (raw, origin, intermediate):
            if frame in stamps:
                raise ValueError("Ambiguous repeated packet")
            stamps[frame] = (number, elapsed)

    def interval(first, last, legs=1):
        """Measure an ordered interval only when both packets were captured.

        @param first Earlier expected frame.
        @param last Later expected frame.
        @param legs Number of forwarding intervals spanned.
        """
        if first not in stamps or last not in stamps:
            return None
        delay = (stamps[last][1] - stamps[first][1]) * 1000000 / ticks_hz
        return delay if 0 < delay <= hop_us * legs else None

    first = interval(origin, intermediate)
    second = interval(intermediate, raw)
    return dict(
        adapter=adapter,
        origin=stamps.get(origin, (None,))[0],
        intermediate=stamps.get(intermediate, (None,))[0],
        final=stamps.get(raw, (None,))[0],
        first_us=first,
        second_us=second,
        span_us=interval(origin, raw, legs=2),
        complete=first is not None and second is not None,
    )
