FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        iproute2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /sim
COPY sim_network.py /sim/sim_network.py

ENV PYTHONUNBUFFERED=1 \
    SIM_SUBNET_PREFIX=172.30.200 \
    SIM_SNMP_PORT=161 \
    SIM_SNMP_COMMUNITY=public \
    SIM_BIND_IFACE=eth0 \
    SIM_CONTROL_HOST=127.0.0.1 \
    SIM_CONTROL_PORT=8099 \
    SIM_WRITE_DEVICES_YAML=/sim-config/devices.sim.yaml

CMD ["python", "/sim/sim_network.py"]
