# Build context must be a pinned checkout of crew_games, never the production app.
# CREW AI CI uses Python 3.12; install its reviewed dependency pins in
# a distinct trusted build stage rather than from a feature-branch snapshot.
FROM python:3.12-slim-bookworm AS crew-ai-test
COPY runner/crew-ai-requirements.txt /tmp/crew-ai-requirements.txt
RUN python3.12 -m venv --copies /opt/crew-ai-venv \
    && /opt/crew-ai-venv/bin/pip install --no-cache-dir -r /tmp/crew-ai-requirements.txt
FROM node:22-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv python3-pip git && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/crew_requirements.txt
COPY wedding-requirements.txt /tmp/wedding_requirements.txt
RUN python3 -m venv /opt/crew-venv && /opt/crew-venv/bin/pip install --no-cache-dir -r /tmp/crew_requirements.txt pytest "httpx>=0.27,<1" "mcp>=1.15,<2"
RUN python3 -m venv /opt/wedding-venv && /opt/wedding-venv/bin/pip install --no-cache-dir -r /tmp/wedding_requirements.txt
COPY frontend/package.json frontend/package-lock.json /opt/frontend/
RUN cd /opt/frontend && npm ci
# Motion is provisioned at trusted image-build time only. The test worker
# remains network-disabled and never installs packages from feature code.
# Match the version exactly when adding motion to crew_games/package-lock.
ARG CREW_MOTION_VERSION=14.6.0
RUN cd /opt/frontend && npm install --no-save --no-package-lock --ignore-scripts "motion@${CREW_MOTION_VERSION}" \
    && node -e "if (require('./node_modules/motion/package.json').version !== '${CREW_MOTION_VERSION}') process.exit(1)"
# Keep the existing Debian Python and all existing repository environments.
COPY --from=crew-ai-test /usr/local/bin/python3.12 /usr/local/bin/python3.12
COPY --from=crew-ai-test /usr/local/lib/libpython3.12.so.1.0 /usr/local/lib/libpython3.12.so.1.0
COPY --from=crew-ai-test /usr/local/lib/python3.12 /usr/local/lib/python3.12
COPY --from=crew-ai-test /opt/crew-ai-venv /opt/crew-ai-venv
RUN ldconfig && /opt/crew-ai-venv/bin/python -c "import sys, pytest, fastapi, langgraph, sqlite_vec; assert sys.version_info[:2] == (3, 12)"
WORKDIR /opt/worker
COPY runner/bolt-requirements.txt /tmp/bolt-requirements.txt
RUN python3 -m venv /opt/bolt-venv && /opt/bolt-venv/bin/pip install --no-cache-dir -r /tmp/bolt-requirements.txt
COPY runner/worker.py /opt/worker/worker.py
ENV PATH=/opt/crew-venv/bin:/usr/local/bin:/usr/bin:/bin PYTHONDONTWRITEBYTECODE=1
# Container supervisor runs as root with only narrowly scoped identity-switching caps.
# Every repo-controlled check is executed as 10002:10002 without capabilities.
USER 0:10001
CMD ["python", "/opt/worker/worker.py"]
