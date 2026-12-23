"""Receive-only TI daemon for comparing radio coverage without owning a network."""

import argparse
import json
import secrets
import time
from collections import defaultdict, deque
from statistics import median

from . import FIRMWARE_COMPAT_VERSION, UART_PROTOCOL_VERSION
from .config import hex_value
from .protocol import key_values, rx_record


def query(port, operation):
    """Read adapter diagnostics without issuing any network or RF commands.

    @param port Exclusively opened serial connection with a finite read timeout.
    @param operation One of the three diagnostic queries allowed on this port.
    @return Validated reply fields for the correlated request.
    """
    if operation not in ("VERSION", "STATUS", "UPDATE_STATUS"):
        raise ValueError("Observer only permits diagnostic queries")
    request_id = secrets.randbelow(90000000) + 10000000
    message = f"{request_id} {operation}\n".encode()
    if port.write(message) != len(message):
        raise RuntimeError("Incomplete diagnostic request")
    end = time.monotonic() + 3
    prefix = f"RSP {request_id} ".encode()
    while time.monotonic() < end:
        line = port.readline(1025)
        if line.startswith(prefix):
            response = line[len(prefix) :]
            if not response.startswith(b"OK ") or not response.endswith(b"\n"):
                raise RuntimeError("Bad diagnostic response")
            return key_values(response.decode("ascii"))
    raise TimeoutError(operation)


def check_idle(port, expected_tx=0):
    """Require a disarmed TI with no peers, update or new RF transmissions.

    @param port Exclusive connection to the dedicated observer.
    @param expected_tx Verified cumulative TX count at handoff from bench testing.
    @return Adapter RX counter at the observation boundary.
    """
    if type(expected_tx) is not int or not 0 <= expected_tx <= 0xFFFFFFFF:
        raise ValueError("Invalid transmit counter")
    for operation, expected in (
        (
            "VERSION",
            dict(
                board="codm-cc2652p",
                proto=str(UART_PROTOCOL_VERSION),
                fw_version=FIRMWARE_COMPAT_VERSION,
            ),
        ),
        ("UPDATE_STATUS", dict(receiving="0", trial="0")),
        (
            "STATUS",
            dict(
                armed="0",
                ack="0",
                peers="0",
                lease="0",
                channel="11",
                tx=str(expected_tx),
                ack_tx="0",
            ),
        ),
    ):
        fields = query(port, operation)
        if any(fields.get(k) != v for k, v in expected.items()):
            raise RuntimeError(f"Unexpected observer {operation}")
    return int(fields["rx"])


def sample(port, tag, duration):
    """Summarize distinct immediate transmitters in a bounded passive window.

    @param port Exclusive TI adapter serial connection.
    @param tag Expected EC tag in wire order.
    @param duration Approximate observation interval in seconds.
    @return Per-source signal medians and counts, without command or state data.
    """
    levels = defaultdict(lambda: deque(maxlen=256))
    end = time.monotonic() + duration
    seen = invalid = 0
    while time.monotonic() < end:
        line = port.readline(1025)
        if line.startswith((b"ACKTX ", b"EC-GATEWAY ")):
            raise RuntimeError("Unexpected adapter transmission or restart")
        if not line.startswith(b"RX "):
            continue
        try:
            _, rssi, _, packet = rx_record(line.decode("ascii"))
        except ValueError:
            invalid += 1
            continue
        if packet.tag != tag or not -120 <= rssi < 0:
            continue
        seen += 1
        if packet.source in levels or len(levels) < 64:
            levels[packet.source].append(rssi)
    return dict(
        observed=seen,
        undecoded=invalid,
        levels={k: dict(count=len(v), median_dbm=median(v)) for k, v in levels.items()},
    )


def main():
    """Run isolated receive-only monitoring on an explicitly selected TI UART."""
    import serial

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--once", action="store_true")
    parser.add_argument(
        "--expected-tx",
        type=int,
        default=0,
        help="Require this exact historical TX count at every check",
    )
    args = parser.parse_args()
    tag = hex_value(args.tag, 2, "tag")
    if tag in ("ff", "00") or not 1 <= args.interval <= 3600:
        parser.error("Invalid network tag or observation interval")
    with serial.Serial(
        args.port, 460800, exclusive=True, timeout=0.25, write_timeout=0.25
    ) as port:
        print(
            json.dumps(dict(idle=True, rx=check_idle(port, args.expected_tx))),
            flush=True,
        )
        while True:
            result = sample(port, tag, args.interval)
            result["rx"] = check_idle(port, args.expected_tx)
            print(json.dumps(result), flush=True)
            if args.once:
                return


if __name__ == "__main__":
    main()
