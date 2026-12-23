"""One experimental EC relay transmission on an otherwise idle spare TI.

This module owns no transport. Callers must verify the physical UART, hold
exclusive access and supply a fresh trial frame. No heartbeat or ACK is sent.
"""

import secrets
from .relay_frames import expected_forward


def _require(condition, message):
    """Stop before any further trial action if a precondition fails.

    @param condition Required predicate.
    @param message Diagnostic on failure.
    """
    if not condition:
        raise ValueError(message)


def _fields(response):
    """Parse a successful UART status response without accepting duplicate keys.

    @param response Correlated UART response without request identifier.
    """
    parts = response.split()
    _require(parts and parts[0] == "OK", "Unexpected UART response")
    data = dict(item.split("=", 1) for item in parts[1:])
    _require(len(data) == len(parts) - 1, "Duplicate status field")
    return data


def transmit_once(
    command,
    request,
    *,
    gateway,
    tag,
    relay,
    target,
    mask,
    value,
    wait,
    second_relay=None,
    expected_firmware="0.12",
):
    """Send one prevalidated output request under a one-second lease.

    @param command Exclusive, bounded UART command function without retries.
    @param request Routed bytes including the planned timing trailer.
    @param gateway Expected gateway identity in wire order.
    @param tag Expected two-digit network tag.
    @param relay Registered intermediate device ID.
    @param target Independently selected final device ID.
    @param mask Single output bit selected by the operator.
    @param value Requested output state, zero or the selected bit.
    @param wait Callback that waits for the scheduled instant or raises if late.
    @param second_relay Optional distinct second relay in wire-order hexadecimal.
    @param expected_firmware Exact bench firmware selected before opening the UART.
    @return Adapter result, which does not establish switch receipt.

    Requires an unconfigured spare or a disarmed, empty trial network.
    Leaves the volatile network installed, disarmed and with zero peers.
    """
    if second_relay is None:
        expected_forward(request)
    else:
        from .relay_frames import expected_two_forwards

        expected_two_forwards(request)
        _require(
            request[11:15].hex() == second_relay and request[15:19].hex() == target,
            "Frame differs from selected second relay or target",
        )
    _require(
        type(mask) is int
        and type(value) is int
        and mask in (1, 2)
        and value in (0, mask),
        "Select one output",
    )
    _require(
        request[3:7].hex() == relay
        and request[7:11].hex() == gateway
        and request[19:20].hex() == tag
        and request[23:27].hex() == target
        and request[31:33] == bytes((mask, value)),
        "Frame differs from selected route or output",
    )
    _require(expected_firmware in ("0.12", "0.14"), "Unsupported bench firmware")
    version = _fields(command("VERSION"))
    _require(
        version.get("board") == "codm-cc2652p"
        and version.get("fw_version") == expected_firmware
        and (expected_firmware != "0.14" or version.get("boot_version") == "0.2")
        and version.get("proto") == "3",
        "Wrong spare radio",
    )
    update = _fields(command("UPDATE_STATUS"))
    _require(update.get("receiving") == update.get("trial") == "0", "Update active")
    idle = dict(channel="11", armed="0", ack="0", peers="0", legacy="0")
    network = dict(configured="1", gateway=gateway, tag=tag)
    status = _fields(command("STATUS"))
    _require(
        idle.items() <= status.items()
        and (status.get("configured") == "0" or network.items() <= status.items()),
        "Spare is not idle",
    )
    session = secrets.token_hex(8)
    _require(int(session, 16) != 0, "Invalid session")
    _require(
        command(f"NETWORK {gateway} {tag} {session}") == "OK NETWORK DISARMED",
        "Network refused",
    )
    owned = dict(network, session=session, armed="0", ack="0", channel="11")
    _require(owned.items() <= _fields(command("STATUS")).items(), "Network mismatch")
    try:
        _require(command(f"PEER SET 0 {relay} 00") == "OK PEER_SET", "Peer refused")
        _require(
            command("PEER GET 0")
            == f"OK PEER slot=0 used=1 device={relay} ack_mask=00",
            "Peer mismatch",
        )
        _require(command(f"ARM {session} 1") == "OK ARMED 1", "Lease refused")
        armed = dict(owned, armed="1", peers="1")
        _require(armed.items() <= _fields(command("STATUS")).items(), "Lease mismatch")
        wait()
        return command(f"SEND {session} {request.hex()}")
    finally:
        _require(command("DISARM") == "OK DISARMED", "Disarm unverified")
        _require(owned.items() <= _fields(command("STATUS")).items(), "Session changed")
        _require(command("PEER CLEAR") == "OK PEERS_CLEARED", "Peer cleanup failed")
        _require(
            dict(owned, peers="0").items() <= _fields(command("STATUS")).items(),
            "Cleanup unverified",
        )
