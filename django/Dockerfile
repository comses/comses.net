ARG REQUIREMENTS_FILE=requirements-dev.txt
ARG UBUNTU_MIRROR=archive.ubuntu.com
ARG BASE_IMAGE=ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18

FROM ${BASE_IMAGE} AS base

ARG UBUNTU_MIRROR
ARG UBUNTU_APT_HTTPS=false
ENV VIRTUAL_ENV=/home/comses/virtualenvs/comses.venv
# FIXME: this gets overridden by values in .env
ENV PATH=/usr/lib/postgresql/16/bin:${VIRTUAL_ENV}/bin:$PATH

# The official Ubuntu image needs a CA bundle before APT can use HTTPS.
RUN --mount=type=cache,target=/var/lib/apt,sharing=locked \
    --mount=type=cache,target=/var/cache/apt,sharing=locked \
    set -eu; \
    rm -f /etc/apt/apt.conf.d/docker-clean; \
    echo 'Binary::apt::APT::Keep-Downloaded-Packages "true";' > /etc/apt/apt.conf.d/keep-cache; \
    if [ "$UBUNTU_APT_HTTPS" = true ]; then \
        if [ ! -s /etc/ssl/certs/ca-certificates.crt ]; then \
            apt-get -qq update; \
            DEBIAN_FRONTEND=noninteractive apt-get -qq install -y --no-install-recommends ca-certificates; \
        fi; \
        find /etc/apt -maxdepth 2 -type f \( -name sources.list -o -name '*.list' -o -name '*.sources' \) \
            -exec sed -i -E 's@http://((archive|security)\.ubuntu\.com/ubuntu)@https://\1@g' {} +; \
    fi; \
    sed -i "s|archive\.ubuntu\.com|${UBUNTU_MIRROR}|g" /etc/apt/sources.list.d/ubuntu.sources

FROM base AS builder

RUN --mount=type=cache,target=/var/lib/apt,sharing=locked \
    --mount=type=cache,target=/var/cache/apt,sharing=locked \
    export DEBIAN_FRONTEND=noninteractive && \
    apt-get -qq update && \
    apt-get -qq install -y --no-install-recommends -o=Dpkg::Use-Pty=0 \
        build-essential \
        ca-certificates \
        git \
        libacl1-dev \
        libffi-dev \
        libjpeg-turbo8-dev \
        liblz4-dev \
        libpq-dev \
        libssl-dev \
        libxml2-dev \
        libxslt-dev \
        libxxhash-dev \
        libzstd-dev \
        pkg-config \
        python3-dev \
        python3-pip \
        python3-setuptools \
        python3-venv \
        && update-alternatives --install /usr/bin/python python /usr/bin/python3 1000 \
        && python -m venv ${VIRTUAL_ENV} \
        && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

ARG REQUIREMENTS_FILE
COPY ${REQUIREMENTS_FILE} requirements.txt /tmp/

RUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \
    pip install --progress-bar off -r /tmp/${REQUIREMENTS_FILE}

FROM base AS runtime

RUN --mount=type=cache,target=/var/lib/apt,sharing=locked \
    --mount=type=cache,target=/var/cache/apt,sharing=locked \
    export DEBIAN_FRONTEND=noninteractive && \
    apt-get -qq update && \
    apt-get -qq install -y --no-install-recommends -o=Dpkg::Use-Pty=0 \
        ca-certificates \
        curl \
        postgresql-common \
        && yes | /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh \
        && apt-get -qq update \
        && apt-get -qq install -y --no-install-recommends -o=Dpkg::Use-Pty=0 \
        clamav \
        cron \
        git \
        libacl1 \
        libgeoip1 \
        liblz4-1 \
        libpython3.12t64 \
        libssl3t64 \
        libxxhash0 \
        libzstd1 \
        openssh-client \
        postgresql-client-16 \
        python3 \
        unrar-free \
        unzip \
        && update-alternatives --install /usr/bin/python python /usr/bin/python3 1000 \
        && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# An owned base may already provide the persistent runtime identity.
RUN if id comses >/dev/null 2>&1; then \
        test "$(id -u comses)" = 2718; \
    else \
        useradd -m --uid 2718 comses; \
    fi

COPY --from=builder ${VIRTUAL_ENV} ${VIRTUAL_ENV}
# A stable path also works for cron and commands outside the application venv.
RUN ln -s ${VIRTUAL_ENV}/bin/borg /usr/local/bin/borg && borg --version

# NetLogo Web runs submitted models in the browser.
ADD --checksum=sha256:88ebf04d9fb86d532f8bcc95eacc3ae571633cfeb94dc124d6ce7b18c8a05a1e \
    https://github.com/comses/netlogo-web/releases/download/2.16.3/netlogo-web-2.16.3.html /opt/netlogo-web.html
RUN chmod 0644 /opt/netlogo-web.html && gzip -9 /opt/netlogo-web.html

WORKDIR /code

COPY . /code
COPY ./deploy/comses.cron /etc/cron.d/comses
COPY ./deploy/comses-cron-run /usr/local/bin/comses-cron-run
COPY ./deploy/comses-scheduler /usr/local/bin/comses-scheduler
RUN chmod 0644 /etc/cron.d/comses && \
    chmod 0755 /usr/local/bin/comses-cron-run /usr/local/bin/comses-scheduler && \
    chmod a+x /code/deploy/*.sh

CMD ["/code/deploy/dev.sh"]
