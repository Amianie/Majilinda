# MajiLinda container for Cloud Run (used by both the API and the simulator service).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    MAJILINDA_STORE=firestore \
    MAJILINDA_SMS_SEND_MODE=inline \
    MAJILINDA_ANALYSIS_INTERVAL=0

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY majilinda ./majilinda
RUN useradd --create-home app && chown -R app /app
USER app

# Cloud Run sets $PORT; MajiLinda listens on it.
CMD ["python", "-m", "majilinda"]
