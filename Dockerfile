# Stage 1: build the React app
FROM node:20-slim AS ui
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Python app serving the API and the built UI
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY backend/ backend/
COPY --from=ui /ui/dist frontend/dist

RUN useradd --system --uid 1000 app && chown -R app:app /app
USER app

WORKDIR /app/backend
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import os,urllib.request as u; u.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health')" || exit 1

# ACCESS_LOG=0 disables uvicorn's per-request access log (synchronous write on
# the event loop per request). Error logs, JSON app logs and /metrics metrics
# are unaffected. Default on.
CMD ["sh", "-c", "if [ \"$ACCESS_LOG\" = \"0\" ]; then ARGS=--no-access-log; else ARGS=--access-log; fi; exec uvicorn main:app --host 0.0.0.0 --port ${PORT} $ARGS"]