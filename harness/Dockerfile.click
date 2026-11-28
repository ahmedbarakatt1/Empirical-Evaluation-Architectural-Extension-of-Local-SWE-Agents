FROM python:3.12.12-slim-bookworm@sha256:593bd06efe90efa80dc4eee3948be7c0fde4134606dd40d8dd8dbcade98e669c
RUN python -m venv /opt/testenv && /opt/testenv/bin/pip install --no-cache-dir \
    pytest==8.4.2 flit-core==3.12.0 iniconfig==2.1.0 packaging==25.0 \
    pluggy==1.6.0 pygments==2.19.2 && \
    useradd --create-home --uid 10001 tester && chown -R tester:tester /opt/testenv
ENV PATH="/opt/testenv/bin:${PATH}" PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends less \
    && rm -rf /var/lib/apt/lists/*
USER tester
WORKDIR /tmp
