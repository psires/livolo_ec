# Diagnosing Livolo EC relay traffic

The original EC can address an output command to a relay while keeping the
switch as the subject. The default gateway sends direct commands and requires
a direct report for confirmation. The isolated relay mode below is opt-in.
A successful radio transmission alone cannot establish delivery.

## Experimental daemon mode for a secondary radio

Run one explicit SET through the daemon command worker and its SQLite ledger.
Use a spare COD.M CC2652P running firmware 0.14, bootloader 0.2, UART v3,
channel 11 at 460800 baud. Verify its serial identity, exclusive ownership,
zero peers, lease and automatic ACKs, and cumulative TX count. Stop any
passive reader first. Keep the primary gateway running and avoid concurrent
commands to this target. Never start the normal daemon on this spare.

Use a separate daemon JSON configuration with the existing gateway and tag,
registered peers, a dedicated absolute database path, the spare UART and
baud rate, ordinary output mode disabled, and MQTT, Web and API disabled.
Use an independently verified prior target report for the state bits,
counter and token, in decimal. The operator must verify the physical state.
A silent device can leave an old baseline in storage.

Example for an isolated test network, with the environment variables set
from the inventory and the latest report. This sends a real command for
output 1 ON.

```sh
python3 -m livolod.relay_service "$CONFIG" \
    --target "$TARGET" --first "$A" --first "$B" --second "$FINAL_RELAY" \
    --extra-return "$B" --baseline "$BITS" "$COUNTER" "$TOKEN" \
    --expected-tx "$TX_COUNT" --mask 1 --value 1 --request-id "$REQUEST_ID"
```

* The service listens for an existing heartbeat during a 12–24 second
  survey. It ranks approved first hops by median inbound RSSI from at least
  two distinct frames each. An eligible previous hop stays selected for
  differences below 4 dB. The final relay is fixed. RSSI says nothing about
  the quality of the onward links.
* The sender reserves a token and uses at most three transmissions on the
  selected path. Nominal spacing is 1.2 seconds, shortened to 400 ms after
  definite initial channel-busy replies. The confirmation deadline is eight
  seconds from first submission. Only an exact positive transmit response
  makes a submission eligible, including matching reports buffered after
  submission while the UART response was pending.
* The service accepts a validated native 0x33 broadcast or a matching 0x32
  directed return via a selected relay or the explicitly allowed alternate.
  It checks the origin, route layout, network, suffix, application checksum,
  mask, requested bits, token and prior report. Native and alternate returns
  also require a changed counter. A sniffer frame never confirms a SET.
* Read the JSON result and inspect the actual hardware counters on handoff.
  The service leaves volatile network settings installed with no peers, ACKs
  or lease. Keep one database per test network and reuse the request ID only
  for the same operation. After an uncertain outcome, stop and reconcile
  the hardware and ledger before further commands. There is no automatic
  recovery from an unresolved SET in this mode.

The radio policy is experimental. The ordinary daemon, HA and MQTT do not
select these routes automatically.

## Capture one command at a time

1. Place an independent receive-only sniffer near the switch. Check the USB
   identity, installed receiver firmware, channel and exclusive ownership.
   Leave the gateway radio attached to its owner. If a second sniffer is
   available, put it near the gateway and record each clock's offset from UTC.
2. Use a private, ignored directory on the capture machine. For a Nordic
   receiver **already running sniffer firmware**, set `PORT` to its stable
   serial path and `SNIFFER` to the official nrf802154_sniffer.py. This example
   uses channel 11 and a new filename for each trial.

   ```sh
   umask 077
   mkdir -p .local/relay
   capture=".local/relay/$(date -u +%Y%m%dT%H%M%SZ).pcapng"
   python3 tools/capture_nrf.py --device "$PORT" --sniffer "$SNIFFER" \
       --channel 11 --duration 90 --output "$capture"
   ```

3. First verify a baseline capture contains traffic with the expected gateway
   and tag. In a new capture, allow several seconds of baseline, record the
   physical output states and UTC time, then issue one normal HA command to
   the intended output. Record the observed physical result independently.
   Allow at least five seconds after completion before ending the recording.
   On an uncertain result, check the physical state before any further action.
4. Save the corresponding daemon command time, target, mask, requested bits,
   command token, attempts, successful transmissions and final status privately.
   Use the application token from the frame, never an API credential. Ledger
   completion time can lag the first transmission by seconds.
5. Set `GATEWAY` and `TARGET` to the eight wire-order hex digits for the
   current installation. Run from the repository root on the analysis machine.

   ```sh
   python3 tools/analyze_ec_relay.py "$capture" --gateway "$GATEWAY" \
       --target "$TARGET" > "$capture.json"
   ```

## Read the evidence

Check the tag and channel, then correlate each command with the ledger using
time, subject, suffix, mask, value and token. Tokens and MAC sequences wrap.
Inspect per-hop addresses, sequence, body and timing before inferring a path.
A frame addressed to the target does not establish that the target received it.

* A matching direct report near the switch but no confirmation at the hub
  warrants a second capture near the hub to check the return path.
* A report with the switch as subject and another registered switch as source
  can indicate forwarding. Compare the route fields and the destination.
  The application checksum does not protect the route header.
* A different token, a superseded request or a truncated capture window makes
  attribution uncertain. A missing frame can also be a sniffer miss.
* Compare the physical output with both traces. A matching state may have
  existed before the request. An ACK is evidence of a protocol exchange only.

