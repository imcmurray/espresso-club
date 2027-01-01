FROM python:3.12-slim

WORKDIR /app

# The app runs as this user; entrypoint.sh switches to it.
RUN groupadd --gid 10001 espresso \
    && useradd --uid 10001 --gid 10001 --no-create-home \
        --shell /usr/sbin/nologin espresso \
    && mkdir /data \
    && chown 10001:10001 /data

COPY app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app/ /app/
RUN chmod -R a+rX /app

EXPOSE 8080

# Healthcheck uses Python instead of curl/wget so we don't need apt-get layers.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=5 \
    CMD python3 -c "import urllib.request,sys; \
        urllib.request.urlopen('http://localhost:8080/healthz').read()" || exit 1

ENTRYPOINT ["sh", "/app/entrypoint.sh"]
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
