# --- builder stage: compile native dependencies ---
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libffi-dev \
    libjpeg62-turbo-dev \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --prefix=/install -r requirements.txt

# --- helper stage: setuid network helpers (Rust) ---
# Runs on the build platform and cross-compiles, so the arm images do not
# build Rust under QEMU. Debian 13 matches the runtime glibc.
FROM --platform=$BUILDPLATFORM rust:1.100.1-slim-trixie@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578 AS helpers
ARG TARGETPLATFORM
WORKDIR /src
COPY tools/network-helpers/ .
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    set -eu; \
    case "$TARGETPLATFORM" in \
        linux/amd64) target=x86_64-unknown-linux-gnu arch=amd64 ;; \
        linux/arm64) target=aarch64-unknown-linux-gnu arch=arm64 ;; \
        linux/arm/v7) target=armv7-unknown-linux-gnueabihf arch=armhf ;; \
        *) echo "unsupported platform: $TARGETPLATFORM" >&2; exit 1 ;; \
    esac; \
    linker=cc; \
    if [ "$arch" != "$(dpkg --print-architecture)" ]; then \
        gnu="$(echo "$target" | sed 's/-unknown//; s/^armv7/arm/')"; \
        apt-get update; \
        apt-get install -y --no-install-recommends \
            "gcc-$(echo "$gnu" | tr _ -)" "libc6-dev-$arch-cross"; \
        rm -rf /var/lib/apt/lists/*; \
        rustup target add "$target"; \
        linker="$gnu-gcc"; \
    fi; \
    cargo build --release --locked --target "$target" \
        --config "target.$target.linker=\"$linker\""; \
    mkdir /out; \
    cp "target/$target/release/docsight-icmp-helper" \
       "target/$target/release/docsight-traceroute-helper" /out/

# --- runtime stage: slim final image ---
FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e
WORKDIR /app

COPY --from=builder /install /usr/local
COPY --from=helpers /out/ /usr/local/bin/

# Keep elevated privileges scoped to the dedicated ICMP helper.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libjpeg62-turbo \
    && chown root:root /usr/local/bin/docsight-icmp-helper \
    && chmod 4755 /usr/local/bin/docsight-icmp-helper \
    && chown root:root /usr/local/bin/docsight-traceroute-helper \
    && chmod 4755 /usr/local/bin/docsight-traceroute-helper \
    && rm -rf /var/lib/apt/lists/*

RUN adduser --disabled-password --gecos "" --uid 1000 appuser && \
    mkdir -p /data/modules /modules && \
    chown -R appuser:appuser /data /modules
COPY app/ ./app/
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
# VERSION changes on every CI build (it contains the run number). Declare and
# write it last so it does not invalidate the cached layers above, especially
# the apt-get layer that runs under QEMU for the arm platforms.
ARG VERSION=dev
RUN echo "${VERSION}" > /app/VERSION
HEALTHCHECK --interval=60s --timeout=5s --retries=3 \
    CMD ["python", "-m", "app.healthcheck"]
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "app.main"]
