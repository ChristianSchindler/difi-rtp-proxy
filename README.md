# difi-rtp-proxy

A proxy pair that makes [DIFI](https://dificonsortium.org/) (IEEE-ISTO Std 4900-2021) streams survive real-world networks. The DIFI/UDP stream is tunneled through **RIST** (Reliable Internet Stream Transport, VSF TR-06-1) using [libRIST](https://code.videolan.org/rist/librist)'s `ristsender`/`ristreceiver`, which adds NACK-driven retransmission and a receive-side reorder buffer — so streams tolerate the jitter, reordering, and packet loss that native DIFI over UDP cannot.

Developed as part of a Guided Research at TUM on sending DIFI over long distances and the public internet.

This repository ships libRIST **v0.2.11 with an additional low-latency receiver patch** (`asap_patch.py`, env-gated via `RIST_ASAP=1`): in-order packets are released to the output immediately, and only packets behind a loss gap wait for recovery. With the variable unset, the binaries behave exactly like stock libRIST.

The tunnel is protocol-agnostic on the inside: it carries arbitrary UDP datagrams, so it also works for other continuous UDP streams.

## Architecture

![DIFI proxy architecture: digital modem and ground station connected through an RTP/RIST tunnel over a lossy long-distance IP network, with a feedback channel for retransmission requests](docs/architecture.png)

A full deployment runs one sender/receiver pair per direction (Tx and Rx). Each pair looks like this:

```
DIFI sender ── UDP ──> [ristsender] ══ RIST tunnel (unreliable network) ══> [ristreceiver] ── UDP ──> DIFI receiver
                            ^                                                     │
                            └────────────── NACK (retransmission requests) ───────┘
```

## Quick start (containers)

Build (compiles libRIST from source with the patch applied):

```bash
podman build -t difi-rtp-proxy .        # or: docker build -t difi-rtp-proxy .
```

Start the receiver first (it binds and waits for the sender). Receiver host — publish the RIST data and control ports, and deliver the output to wherever the DIFI receiver (e.g. gr-difi) is listening:

```bash
podman run -d --name rist-rx -p 5500:5500/udp -p 5501:5501/udp \
    -e RIST_ASAP=1 difi-rtp-proxy \
    ristreceiver -p main \
        -i "rist://@0.0.0.0:5500?buffer=500" \
        -o "udp://<DIFI_RECEIVER_IP>:50001"
```


Sender host — publish the ingest port the DIFI source sends to:

```bash
podman run -d --name rist-tx -p 5001:5001/udp difi-rtp-proxy \
    ristsender -p main \
        -i "udp://0.0.0.0:5001" \
        -o "rist://<RECEIVER_HOST>:5500?buffer=500"
```

Point your DIFI sender at `<sender-host>:5001` — the stream comes out at `<DIFI_RECEIVER_IP>:50001`. For a simple test, the [gr-difi](https://github.com/DIFI-Consortium/gr-difi) example flowgraphs work as sender and receiver.

RIST uses the data port and data port + 1 for control, so both 5500/udp and 5501/udp must be published on the receiver. If both containers run on the same host, `--network host` on both is a simpler alternative that avoids any UDP/NAT port-mapping quirks.

## Ports

| Port | Role                                 |
|---|--------------------------------------|
| 5001 | sender ingest (plain DIFI/UDP in)    |
| 5500 | RIST data                            |
| 5501 | RIST control (RTCP/NACK)             |
| 50001 | receiver output (plain DIFI/UDP out) |

## Tuning

- **`buffer=` is the recovery window in milliseconds** (set it identically on both ends). It must be large enough for a retransmission to arrive: as a rule of thumb use several times the path round-trip time. Too small and losses cannot be recovered; larger values only add latency to packets that actually need recovery (with `RIST_ASAP=1`) or to all packets (stock behavior).
- **`RIST_ASAP=1`** (receiver container) enables the low-latency patch: in-order packets are forwarded immediately instead of waiting out the buffer, which reduces the median end-to-end latency to roughly the path delay while keeping full retransmission protection. Unset it to get stock libRIST timing.
- **High sample rates need large socket buffers**: the kernel caps UDP socket buffers at `net.core.rmem_max` / `wmem_max`. For tens of Mbit/s over paths with delay, raise the caps on both hosts: `sysctl -w net.core.rmem_max=134217728 net.core.wmem_max=134217728`.
- **Firewalls**: only the sender → receiver direction needs to be reachable; NACKs travel back on the same flow, so a stateful firewall on the sender side is sufficient (data must flow *out* of the restricted site). Note that libRIST opens its sockets at startup — if the receiver fails with socket errors in a restrictive rootless-container environment, try `--network host` or a privileged container.

## License

This project is licensed under the [BSD 2-Clause License](LICENSE); a copy is installed in the image at `/usr/local/share/doc/difi-rtp-proxy/LICENSE`.

The container image builds and contains [libRIST](https://code.videolan.org/rist/librist), which is © VideoLAN and librist authors and also licensed under BSD-2-Clause; its license text is installed in the image at `/usr/local/share/doc/librist/COPYING`.
