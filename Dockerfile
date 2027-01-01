FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=10000

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN python -m pip install --upgrade pip setuptools wheel \
    && python -m pip install -r requirements.txt

COPY main.py ./main.py
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /tmp/ta_te_dubber /var/data \
    && chown -R appuser:appuser /app /tmp/ta_te_dubber /var/data
USER appuser

EXPOSE 10000
CMD ["python", "main.py"]
