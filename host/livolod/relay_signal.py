"""Experimental first-hop ranking from one transmitter's passive RX stream.

RSSI describes the immediate sender at this receiver. It does not measure
the next link or establish that a relay can deliver a command.
"""

import math
from statistics import median

from .config import identity
from .protocol import rx_envelope, decode


def select_first_hop(records, *, now, candidates, devices, tag, previous=None):
    """Rank approved first hops and suppress switches on small RSSI changes.

    @param records Monotonic timestamp and UART RX line pairs from one adapter.
    @param now Current monotonic time on the same host.
    @param candidates Approved first-hop identities for the selected destination.
    @param devices Registered peers indexed by wire ID.
    @param tag Expected network tag.
    @param previous Previous first hop for this destination, if known.
    @return Chosen ID or None, and per-peer sample counts and median dBm.
    """
    if not math.isfinite(now) or tag in ("00", "ff"):
        raise ValueError("Invalid clock or network")
    signals = {}
    for peer in candidates:
        if (
            identity(peer) != peer
            or peer in ("00000000", "ffffffff")
            or peer not in devices
            or devices[peer].id != peer
            or peer in signals
        ):
            raise ValueError("Invalid candidate")
        signals[peer] = {}
    for stamp, line in records:
        if not 0 <= now - stamp < 45:
            continue
        try:
            _, rssi, _, raw = rx_envelope(line)
            packet = decode(raw)
        except ValueError:
            continue
        if (
            packet.source not in signals
            or packet.family != 0x9E
            or packet.tag != tag
            or packet.subject not in devices
            or packet.suffix != devices[packet.subject].suffix
            or not -120 <= rssi < 0
        ):
            continue
        # A forwarded packet measures its immediate transmitter only.
        signals[packet.source].setdefault(raw, rssi)
    summary = {
        peer: dict(count=len(values), dbm=median(values.values()) if values else None)
        for peer, values in signals.items()
    }
    eligible = {p: row["dbm"] for p, row in summary.items() if row["count"] >= 2}
    if not eligible:
        return None, summary
    best = max(eligible, key=eligible.get)
    if previous in eligible and eligible[best] - eligible[previous] < 4:
        best = previous
    return best, summary
