FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    ORBIT_STORE_DIR=/var/lib/orbit

RUN groupadd --gid 10001 orbit \
    && useradd --uid 10001 --gid orbit --no-create-home orbit \
    && install -d -m 0700 -o orbit -g orbit /var/lib/orbit

WORKDIR /app
COPY pyproject.toml ./
COPY src/ ./src/
COPY scripts/ ./scripts/

USER orbit
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8080/healthz', timeout=3).close()"]

ENTRYPOINT ["python3", "-m", "shadow_orbit.v0_http_server"]
CMD ["--host", "0.0.0.0", "--port", "8080"]
