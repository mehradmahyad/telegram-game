FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

# Ranked-points file. On hosts with a persistent disk/volume, point
# DATA_PATH at the mounted path (see README.md); otherwise it lives in
# the container and resets when the container is replaced.
ENV PORT=8765 \
    HOST=0.0.0.0 \
    DATA_PATH=/app/data.json

EXPOSE 8765

# Plain HTTP health check on / (WebSocket upgrades on / still work).
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT','8765'), timeout=4)" || exit 1

CMD ["python", "server.py"]
