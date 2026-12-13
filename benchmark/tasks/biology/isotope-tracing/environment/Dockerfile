FROM --platform=linux/amd64 ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LC_ALL=C.UTF-8 \
    LANG=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
        ca-certificates curl git patch ripgrep fd-find jq \
        python3 python3-pytest \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/bin/fdfind /usr/local/bin/fd

RUN mkdir -p /app /logs/verifier

# Task dependencies, pinned. Installed into the system interpreter rather than a
# venv: some sandbox runtimes may not apply the image ENV PATH when running
# as the agent user, so /usr/bin/python3 must be able to import them directly.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-pip \
 && rm -rf /var/lib/apt/lists/* \
 && pip3 install --no-cache-dir --break-system-packages \
         numpy==1.26.4 scipy==1.13.1 pandas==2.2.2 \
         python-dateutil==2.9.0.post0 pytz==2025.2 tzdata==2025.2 six==1.17.0

COPY data /app/data

# task.toml runs the agent (and oracle) as user "agent"; it must exist and be able to write results.
RUN useradd --create-home --shell /bin/bash agent \
 && mkdir -p /app/results \
 && chown -R agent:agent /app
