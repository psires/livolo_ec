Livolo EC 0.5.3 is a software-only maintenance release. It includes daemon
0.14.2 and client 0.5.3. Radio compatibility stays at 0.13, UART at 3 and
the native API at 1. No radio payload or bootloader is included.

### Changes

- Recognize two additional switch signatures, including a one-gang staircase
  switch. Each signature uses the existing output model. Multi-way behavior
  remains unqualified.
- Re-pair a registered switch from HA by name and ID while retaining its
  outputs and device record. Inspect pairing progress, transmission results
  and failed confirmations in the native API.
- Recover from connection and name resolution failures in HA without
  replaying commands. The integration isolates network sessions per hub.
- Dynamic first-hop selection and relay-aware confirmations remain
  [experimental](https://github.com/psires/livolo_ec/blob/standalone-0.5.3/docs/RELAY_CAPTURE.md).
  They require a separate, explicitly invoked lab process and a spare TI
  running 0.14. Normal Web, HA and MQTT controls continue to use direct routing.

### Install or upgrade

Verify the download against SHA256SUMS. For standalone installations, see the
[Linux guide](https://github.com/psires/livolo_ec/blob/standalone-0.5.3/host/release/README.md).
The supported standalone and HA app images target Linux ARM64. The AMD64
preview is separate.

Finish active pairing and maintenance jobs. Back up configuration, database
and trusted local catalogs before replacing software. Keep the existing
mounts and network identity. Run only one daemon on the adapter. Retain the
previous software and backup for rollback. The shipped catalog remains empty.
Software installation does not flash a radio.