In a private reference capture, frames 451–453 show a command through two
intermediate switches. Frames 448–449 and 455–456 show different single
intermediaries. Matching reports also precede those routed attempts,
so the capture does not establish when the EC decides to route. See the
[protocol notes](../analysis/protocol.md) for reverse-path observations.

## Experimental routed output

The lab tools are independent of the running daemon. Start with a valid direct
output template. `tools/ec_relay_probe.py` provides `relay_request` to replace
the immediate destination and set both route slots to the final target.
Keep the final subject, suffix, application token, mask and value intact.
Use a different token for each trial, and choose only devices registered on
the same network. The observed patterns are:

| Request flags | Forward flags | Forward destination | Route A | Route B |
| --- | --- | --- | --- | --- |
| 0x2e | 0x20 | Target | Target | Zero |
| 0x4e | 0x40 | Target | Target | Zero |

For two relays, use `two_relay_request(direct, relay, second_relay)`.
Pass the same explicit second identity to `transmit_once`. The spare installs
only its immediate destination as a temporary peer. The expected packet
sequence from original frames 451–453 is

| Sender | Immediate destination | Route A | Route B | Flags |
| --- | --- | --- | --- | --- |
| Gateway | First relay | Second relay | Target | 0x3e |
| First relay | Second relay | Target | Zero | 0x30 |
| Second relay | Target | Zero | Zero | 0x31 |

Compare the first 38 bytes of each 41-byte frame returned by
`expected_two_forwards(request)` with the corresponding observed packet.
Search each recording independently so that a missing first packet does
not hide a captured onward transmission. Use a single receiver's timestamps
for short hop intervals. The two host clocks can differ by more than the
forwarding delay even with network time synchronization.

These are captured examples. The rule for choosing the flag is unknown.
The timing trailer must be supplied before transmission. The stock phase
scheduler accepts direct templates only. A raw SEND does not stamp the phase.
Host timing derived from an observed heartbeat is approximate.

`host/livolod/relay_trial.py` exposes a bounded lab operation on a spare COD.M
radio. The helper defaults to firmware 0.12. The daemon experiment explicitly
selects 0.14 and requires bootloader 0.2. The caller supplies exclusive UART
transport, a fresh prebuilt frame and a timing callback.
The callback runs inside a one-second lease and
must reject a missed slot. The operation sends once with automatic ACKs
disabled, disarms, clears peers and verifies the result. It leaves volatile
network settings on the spare until reset. Never run this against the active
gateway. If the command or cleanup result is uncertain, stop and inspect
the spare before another attempt.

To verify outbound forwarding, use `matches_forward` with the actual first
hop and the candidate second hop on the same channel. Check their ordering
and delay using the same receiver's adapter ticks. The comparison covers
the MAC sequence, route, flags, application bytes and checksum. The last
three bytes can be independently stamped. A matching state report alone
cannot rule out the target hearing the first transmission directly.

On the return path, match native and forwarded state reports by sequence
and complete application body. Broadcast replies can produce several copies.
The isolated host classifier recognizes only explicitly observed single-relay
routes. It neither updates device state nor authorizes acknowledgments.

The analyzer lists `broadcast_return_candidates` separately. It looks for a
state broadcast followed by a gateway-directed copy on the same network with
the same body and sequence, route A set to the origin and route B cleared.
The two observed flag transitions are 0x43 to 0x42 and 0x23 to 0x22. These
pairs can occur even if the capture has no output command. Their timestamps
come from the capture file. Use adapter ticks to check short intervals when
the capture records UART delivery times.

Run the offline routing checks from the repository root with

```sh
PYTHONPATH=host:host/tests:tools python3 -m unittest test_relay_trial \
    test_ec_relay_probe test_analyze_ec_relay test_decode_ec test_relay test_device_profile
```

## Experimental confirmation on the spare radio

`host/livolod/relay_transaction.py` combines the two-relay template, single-send
guard and host matcher in `routed_output`. Supply a snapshot of registered
devices, the explicit ordered route, an unused token, the previous state
signature when known, and the timing inputs for that attempt. The caller
must own the spare UART exclusively. Use a single monotonic clock for the
command and all arrival stamps. This path does not install a daemon route,
write to HA, enable radio acknowledgments or retry a command.

The adapter must return exactly `OK TX 0`. The sender only considers reports
received after that response and less than four seconds after starting SEND.
The first qualifying report ends the transaction. A valid 0x32 report must
be addressed to the gateway, come from one of the selected registered relays,
carry the target in route A with route B clear, and match the registered
suffix, mask, requested bits and token. It must pass the application CRC and
differ from the baseline. This narrow rule excludes longer return paths and
copies forwarded by unrelated peers. A positive result is a matching state
observation. It does not authenticate the route or prove a physical transition.

`verify_two_relay_chain` in `tools/ec_relay_probe.py` independently checks
one sniffer's adapter ticks and captured bytes. Inspect each recording
separately. A receiver can miss the first transmission while recording both
forwards. Its partial trace still supports a comparison against the other
receiver. The sender can receive a valid return even when a sniffer misses
one of the packets. No sniffer observation changes a sender result.

Run the additional transaction and replay tests with

```sh
PYTHONPATH=host:host/tests:tools python3 -m unittest test_relay_transaction \
    test_relay_trial test_ec_relay_probe test_relay
```

The single-send harness timestamps UART reads on the spare host. It preserves
records read during disarm and cleanup, then drains them in order. A report
read before the positive SEND reply is conservatively excluded. Bytes
buffered by the operating system may have arrived earlier than their read
timestamp. Use the independent sniffer clocks for RF timing. The spare stays
disarmed while waiting for confirmation and sends no automatic ACK.
