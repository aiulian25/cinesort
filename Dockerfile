# CineSort Docker Container
# Professional media file organizer with TMDb and TVmaze integration
# Access via web browser at http://localhost:8888
#
# Python version: override at build time with --build-arg PYTHON_VERSION=3.12
# Supported range: 3.11 – 3.13  (3.11 is the tested default)

ARG PYTHON_VERSION=3.11
FROM python:${PYTHON_VERSION}-slim
RUN python -c "import sys; sys.exit(sys.version_info < (3, 11))"

# Version comes from app/__init__.py via the npm docker:build / docker:release
# scripts (--build-arg APP_VERSION=$npm_package_version). A plain `docker build .`
# is labelled "dev" rather than a stale release number; the RUN check below
# refuses any non-dev label that disagrees with the code being copied in.
ARG APP_VERSION=dev

LABEL maintainer="CineSort <app@cinesort.local>"
LABEL description="Professional media file organizer with smart metadata matching"
LABEL version="${APP_VERSION}"

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CINESORT_HOST=0.0.0.0 \
    CINESORT_PORT=8888 \
    CINESORT_DATA_DIR=/data \
    PUID=1000 \
    PGID=1000

# Install system dependencies.
# `upgrade` picks up security fixes released after the base image was cut —
# without it the image ships whatever CVEs the tag froze in (e.g. the
# util-linux family), even though Debian has already published the fix.
RUN apt-get update && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        gosu \
    && rm -rf /var/lib/apt/lists/*

# NOT installed here: libchromaprint-tools (fpcalc), the local half of
# acoustic identification (FEAT-011). It was measured in full before being
# refused, and all three costs are paid by every user for a feature that is
# off by default and needs an AcoustID key they register themselves:
#
#   * 204 MB of image (measured: 284 MB -> 488 MB). Debian's fpcalc links the
#     FFmpeg decoding libraries dynamically, which is 109 packages.
#   * GPL-2+ binaries in an otherwise MIT image. Verified rather than assumed:
#     the shipped libavcodec.so.61 records --enable-gpl in its build
#     configuration. Anyone redistributing the image would redistribute those
#     with it.
#   * 85 more HIGH/CRITICAL CVEs, none of them fixed upstream (49 -> 134,
#     measured with trivy). They are in libavcodec/libavformat/libavutil —
#     media-codec parsers, reading files the user points them at.
#
# Upstream's 5 MB static fpcalc avoids the size but not the licence: it links
# FFmpeg statically, which adds a relinking obligation a distro package does
# not have.
#
# So CineSort detects fpcalc at runtime and says exactly what is missing. To
# add it, build a one-line derived image (see "Identify from audio" in
# README.md) or mount a binary and point CINESORT_FPCALC at it. Same reasoning
# keeps ffmpeg itself out: that one takes the image to 895 MB.

# Create application directory
WORKDIR /app

# Copy requirements first for better layer caching
COPY requirements.txt requirements.lock ./

# Install from the LOCK, not the requirements: requirements.txt pins the four
# direct dependencies and leaves eighteen transitive ones to whatever the
# resolver feels like on the day, so two builds of the same tag shipped
# different code. --require-hashes additionally refuses anything whose bytes
# are not one of the artifacts PyPI published for that version — it fails the
# build rather than installing a substituted file. Regenerate the lock with
# tools/gen_requirements_lock.py after touching requirements.txt.
#
# Then drop the packaging tools. setuptools and wheel are build-time only —
# nothing in the app imports them at runtime — but the base image's copies
# (and setuptools' vendored jaraco.context) keep showing up as HIGH findings.
# Removing them is strictly safer than shipping unused vulnerable code.
RUN pip install --no-cache-dir --require-hashes -r requirements.lock && \
    pip uninstall -y setuptools wheel

# Copy application code
COPY app/ ./app/

# The image label is metadata a user (and `docker inspect`) trusts; fail the
# build rather than ship one that disagrees with the code above it.
RUN [ "$APP_VERSION" = "dev" ] || \
    python -c "import sys, app; sys.exit(0 if app.__version__ == '$APP_VERSION' else 1)" || \
    { echo "APP_VERSION=$APP_VERSION does not match app/__init__.py"; exit 1; }

# The privilege-drop contract, in one place because it is easy to read this
# image as root-by-default and conclude the wrong thing:
#
#   * there is NO `USER` directive on purpose. The entrypoint starts as root,
#     because only root can set this account's ids to the PUID/PGID an
#     operator asked for, and then drops to it with gosu — which execs, so
#     the app is still PID 1 and still receives signals.
#   * PUID/PGID must be numeric and non-zero. docker-entrypoint.sh refuses
#     anything else before it touches the filesystem, so "runs as a non-root
#     user" is a property of the image rather than of the compose file. The
#     one documented exception is CINESORT_ALLOW_ROOT=1.
#   * starting the container with an explicit `user:` is supported. The
#     entrypoint notices it cannot change identity, says PUID/PGID do not
#     apply, and checks the state directory is writable by whoever it is.
#   * it never chowns the volume recursively. Only the state directory, its
#     private directories, known stores and locks. Other volume contents are
#     theirs.
RUN groupadd -g 1000 cinesort && \
    useradd -u 1000 -g cinesort -s /bin/bash -m cinesort && \
    mkdir -p /data /media && \
    chown -R cinesort:cinesort /app /data /media

# Copy entrypoint script
COPY docker-entrypoint.sh /usr/local/bin/
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Expose web UI port
EXPOSE 8888

# Health check - verify API is responding. Shell form: ${CINESORT_PORT} is
# expanded by /bin/sh at CHECK time, so the probe follows a custom port.
# /api/health, not /: it answers with two words instead of the whole UI, and
# it is the one endpoint served without the API token — to loopback only, which
# is where this probe runs. Nothing in its answer is useful to anyone else.
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:${CINESORT_PORT:-8888}/api/health || exit 1

# Only /data, which is state this image owns and must persist. /media is NOT
# declared: a VOLUME there makes Docker create an anonymous volume at /media on
# every run even when nobody mounted anything, which leaves dangling volumes
# behind and — because the kernel then reports /media as a mountpoint — made
# the whole parent a browsable root again instead of the library the user
# actually mounted under it (app/core/scope.py). The directory is created
# above, so `-v /srv/tv:/media/tv` still works, and mounting your library AT
# /media still makes /media your root, because then you did mount it.
VOLUME ["/data"]

# Set entrypoint
ENTRYPOINT ["docker-entrypoint.sh"]

# Default command. If this line changes, update the exact-match string in
# docker-entrypoint.sh that rewrites it to honor CINESORT_HOST/CINESORT_PORT.
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8888"]
