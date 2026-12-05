# AI Bookkeeping Firm API.  Build:  docker build -t bookkeeping-api .
# Run:    docker run -p 8000:8000 -v $PWD/data-volume:/data -e LEDGER_DB=/data/ledger.db bookkeeping-api
# Secrets (GEMINI_API_KEY, API_KEY) are passed at run time with -e; they are never baked into the image.
FROM python:3.11-slim

WORKDIR /srv
COPY requirements-api.txt .
RUN pip install --no-cache-dir -r requirements-api.txt

COPY agent ./agent
COPY tools ./tools
COPY app/__init__.py app/api.py ./app/
COPY data/__init__.py data/client.json data/gst_rates.json data/rate_sources.json ./data/

ENV LEDGER_DB=/data/ledger.db PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "app.api:app", "--host", "0.0.0.0", "--port", "8000"]
