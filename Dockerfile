FROM python:3.15-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src/ ./
ARG REVISION=local
LABEL org.opencontainers.image.revision=$REVISION
ENV BUILD_REVISION=$REVISION
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
HEALTHCHECK --interval=15s --timeout=6s --start-period=60s --retries=3 CMD ["python", "-m", "soul_search.health"]
CMD ["python", "-m", "soul_search.bot"]
