# difi-rtp-proxy — libRIST tools (ristsender/ristreceiver) built from source
# with the ASAP low-latency receiver patch (see asap_patch.py).
#
# Runtime behaviour is selected per container with the env var RIST_ASAP:
#   RIST_ASAP=1  ristreceiver releases in-order packets immediately; only
#                packets behind a loss gap wait (bounded by buffer= as usual)
#   unset / 0    binaries behave exactly like stock libRIST v0.2.11
#
# Build:  podman build -t difi-rtp-proxy .

FROM debian:trixie-slim AS build
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      build-essential meson ninja-build pkg-config curl ca-certificates python3 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL -o librist.tar.gz \
      https://code.videolan.org/rist/librist/-/archive/v0.2.11/librist-v0.2.11.tar.gz \
 && tar xzf librist.tar.gz
COPY asap_patch.py .
RUN python3 asap_patch.py librist-v0.2.11/src/rist-common.c
# use_mbedtls=false: no PSK/encryption needed; cJSON falls back to the
# vendored copy automatically
RUN cd librist-v0.2.11 \
 && meson setup build --prefix=/usr/local -Duse_mbedtls=false -Dtest=false \
 && ninja -C build \
 && ninja -C build install \
 && install -Dm644 COPYING /usr/local/share/doc/librist/COPYING

FROM debian:trixie-slim
COPY --from=build /usr/local /usr/local
COPY LICENSE /usr/local/share/doc/difi-rtp-proxy/LICENSE
RUN ldconfig
WORKDIR /app
