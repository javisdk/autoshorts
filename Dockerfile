FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AUTOSHORTS_HOST=0.0.0.0 \
    AUTOSHORTS_PORT=8790 \
    AUTOSHORTS_DATA=/data

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY tests/ ./tests/

RUN useradd --create-home --uid 10001 autoshorts \
    && mkdir -p /data \
    && chown -R autoshorts:autoshorts /app /data

USER autoshorts

EXPOSE 8790

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8790/api/health', timeout=3)"

CMD ["python", "-m", "app"]
