#!/usr/bin/env python3
"""Trace EC output commands, state reports and ACKs in a single TAP pcapng.

Run python3 tools/analyze_ec_relay.py FILE --gateway 9bf4ea38 [--target ID].
JSON describes observed frames only. Timestamps are sniffer times. A matching
state does not prove execution, and an absent frame does not prove RF loss.
"""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import re

from decode_ec import GATEWAY, decode_frame, read_pcapng

BROADCAST = "ffffffff"


def packets(path):
    """Read checksum-valid output, report and state ACK traffic.

    @param path Local pcapng with IEEE 802.15.4 TAP frames.
    @return Relevant packets, counters and last timestamp in microseconds.
    """
    rows, counts, end = [], Counter(), 0
    for number, timestamp, raw, meta in read_pcapng(path):
        us = round(timestamp * 1_000_000)
        end = max(end, us)
        counts["frames"] += 1
        try:
            p = decode_frame(raw)
        except ValueError:
            counts["unsupported"] += 1
            continue
        if not p["checksum_ok"]:
            counts["bad_checksum"] += 1
            continue
        kind = {(140, 2): "command", (158, 5): "report", (140, 250): "ack"}.get(
            (raw[21], raw[22])
        )
        if not kind or (kind == "ack" and raw[29] != 5):
            continue
        rows.append(
            dict(
                frame=number,
                us=us,
                channel=meta["channel"],
                page=meta["channel_page"],
                kind=kind,
                seq=raw[2],
                src=p["source_wire"],
                dst=p["destination_wire"],
                a=p["route_a_wire"],
                b=p["route_b_wire"],
                flags=p["route_flags"],
                tag=p["network_tag"],
                subject=p["subject_wire"],
                suffix=p["subject_suffix"],
                body=p["body_hex"],
                data=p["data_hex"],
                trailer=p["trailer_hex"],
            )
        )
    return sorted(rows, key=lambda p: p["us"]), counts, end


def network(p):
    """Partition correlations by channel, tag and subject identity.

    @param p Decoded row.
    """
    return (p["channel"], p["page"], p["tag"], p["subject"], p["suffix"])


def trace(rows, gateway, hop_us):
    """Attach directed forwards to the nearest compatible preceding transmission.

    @param rows Ordered packets from one capture.
    @param gateway Selected gateway in wire order.
    @param hop_us Maximum time between adjacent hops.
    @return Lists of packet paths, including orphan paths when upstream frames are missing.
    """
    paths, previous = [], {}
    for p in rows:
        key = network(p) + (p["seq"], p["body"])
        origin = p["subject"] if p["kind"] == "report" else gateway
        parent = previous.get(key + (p["src"],))
        if (
            p["src"] != origin
            and parent is not None
            and parent[-1]["dst"] == p["src"]
            and 0 < p["us"] - parent[-1]["us"] <= hop_us
            and p["src"] not in {q["src"] for q in parent}
        ):
            p["hop_us"] = p["us"] - parent[-1]["us"]
            path = parent
        else:
            path = []
            paths.append(path)
        path.append(p)
        if p["dst"] != BROADCAST:
            previous[key + (p["dst"],)] = path
    return paths


def broadcast_returns(rows, gateway, hop_us):
    """Identify copies of broadcast state reports directed toward the hub.

    @param rows Ordered, checksum-valid records from one capture.
    @param gateway Destination in wire order.
    @param hop_us Maximum observed delay between broadcast and copy.
    @return Candidate frame pairs independent of command attribution.
    """
    originals = {}
    pairs = []
    for row in rows:
        if row["kind"] != "report" or not row["data"].startswith("0100"):
            continue
        key = network(row) + (row["seq"], row["body"])
        if row["src"] == row["subject"] and row["dst"] == BROADCAST:
            originals[key] = row
            continue
        first = originals.get(key)
        if (
            first
            and row["dst"] == gateway
            and row["src"] not in (gateway, row["subject"], BROADCAST, "00000000")
            and row["a"] == row["subject"]
            and row["b"] == "00000000"
            and (first["flags"], row["flags"]) in (("43", "42"), ("23", "22"))
            and 0 < row["us"] - first["us"] <= hop_us
        ):
            pairs.append(
                dict(
                    origin_frame=first["frame"],
                    copy_frame=row["frame"],
                    subject=row["subject"],
                    relay=row["src"],
                    token=row["data"][-2:],
                    delay_us=row["us"] - first["us"],
                )
            )
    return pairs


