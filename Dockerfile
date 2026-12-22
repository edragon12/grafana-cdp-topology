FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        snmp \
        iputils-ping \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY cdp_poller.py /app/cdp_poller.py

ENV DEVICES_YAML=/app/devices.yaml \
    OUTPUT_DIR=/data \
    LISTEN_HOST=0.0.0.0 \
    LISTEN_PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080
VOLUME ["/data"]

CMD ["python", "/app/cdp_poller.py"]
