FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/mercuryvapors/butlarr" \
      org.opencontainers.image.description="Audit a media library against a strict standard"

RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY butlarr.py butlarr_web.py config.example.yaml entrypoint.sh ./
COPY templates/ ./templates/
RUN chmod +x /app/entrypoint.sh

# The app runs as this user (Unraid's nobody:users by default).
# The entrypoint starts as root only to make /config writable, then drops to it.
ENV PYTHONUNBUFFERED=1 \
    PUID=99 \
    PGID=100

EXPOSE 8181

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["--config", "/config/config.yaml", "serve", "--host", "0.0.0.0", "--port", "8181"]