def analyze(
    path,
    gateway=GATEWAY,
    target=None,
    hop_us=20000,
    reply_us=4000000,
    repeat_us=1000000,
):
    """Group retries and correlate reports without counting one reply twice.

    @param path Local capture.
    @param gateway Source identity of the gateway.
    @param target Optional final switch identity, including routed traffic.
    @param hop_us Maximum directed hop and state ACK delay.
    @param reply_us Maximum time after the last command copy for a report.
    @param repeat_us Largest gap grouped as a retry of the same command body.
    @return JSON-compatible observations for inspection.
    """
    rows, counts, end = packets(path)
    selected = [p for p in rows if target is None or p["subject"] == target]
    paths = trace(selected, gateway, hop_us)
    groups, orphans, unmatched = [], [], []
    recent, reports = defaultdict(list), {}
    for chain in paths:
        p, last = chain[0], chain[-1]
        key = network(p)
        history = recent[key]
        if p["kind"] == "command":
            if p["src"] != gateway:
                orphans.append(chain)
                continue
            if (
                not history
                or history[-1]["body"] != p["body"]
                or p["us"] - history[-1]["last_us"] > repeat_us
            ):
                group = dict(
                    target=p["subject"],
                    body=p["body"],
                    mask=int(p["data"][4:6], 16),
                    value=int(p["data"][6:8], 16),
                    token=int(p["data"][-2:], 16),
                    first_us=p["us"],
                    last_us=p["us"],
                    requests=[],
                    responses=[],
                    earlier_token_reports=[],
                    superseded_at_us=None,
                )
                if history:
                    history[-1]["superseded_at_us"] = p["us"]
                groups.append(group)
                history.append(group)
            group = history[-1]
            p["gap_us"] = p["us"] - group["last_us"] if group["requests"] else None
            group["last_us"] = p["us"]
            group["requests"].append(
                dict(
                    routed=p["dst"] not in (p["subject"], BROADCAST),
                    reached_target_address=last["dst"] == p["subject"],
                    hops=chain,
                )
            )
            continue
        if p["kind"] == "ack":
            report = reports.get(key + (p["seq"], p["dst"], p["data"][2:]))
            if (
                p["src"] == gateway
                and report
                and not report["ack"]
                and 0 < p["us"] - report["hops"][-1]["us"] <= hop_us
            ):
                report["ack"] = chain
                p["ack_delay_us"] = p["us"] - report["hops"][-1]["us"]
            continue
        report = dict(
            hops=chain,
            ack=[],
            token=int(p["data"][-2:], 16),
            state=int(p["data"][6:8], 16),
            origin_seen=p["src"] == p["subject"],
            addressed_to_gateway=last["dst"] == gateway,
        )
        if last["dst"] not in (gateway, BROADCAST) or not p["data"].startswith("0100"):
            unmatched.append(report)
            continue
        reports[key + (p["seq"], last["src"], p["data"][:14])] = report
        # A late reply can belong to a superseded command. Prefer a matching
        # token within the window, otherwise show it against the latest request.
        candidates = []
        for g in reversed(history):
            if p["us"] - g["last_us"] > reply_us:
                break
            if p["us"] > g["last_us"]:
                candidates.append(g)
        if not candidates:
            unmatched.append(report)
            continue
        data = bytes.fromhex(p["data"])
        token_candidates = [g for g in candidates if g["token"] == report["token"]]
        g = token_candidates[0] if token_candidates else candidates[0]
        latest = candidates[0]
        if g is not latest:
            latest["earlier_token_reports"].append(
                dict(
                    frame=p["frame"],
                    token=report["token"],
                    state_match=(report["state"] & latest["mask"]) == latest["value"],
                )
            )
        report.update(
            token_match=data[7] == g["token"],
            mask_match=data[2] == g["mask"],
            state_match=(data[3] & g["mask"]) == g["value"],
            preceding_request_frame=g["requests"][-1]["hops"][0]["frame"],
            after_preceding_us=p["us"] - g["last_us"],
            after_first_us=p["us"] - g["first_us"],
            token_candidates=len(token_candidates),
            superseded=g is not candidates[0],
        )
        g["responses"].append(report)
    outcomes = Counter()
    for g in groups:
        replies = g["responses"]
        g["window_truncated"] = end - g["last_us"] < reply_us
        g["superseded_in_window"] = (
            g["superseded_at_us"] is not None
            and g["superseded_at_us"] - g["last_us"] <= reply_us
        )
        if any(
            r["state_match"] and r["mask_match"] and r["token_match"] for r in replies
        ):
            outcome = "exact_match"
        elif any(r["state_match"] for r in replies):
            outcome = "state_only"
        elif replies:
            outcome = "different_state"
        elif g["earlier_token_reports"]:
            outcome = "earlier_token_only"
        else:
            outcome = "no_observed_reply"
        g["outcome"] = outcome
        outcomes[outcome] += 1
    requests = [r for g in groups for r in g["requests"]]
    return dict(
        gateway=gateway,
        target=target,
        hop_us=hop_us,
        reply_us=reply_us,
        repeat_us=repeat_us,
        capture=counts,
        broadcast_return_candidates=broadcast_returns(selected, gateway, hop_us),
        outcomes=outcomes,
        gateway_requests=len(requests),
        routed_requests=sum(r["routed"] for r in requests),
        forwarded_requests=sum(len(r["hops"]) > 1 for r in requests),
        groups=groups,
        orphan_commands=orphans,
        unmatched_reports=unmatched,
    )


def identity(value):
    """Validate a wire-order identity.

    @param value Eight hexadecimal digits.
    """
    if not re.fullmatch("[0-9a-fA-F]{8}", value):
        raise argparse.ArgumentTypeError("expected eight hexadecimal digits")
    return value.lower()


def main():
    """Emit JSON to stdout without writing capture data into the repository."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--gateway", type=identity, default=GATEWAY)
    parser.add_argument("--target", type=identity)
    for name, default in (("hop", 20), ("reply", 4000), ("repeat", 1000)):
        parser.add_argument(f"--{name}-ms", type=int, default=default)
    args = parser.parse_args()
    windows = (args.hop_ms, args.reply_ms, args.repeat_ms)
    if min(windows) <= 0:
        parser.error("time windows must be positive")
    print(
        json.dumps(
            analyze(
                args.capture, args.gateway, args.target, *(n * 1000 for n in windows)
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
