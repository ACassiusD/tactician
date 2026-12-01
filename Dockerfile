FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system tactician && useradd --system --gid tactician --home-dir /app tactician

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY tactician ./tactician
COPY scripts/ingest_tft_academy.py ./scripts/ingest_tft_academy.py

USER tactician
EXPOSE 8000 8001

CMD ["uvicorn", "tactician.api:app", "--host", "0.0.0.0", "--port", "8000"]
