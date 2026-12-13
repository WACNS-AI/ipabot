# Worker: runs cyan on one job at a time. linux/arm64 only (built on the server).
FROM python:3.13.18-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

# cyan needs `ar` (binutils) and `tar`; `zip`/`unzip` are optional but handle odd file names better.
# libllvm14: cyan's bundled aarch64 `lipo` links against libLLVM-14.so.1 (without it -q/thin fails).
# xz-utils, zstd, bzip2: tar needs them for .deb data members compressed as .xz/.lzma, .zst or .bz2.
# Without them cyan silently injected nothing from such .debs (found 2026-12-13 with a real .lzma tweak).
RUN apt-get update \
 && apt-get install -y --no-install-recommends binutils unzip zip libllvm14 xz-utils zstd bzip2 \
 && rm -rf /var/lib/apt/lists/*

# LIEF 0.15.1 is required on aarch64: newer LIEF produces broken IPAs (pyzule-rw issue #13).
COPY worker/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock

# cyan, pinned to a commit and checked by hash. It has no dependencies and no build step,
# so the package folders are copied in rather than built with setuptools.
ARG CYAN_COMMIT=740d3716dcd98c20c000f12cdb88f1f0b2a533a4
ADD --checksum=sha256:0804a8e741322dcab245323ffc1f589b41fcace5398c6efde4b5bfb275a1fd17 \
    https://github.com/asdfzxcvbn/pyzule-rw/archive/${CYAN_COMMIT}.tar.gz /tmp/cyan.tar.gz
RUN mkdir -p /opt/cyan /tmp/cyan-src \
 && tar -xzf /tmp/cyan.tar.gz -C /tmp/cyan-src --strip-components=1 \
 && cp -r /tmp/cyan-src/cyan /tmp/cyan-src/cgen /tmp/cyan-src/LICENSE /opt/cyan/ \
 && chmod 0755 /opt/cyan/cyan/tools/Linux/aarch64/* \
 && rm -rf /tmp/cyan.tar.gz /tmp/cyan-src \
 && printf '#!/bin/sh\nPYTHONPATH=/opt/cyan exec python -m cyan "$@"\n' > /usr/local/bin/cyan \
 && chmod 0755 /usr/local/bin/cyan \
 && python -m compileall -q /opt/cyan

# Fail the build, not a user's job, if a native piece is broken on this architecture.
RUN T=/opt/cyan/cyan/tools/Linux/aarch64 \
 && python -c "import lief, PIL; assert lief.parse('/opt/cyan/cyan/extras/Cephei.framework/Cephei') is not None" \
 && $T/lipo -info /opt/cyan/cyan/extras/Cephei.framework/Cephei \
 && $T/otool -l /opt/cyan/cyan/extras/Cephei.framework/Cephei > /dev/null \
 && xz --version > /dev/null && zstd --version > /dev/null && command -v bzip2 > /dev/null \
 && cyan --version

COPY common /app/common
COPY worker /app/worker
RUN python -m compileall -q /app

ENV PYTHONPATH=/app:/opt/cyan \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Same uid as the Bot API server's user, so all three containers share file ownership.
USER 101:101
WORKDIR /app
CMD ["python", "-m", "worker.run"]
