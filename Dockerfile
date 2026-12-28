# Monolithic Dockerfile for EasyProxy
# Optimized EasyProxy runtime
# Compatible with AMD64 and ARM64 (Oracle VPS)

# Trawl provider image (Bun + Camoufox). The EasyStreams overlay applies the
# proxy-bound Tier 1 replay patches; Trawl's /v1 adapter filename is upstream.
ARG TRAWL_IMAGE=ghcr.io/germondai/trawl:2.0.1

FROM node:26-bookworm-slim AS nodebin

FROM ${TRAWL_IMAGE} AS trawl
ARG TRAWL_OVERLAY_COMMIT=e77693be914fd69c04a33359e5d36f6f6d355c53
RUN set -eux; \
    base="https://raw.githubusercontent.com/realbestia1/trawl/${TRAWL_OVERLAY_COMMIT}/deploy/easystreams"; \
    curl -fsSL "$base/orchestrator.ts" -o /app/packages/tiers/src/orchestrator.ts; \
    curl -fsSL "$base/types-index.ts" -o /app/packages/types/src/index.ts; \
    curl -fsSL "$base/validation.ts" -o /app/apps/api/src/validation.ts; \
    curl -fsSL "$base/flaresolverr.ts" -o /app/apps/api/src/adapters/flaresolverr.ts; \
    curl -fsSL "$base/detect.ts" -o /app/packages/tiers/src/utils/detect.ts

FROM python:3.12-slim-bookworm

# 1. Environment Settings
WORKDIR /app
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    jq \
    wireguard-tools \
    tor \
    tor-geoipdb \
    tar \
    nodejs \
    npm \
    node-undici \
    netcat-openbsd \
    procps \
    ffmpeg \
    fonts-dejavu \
    dumb-init \
    ca-certificates \
    libatomic1 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libatspi2.0-0 \
    libcairo2 \
    libcairo-gobject2 \
    libdbus-1-3 \
    libdbus-glib-1-2 \
    libfontconfig1 \
    libgdk-pixbuf-2.0-0 \
    libglib2.0-0 \
    libgtk-3-0 \
    libnspr4 \
    libnss3 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libx11-6 \
    libx11-xcb1 \
    libxcb1 \
    libxcb-shm0 \
    libxcomposite1 \
    libxcursor1 \
    libxdamage1 \
    libxext6 \
    libxfixes3 \
    libxi6 \
    libxrandr2 \
    libxrender1 \
    libxss1 \
    libxtst6 \
    libdrm2 \
    libgbm1 \
    libasound2 \
    fonts-liberation \
    libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

# Debian bookworm ships Node 18; happy-dom requires >= 20 and the runners
# rely on modern ESM behaviour. Use the official Node 26 binary (Node 22 is
# also blocked by some providers' TLS fingerprint checks).
COPY --from=nodebin /usr/local/bin/node /usr/local/bin/node
COPY --from=nodebin /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && node --version

# Trawl (Bun + Camoufox) is bundled in the image and started on-demand by services/trawl.py.
COPY --from=trawl /usr/local/bin/bun /usr/local/bin/bun
COPY --from=trawl /opt/trawl-waf /opt/trawl-waf
COPY --from=trawl /opt/powsolve /opt/powsolve
COPY --from=trawl /opt/camoufox /opt/camoufox
COPY --from=trawl /opt/trawl-geoip.mmdb /opt/trawl-geoip.mmdb
COPY --from=trawl /opt/trawl-browser-cache /opt/trawl-browser-cache
COPY --from=trawl /opt/trawl-fpgen /opt/trawl-fpgen
COPY --from=trawl /app /opt/trawl

# WARP config generator and stable userspace SOCKS5 relay.
# The generator is pinned so image rebuilds remain reproducible. It is used
# only on first startup when /data/warp.conf does not exist.
ARG WARP_GENERATOR_COMMIT=d4616f154d654d5c159c193432159240c96614bb
ARG WIREPROXY_VERSION=1.1.3
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) wireproxy_arch="amd64" ;; \
        arm64) wireproxy_arch="arm64" ;; \
        armhf) wireproxy_arch="arm" ;; \
        *) echo "Unsupported architecture for wireproxy: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fL "https://raw.githubusercontent.com/lanrat/wireguard-warp-generator/${WARP_GENERATOR_COMMIT}/scripts/warp-register.sh" -o /usr/local/bin/warp-register; \
    chmod 700 /usr/local/bin/warp-register; \
    curl -fL "https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/wireproxy_linux_${wireproxy_arch}.tar.gz" -o /tmp/wireproxy.tar.gz; \
    curl -fL "https://github.com/windtf/wireproxy/releases/download/v${WIREPROXY_VERSION}/checksums.txt" -o /tmp/wireproxy.checksums; \
    checksum="$(awk -v asset="wireproxy_linux_${wireproxy_arch}.tar.gz" '$2 == asset { print $1 }' /tmp/wireproxy.checksums)"; \
    test -n "$checksum"; \
    printf '%s  /tmp/wireproxy.tar.gz\n' "$checksum" | sha256sum -c -; \
    tar -xzf /tmp/wireproxy.tar.gz -C /usr/local/bin wireproxy; \
    chmod +x /usr/local/bin/wireproxy; \
    rm -f /tmp/wireproxy.tar.gz /tmp/wireproxy.checksums; \
    mkdir -p /etc/wireguard

# Pre-installed cloudflared binary for instant Quick/Named tunnels (SHA256-verified).
ARG CLOUDFLARED_VERSION=2026.11.2
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) cf_asset="cloudflared-linux-amd64"; cf_sha="56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf" ;; \
        arm64) cf_asset="cloudflared-linux-arm64"; cf_sha="04a7b7f08bce85d56b26ffe1fdbfbb21a074495a363d16f0783c40e25b5c5281" ;; \
        armhf) cf_asset="cloudflared-linux-armhf"; cf_sha="ab8dda127892266ef25d9787ea43be2314832204e2e32272901ae36010454684" ;; \
        *) echo "Unsupported architecture for cloudflared: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fL "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/${cf_asset}" -o /usr/local/bin/cloudflared; \
    printf '%s  /usr/local/bin/cloudflared\n' "$cf_sha" | sha256sum -c -; \
    chmod +x /usr/local/bin/cloudflared

# 2. EasyProxy Dependencies
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# 3. Environment Settings
ENV PYTHONPATH=/app

# Copia esplicita
COPY . .

# Windows checkouts may carry CRLF into shell scripts; Linux must execute LF.
RUN sed -i 's/\r$//' entrypoint.sh scripts/wireproxy_ctl.sh

# Node's ESM resolver does not search Debian's global module directory for a
# bare import. Expose the apt-installed undici package from the app module
# tree so the VidFast runner can use HTTP ProxyAgent when WARP is selected.
RUN npm install --no-cache --no-save --prefix /app happy-dom@20.10.6

RUN mkdir -p /app/node_modules \
    && ln -s /usr/share/nodejs/undici /app/node_modules/undici

RUN chmod +x entrypoint.sh scripts/wireproxy_ctl.sh

# 5. Metadata & Ports
LABEL org.opencontainers.image.title="EasyProxy Monolith"
LABEL org.opencontainers.image.description="All-in-one HLS Proxy with integrated CF Turnstile Solver"
EXPOSE 7860
VOLUME ["/data"]

# 6. Execution
ENTRYPOINT ["/bin/bash", "/app/entrypoint.sh"]
