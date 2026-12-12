# syntax=docker/dockerfile:1
# Exact patch + Debian release, pinned by digest (the tag's multi-arch index), so every build
# starts from the same bytes. Dependabot moves tag and digest together; Debian fixes newer
# than this digest come from the `apt-get upgrade` below.
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# Timezone for the schedule library to fire at the right local time.
# Override at run-time with -e TZ=America/New_York if you want to
# avoid baking it into the image.
ENV TZ=America/New_York \
    PYTHONUNBUFFERED=1

# `upgrade` takes Debian security fixes newer than the base tag. No curl: the healthcheck
# uses Python, and curl_cffi bundles its own libcurl.
RUN apt-get update \
 && apt-get upgrade -y \
 && apt-get install -y --no-install-recommends tzdata \
 && ln -fs /usr/share/zoneinfo/${TZ} /etc/localtime \
 && dpkg-reconfigure -f noninteractive tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# uv.lock pins every library version, so a rebuild never pulls new ones. uv installs them
# straight into the system interpreter (/usr/local, where pip used to put them) and is only
# mounted for this step, so the image doesn't carry it. --frozen fails the build if
# uv.lock is out of date with pyproject.toml; --no-dev keeps lint tools out. Nothing runs pip
# in the image, so the base image's copy (and its advisories) is removed.
ENV UV_PROJECT_ENVIRONMENT=/usr/local \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync --frozen --no-dev --no-install-project \
 && uv pip uninstall --python /usr/local/bin/python pip

COPY daily_report ./daily_report
COPY examples ./examples
COPY README.md DEPLOYMENT.md TODO.md ./

# Run unprivileged. The app only needs outbound TCP (printer :9100, APIs) and :8080; its home
# dir holds the matplotlib/yfinance caches, and /app stays root-owned and read-only to it.
RUN useradd --system --create-home --uid 10001 --user-group app
USER app

# HTTP API
EXPOSE 8080

# Health check hits the /health endpoint
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=4).read()"]

# Default to running the long-lived service. Override with
#   docker run ... python -m daily_report.cli report
# to do a one-shot print.
CMD ["python", "-m", "daily_report.cli", "service"]
