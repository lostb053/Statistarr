FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    STATISTARR_DATA_DIR=/config \
    STATISTARR_HOST=0.0.0.0 \
    STATISTARR_PORT=9797

WORKDIR /app
# Hash-pinned, wheel-only install of the locked runtime dependencies
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.txt \
    && useradd --uid 1000 --create-home statistarr \
    && mkdir -p /config && chown statistarr /config
COPY statistarr ./statistarr

USER statistarr
VOLUME /config
EXPOSE 9797
HEALTHCHECK --interval=1m --timeout=5s \
    CMD python -c "import urllib.request; from statistarr.config import load_config; urllib.request.urlopen('http://127.0.0.1:%d/api/status' % load_config().port)"
ENTRYPOINT ["python", "-m", "statistarr"]
CMD ["serve"]
