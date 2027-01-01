FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WORK_DIR=/app/data/jobs

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --upgrade pip \
    && pip install -r requirements.txt

COPY bot.py .

RUN mkdir -p /app/data/jobs \
    && useradd --create-home --uid 10001 botuser \
    && chown -R botuser:botuser /app

USER botuser

CMD ["python", "-u", "bot.py"]
