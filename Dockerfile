# Build the TypeScript UI, then serve it with the stdlib API server.
FROM node:22-alpine AS ui
WORKDIR /ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY ui/ ./
RUN npm run build

FROM python:3.13-alpine
WORKDIR /app
COPY viewer.py ./
COPY --from=ui /ui/dist ./ui/dist
# 0.0.0.0 inside the container only; docker-compose.yml publishes the port on 127.0.0.1
ENV HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1
CMD ["python", "viewer.py"]
