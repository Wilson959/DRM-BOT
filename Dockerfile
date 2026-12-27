FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RENDER_STORE_DIR=/var/data/nf_store \
    CHECKER_THREADS=32

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    unzip \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY nf_checker_orig.py bot.py ./

RUN mkdir -p /app/uploads /app/work /var/data/nf_store

CMD ["python", "-u", "bot.py"]
