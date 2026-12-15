FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATISTARR_DATA_DIR=/config \
    STATISTARR_HOST=0.0.0.0 \
    STATISTARR_PORT=9797

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY statistarr ./statistarr
RUN pip install --no-cache-dir . \
    && useradd --uid 1000 --create-home statistarr \
    && mkdir -p /config && chown statistarr /config

USER statistarr
VOLUME /config
EXPOSE 9797
HEALTHCHECK --interval=1m --timeout=5s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9797/api/status')"
ENTRYPOINT ["statistarr"]
CMD ["serve"]
