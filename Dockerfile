# EZVIZ HP7 -> two-way RTSP/ONVIF bridge (gst-rtsp-server with ONVIF backchannel).
# Multi-arch: debian packages only + pure-python device libs (amd64, arm64).
#   docker buildx build --platform linux/amd64,linux/arm64 -t ghcr.io/invy55/ezviz-hp7-bridge .
# The device libs are git-cloned at build time (pinned by SHA), so the build needs GitHub reachable.

# ---- stage 1: fetch the pinned device libraries ----
FROM debian:trixie-slim AS libs
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# pyezvizapi: RenierM26 fork (Apache-2.0) - pure-python HcNetSDK LAN client + talk
ARG PYEZVIZ_REPO=https://github.com/RenierM26/pyEzvizApi.git
ARG PYEZVIZ_SHA=2f599e416f8838d3da2f0b40692af93cc0d3a4e1
# pylocalapi: Bobsilvio/ezviz_hp7 (MIT) - IDMX local-stream demux (lives under custom_components/)
ARG PYLOCAL_REPO=https://github.com/Bobsilvio/ezviz_hp7.git
ARG PYLOCAL_SHA=d14de4b05f0888e37b1c35d618e6bedee7e26183
RUN git clone "$PYEZVIZ_REPO" /b/pyez && git -C /b/pyez checkout "$PYEZVIZ_SHA" \
 && git clone "$PYLOCAL_REPO" /b/local && git -C /b/local checkout "$PYLOCAL_SHA" \
 && mkdir -p /out/licenses \
 && cp -r /b/pyez/pyezvizapi /out/pyezvizapi \
 && cp -r /b/local/custom_components/ezviz_hp7/pylocalapi /out/pylocalapi \
 && cp /b/pyez/LICENSE /out/licenses/pyezvizapi-RenierM26-Apache-2.0.txt \
 && cp /b/local/LICENSE /out/licenses/pylocalapi-ezviz_hp7-MIT.txt

# ---- stage 2: runtime (no git) ----
FROM debian:trixie-slim
ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-gi \
        gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gir1.2-gst-rtsp-server-1.0 \
        gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
        ffmpeg \
        python3-pip python3-cryptography python3-requests \
        python3-xmltodict python3-paho-mqtt \
        ca-certificates tini \
    && pip3 install --no-cache-dir --break-system-packages pycryptodome \
    && rm -rf /var/lib/apt/lists/*

# device libraries from stage 1 with their license texts, then our code
COPY --from=libs /out/ /app/lib/
COPY ezcommon.py pull.py pull_es.py talk_sink.py bridge.py /app/
# the helper command and its tools
COPY helpers/ /app/helpers/
RUN chmod +x /app/helpers/helper && ln -s /app/helpers/helper /usr/local/bin/helper \
 && mkdir -p /data

# /app on PYTHONPATH so helpers/ (sys.path[0] = /app/helpers) can import /app/ezcommon.py too
ENV PYTHONPATH=/app/lib:/app \
    PYTHONUNBUFFERED=1
WORKDIR /app
# fail the build if the pinned pylocalapi lacks what pull.py needs
RUN python3 -c "import pull"
EXPOSE 8554
# /data: device code and quality backups, mount a volume here to keep them
VOLUME /data
# bridge by default, or any command instead: docker compose run --rm ezviz-bridge helper get-code ...
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python3", "/app/bridge.py"]
