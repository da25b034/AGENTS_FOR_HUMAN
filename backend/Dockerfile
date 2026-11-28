FROM node:22-alpine AS frontend
WORKDIR /build
COPY frontend/ ./
RUN node build.mjs

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home rescue && mkdir var && chown rescue var
COPY backend/ backend/
COPY --from=frontend /build/dist frontend/dist
USER rescue
EXPOSE 8000
CMD ["uvicorn","backend.main:app","--host","0.0.0.0","--port","8000"]
