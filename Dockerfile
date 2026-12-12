FROM python:3.13-slim
WORKDIR /app
COPY app/ ./
COPY install/ /install/
RUN mkdir /data && chown nobody:nogroup /data
ENV IOMETER_DB=/data/iometer.db \
    IOMETER_ACCOUNTS=/data/accounts.json \
    IOMETER_HOST=0.0.0.0 \
    IOMETER_PORT=8787 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8787
USER nobody
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8787/healthz',timeout=2)"
CMD ["python", "server.py"]
