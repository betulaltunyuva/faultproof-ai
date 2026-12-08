# One image recipe for all commerce services; SERVICE selects which one.
FROM python:3.11-slim

ARG SERVICE
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY common/ ./common/
COPY ${SERVICE}/ ./service/

# The active release version is kept in /app/state inside the container (NOT a volume): it survives `docker restart`
# (a restart does not undo a bad deploy) and is reset only when the container is re-created.
RUN useradd --create-home --uid 10001 appuser     && mkdir -p /app/state && chown appuser /app/state
USER appuser

EXPOSE 8000
CMD ["uvicorn", "service.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
