FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    RENDER_STORE_DIR=/var/data/nf_store \
    CHECKER_THREADS=32

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    unzip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m venv /opt/venv \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY *.py ./

RUN mkdir -p /app/uploads /app/work /var/data/nf_store

CMD ["python", "-u", "bot.py"]
