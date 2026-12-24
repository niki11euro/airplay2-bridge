# Linux ARM64. Use the same pinned Debian/Python base for both stages.
FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS base
FROM base AS audio-build
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates build-essential autoconf automake libtool pkg-config patch \
        libpopt-dev libconfig-dev libssl-dev libsodium-dev libplist-dev libplist-utils \
        libgcrypt20-dev uuid-dev xxd libavutil-dev libavcodec-dev libavformat-dev \
        libswresample-dev patchelf \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /input
COPY inputs/build.sh inputs/fetch.py inputs/SHA256SUMS ./
COPY THIRD_PARTY.md ./
RUN python fetch.py . && sha256sum --check SHA256SUMS && sh ./build.sh

FROM base AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /opt/bridge
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check --only-binary=:all: --require-hashes -r requirements.txt \
    && python -m pip check
RUN python -c "from aiosendspin.server import SendspinServer; import av, numpy; from PIL import Image"
COPY --from=audio-build /out/ /opt/
RUN /opt/ma-airplay2/bin/shairport-sync --version && /opt/ma-airplay2/bin/nqptp -V
COPY blockaudio.py blockclock.py migration.py ./
COPY ui/app.js ui/index.html ui/meter.js ui/style.css ui/walk-session.js ui/walk.js ./ui/
COPY experimental/__init__.py experimental/audio.py experimental/dlna_control.py experimental/relay.py experimental/companion.py ./experimental/
COPY timeline.py panel.py livestream.py buffer_guard.py advertise.py receiver.py bridge.py controls.py vban.py ./
COPY directclock.py directecho.py directmanager.py directnetwork.py directradio.py directroom.py ./
RUN python -c "import directnetwork, directmanager, directroom, directclock, directecho, directradio, panel, blockclock, blockaudio, timeline, livestream, buffer_guard, bridge, controls, receiver, advertise, vban"
RUN python -c "from aiosendspin.client import SendspinClient; from experimental import audio, dlna_control, relay, companion; p = audio.Packetizer('mp3'); p.feed(0, bytes(4 * 1152)); assert p.finish()"
CMD ["sh", "-ec", "python -u migration.py && exec python -u bridge.py"]
