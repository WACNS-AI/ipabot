# Bot: talks to the local Bot API server, never runs the patching tool. linux/arm64 only.
FROM python:3.13.18-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

COPY bot/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.lock && rm /tmp/requirements.lock

COPY common /app/common
COPY bot /app/bot
RUN python -m compileall -q /app

ENV PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# uid 101 is the Bot API server's user: the bot must read and delete the files it downloads.
USER 101:101
WORKDIR /app
CMD ["python", "-m", "bot.main"]
