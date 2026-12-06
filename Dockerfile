ARG UBUNTU_VERSION="24.04"
FROM ubuntu:${UBUNTU_VERSION} AS builder

WORKDIR /pigbot

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

RUN apt-get update && apt-get install -y --no-install-recommends build-essential gcc git python3 && \
    rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

FROM ubuntu:${UBUNTU_VERSION} AS build-image

WORKDIR /pigbot

COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv

# deno is the JavaScript runtime yt-dlp needs for youtube extraction
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl unzip python3 ffmpeg && \
    curl -fsSL "https://github.com/denoland/deno/releases/latest/download/deno-$(uname -m)-unknown-linux-gnu.zip" -o /tmp/deno.zip && \
    unzip /tmp/deno.zip -d /usr/local/bin && \
    rm /tmp/deno.zip && \
    deno --version && \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /pigbot/.venv /pigbot/.venv
COPY ./app/ ./app/
COPY pyproject.toml uv.lock ./

ENV PATH="/pigbot/.venv/bin:$PATH"

RUN useradd --create-home appuser && \
    mkdir -p /pigbot/app/downloads && \
    chown -R appuser:appuser /pigbot
USER appuser

WORKDIR /pigbot/app
ENTRYPOINT ["python3", "main.py"]
