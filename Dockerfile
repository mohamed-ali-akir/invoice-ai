# Image de l'application : Python 3.12, Tesseract (fra + eng), utilisateur sans privilèges.
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-fra tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps .

RUN useradd --system --uid 10001 --home-dir /data --shell /usr/sbin/nologin invoice \
    && mkdir -p /data && chown invoice:invoice /data
USER invoice

ENV PYTHONUNBUFFERED=1 INVOICE_AI_OLLAMA_URL=http://ollama:11434
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=4)" || exit 1
ENTRYPOINT ["invoice-ai"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8000", "--data", "/data"]
