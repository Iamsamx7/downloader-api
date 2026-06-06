# Video Downloader API container.
# Bundles ffmpeg (needed to merge video+audio and extract mp3).
FROM python:3.12-slim

# ffmpeg for merging/extraction; ca-certificates for HTTPS.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# Single worker: the job store is in-process. Concurrency is handled by the
# app's own thread pool (MAX_CONCURRENT), not by uvicorn workers.
# Honour $PORT if the host injects one (Render, etc.), else default to 8000.
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
