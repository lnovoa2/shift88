FROM node:22-bookworm-slim AS node_runtime

FROM node_runtime AS dashboard_build
WORKDIR /build/dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY dashboard/src ./src
COPY dashboard/index.html dashboard/tsconfig.json dashboard/vite.config.ts ./
RUN npx tsc --noEmit && npm run build

FROM node_runtime AS cli_build
WORKDIR /opt/cli
COPY deployment/cli/package.json deployment/cli/package-lock.json ./
# npm installs only the native optional binaries for this build's architecture.
RUN npm ci --omit=dev --no-audit --no-fund \
    && ./node_modules/.bin/copilot --version \
    && ./node_modules/.bin/codegraph --help >/dev/null

FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SEM_IN_CONTAINER=1 \
    SEM_PROJECT_ROOT=/app \
    SEM_RUNTIME_CONFIG=/app/orchestration/runtime.config.yaml \
    PNPM_HOME=/usr/local/share/pnpm \
    MAVEN_VERSION=3.9.9 \
    JAVA_HOME=/opt/java \
    PATH=/usr/local/share/pnpm:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin

COPY --from=node_runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node_runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm install --global pnpm@9.15.9 --no-audit --no-fund \
    && npm cache clean --force

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates curl git gnupg jq logrotate openssh-client procps wget \
    && mkdir -p /etc/apt/keyrings \
    && curl --fail --silent --show-error --location \
         https://packages.adoptium.net/artifactory/api/gpg/key/public \
         -o /tmp/adoptium.key \
    && gpg --dearmor -o /etc/apt/keyrings/adoptium.gpg /tmp/adoptium.key \
    && echo "deb [signed-by=/etc/apt/keyrings/adoptium.gpg] https://packages.adoptium.net/artifactory/deb bookworm main" \
         > /etc/apt/sources.list.d/adoptium.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends temurin-25-jdk \
    && apt-get purge -y --auto-remove gnupg \
    && rm -rf /var/lib/apt/lists/* /tmp/adoptium.key \
    && useradd -m -u 1000 -s /bin/bash sem \
    && ln -s "$(dirname "$(dirname "$(readlink -f /usr/bin/javac)")")" /opt/java \
    && ln -s /opt/java/bin/java /usr/local/bin/java \
    && ln -s /opt/java/bin/javac /usr/local/bin/javac \
    && java -version

RUN curl --fail --silent --show-error --location \
         "https://archive.apache.org/dist/maven/maven-3/${MAVEN_VERSION}/binaries/apache-maven-${MAVEN_VERSION}-bin.tar.gz" \
         -o /tmp/maven.tar.gz \
    && curl --fail --silent --show-error --location \
         "https://archive.apache.org/dist/maven/maven-3/${MAVEN_VERSION}/binaries/apache-maven-${MAVEN_VERSION}-bin.tar.gz.sha512" \
         -o /tmp/maven.sha512 \
    && printf '%s  /tmp/maven.tar.gz\n' "$(cat /tmp/maven.sha512)" | sha512sum --check \
    && mkdir -p /opt/maven \
    && tar -xzf /tmp/maven.tar.gz -C /opt/maven --strip-components=1 \
    && rm /tmp/maven.tar.gz /tmp/maven.sha512 \
    && ln -s /opt/maven/bin/mvn /usr/local/bin/mvn

COPY --from=cli_build /opt/cli/node_modules /opt/cli/node_modules
RUN printf '%s\n' '#!/bin/sh' 'exec /opt/cli/node_modules/.bin/codegraph "$@"' > /usr/local/bin/codegraph \
    && printf '%s\n' '#!/bin/sh' 'exec /opt/cli/node_modules/.bin/copilot "$@"' > /usr/local/bin/copilot \
    && chmod 755 /usr/local/bin/codegraph /usr/local/bin/copilot \
    && copilot --version \
    && codegraph --help >/dev/null

WORKDIR /app
COPY --chown=1000:1000 pyproject.toml README.md ./
# Third-party dependencies in their own layer: source edits do not reinstall them.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY --chown=1000:1000 scripts ./scripts
COPY --chown=1000:1000 auth ./auth
COPY --chown=1000:1000 orchestration ./orchestration
# Shipped stacks, kept outside /app so they can be re-seeded into an external (mounted) stacks directory.
RUN mkdir -p /opt/shift88/builtin-target-stacks \
    && for d in /app/orchestration/target-stacks/*/; do \
         [ -f "$d.shift88-stack.json" ] || cp -r "$d" /opt/shift88/builtin-target-stacks/; \
       done
ENV SHIFT88_BUILTIN_STACKS=/opt/shift88/builtin-target-stacks
COPY --chown=1000:1000 api ./api
COPY --chown=1000:1000 --from=dashboard_build /build/dashboard/dist ./dashboard/dist
COPY --chown=1000:1000 deployment/logrotate.sem ./logrotate.sem
COPY --chown=1000:1000 deployment/runtime.cloud.example.yaml ./orchestration/runtime.config.yaml
COPY --chown=1000:1000 deployment/project.default.json ./project.config.json
COPY --chown=1000:1000 pre-migration/legacy-doc-prep ./pre-migration/legacy-doc-prep
COPY --chown=1000:1000 Makefile .mcp.json .env.example ./
COPY --chown=1000:1000 deployment/docker-compose.user.yml ./deployment/docker-compose.user.yml

# Windows checkouts (core.autocrlf=true) bring CRLF line endings; bash, make and
# python shebangs fail on them inside the container ("$'\r': command not found").
RUN find /app -type f \( -name '*.sh' -o -name '*.py' -o -name 'Makefile' -o -name 'mg' \) \
         -not -path '*/node_modules/*' -exec sed -i 's/\r$//' {} + \
    && pip install --no-cache-dir --no-compile --no-deps . \
    && rm -rf /app/build /app/scripts/sem.egg-info \
    && mkdir -p /app/input/code /app/input/db /app/input/documentation \
         /app/output/generated /app/pre-migration/codegraph /home/sem/.ssh \
    && chown -R sem:sem /app/input /app/output /app/pre-migration/codegraph /home/sem/.ssh \
    && chmod 700 /home/sem/.ssh \
    && chmod 1777 /app \
    && HOME=/home/sem git config --global user.email "sem@sem.internal" \
    && HOME=/home/sem git config --global user.name "shift88" \
    && chown sem:sem /home/sem/.gitconfig

USER sem
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${MG_DASHBOARD_PORT:-8080}/health" || exit 1

ENTRYPOINT ["python", "/app/scripts/container_entrypoint.py"]
CMD ["python", "/app/api/dashboard_api.py"]
