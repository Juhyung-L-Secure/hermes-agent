FROM debian:13.4@sha256:e2d08da6f42ef4b09b165d55528a12727aeed8240dc9edf888e3ec07e10ef9da AS sqlite
# Match the upstream Dockerfile's WAL-reset fix and verified source archive.
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential ca-certificates curl && \
    curl -fsSL https://sqlite.org/2026/sqlite-autoconf-3530400.tar.gz -o /tmp/sqlite.tar.gz && \
    echo '0e9483900e92cd5de8fd48d16bf9200145a61f7fd5be542a5ac81d8a9516eb9c  /tmp/sqlite.tar.gz' | sha256sum -c - && \
    tar -xzf /tmp/sqlite.tar.gz -C /tmp && \
    cd /tmp/sqlite-autoconf-3530400 && \
    CFLAGS='-O2 -DSQLITE_ENABLE_FTS5 -DSQLITE_ENABLE_COLUMN_METADATA' \
    ./configure --prefix=/opt/sqlite --disable-static && make -j2 && make install

FROM debian:13.4@sha256:e2d08da6f42ef4b09b165d55528a12727aeed8240dc9edf888e3ec07e10ef9da AS runtime
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-yaml ca-certificates curl && \
    rm -rf /var/lib/apt/lists/* && mkdir -p /opt/scout && \
    curl -fsSL https://registry.npmjs.org/agent-browser/-/agent-browser-0.26.0.tgz -o /tmp/agent-browser.tgz && \
    echo 'a5da927e3c1b152a7eaa7c256f6836ddef705ef78839f322d7dc693c0f716546f3100529e96e180598fa61b8fccf833b5a471b1830d873ea032070edf51dc40d  /tmp/agent-browser.tgz' | sha512sum -c - && \
    tar -xzf /tmp/agent-browser.tgz -C /opt/scout --strip-components=2 package/bin/agent-browser-linux-x64 && \
    mv /opt/scout/agent-browser-linux-x64 /usr/local/bin/agent-browser && \
    rm /tmp/agent-browser.tgz
COPY --from=sqlite /opt/sqlite/lib/libsqlite3.so.3.53.4 /usr/local/lib/
RUN ln -sf libsqlite3.so.3.53.4 /usr/local/lib/libsqlite3.so.0 && ldconfig
WORKDIR /opt/hermes
ENV HERMES_RUNTIME_DIR=/opt/scout/runtime
COPY pm/ pm/
COPY hermes_constants.py pyproject.toml setup.py uv.lock README.md LICENSE ./
COPY hermes_cli/__init__.py hermes_cli/runtime_state.py hermes_cli/
RUN python3 -m pm.build_env --source . --out .venv --no-install-project --sealed && \
    ln -s /usr/lib/python3/dist-packages/yaml yaml && \
    .venv/bin/python -c 'import sqlite3, yaml; assert sqlite3.sqlite_version_info >= (3, 51, 3)'
COPY *.py ./
COPY acp_adapter/ acp_adapter/
COPY agent/ agent/
COPY approval/ approval/
COPY bots/ bots/
COPY browser/ browser/
COPY cron/ cron/
COPY gateway/ gateway/
COPY hermes_agent/ hermes_agent/
COPY hermes_cli/ hermes_cli/
COPY hermes_platform/ hermes_platform/
COPY hermes_sdk/ hermes_sdk/
COPY hermes_secret_port/ hermes_secret_port/
COPY locales/ locales/
COPY persistence/ persistence/
COPY plugins/ plugins/
COPY providers/ providers/
COPY session_rules/ session_rules/
COPY speech/ speech/
COPY terminal_backends/ terminal_backends/
COPY tools/ tools/
COPY tui_gateway/ tui_gateway/
COPY utils/ utils/
RUN chmod 0555 /usr/local/bin/agent-browser && \
    useradd --uid 10000 --create-home scout && \
    install -d -o scout -g scout -m 0700 /var/lib/scout /var/lib/scout/logs && \
    ln -s /opt/scout/config.yaml /var/lib/scout/config.yaml
ENV PATH="/opt/hermes/.venv/bin:$PATH" \
    HERMES_HOME=/var/lib/scout \
    PYTHONPATH=/opt/hermes \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10000:10000
WORKDIR /tmp
ENTRYPOINT ["python", "/opt/hermes/plugins/signal-scout/bootstrap.py"]
CMD ["status"]

FROM debian:13.4@sha256:e2d08da6f42ef4b09b165d55528a12727aeed8240dc9edf888e3ec07e10ef9da AS browser
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-yaml ca-certificates curl unzip libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 \
    libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
    libxrandr2 libgbm1 libasound2t64 libpango-1.0-0 libcairo2 && \
    rm -rf /var/lib/apt/lists/* && mkdir -p /opt/scout && \
    curl -fsSL https://storage.googleapis.com/chrome-for-testing-public/153.0.8010.36/linux64/chrome-linux64.zip -o /tmp/chrome.zip && \
    echo '167a098c4fdec156b58a9f678c90a84f9072d789f9c6e7b35496a6987b8b7ef8  /tmp/chrome.zip' | sha256sum -c - && \
    unzip -q /tmp/chrome.zip -d /opt/scout && rm /tmp/chrome.zip && \
    curl -fsSL https://files.pythonhosted.org/packages/fa/a8/5b41e0da817d64113292ab1f8247140aac61cbf6cfd085d6a0fa77f4984f/websockets-15.0.1-py3-none-any.whl -o /tmp/websockets.whl && \
    echo 'f7a866fbc1e97b5c617ee4116daaa09b722101d4a3c170c787450ba409f9736f  /tmp/websockets.whl' | sha256sum -c - && \
    unzip -q /tmp/websockets.whl 'websockets/*' -d /opt/scout && rm /tmp/websockets.whl && \
    useradd --uid 10000 --no-create-home scout && \
    install -d -o root -g root -m 0755 /etc/opt/chrome_for_testing/policies/managed
# Chromium derives the unpacked extension ID from its absolute path on Linux.
RUN ubol=/opt/scout/ubol && policy=/etc/opt/chrome_for_testing/policies/managed/ubol.json && \
    curl -fsSL https://github.com/uBlockOrigin/uBOL-home/releases/download/2026.1223.54/uBOLite_2026.1223.54.chromium.zip -o /tmp/ubol.zip && \
    echo '23786d6edc047dbb0705bfa23b1abaea564e0569baa8868599f858c35450ebb5  /tmp/ubol.zip' | sha256sum -c - && \
    unzip -q /tmp/ubol.zip -d "$ubol" && rm /tmp/ubol.zip && chmod -R a=rX "$ubol" && \
    extension_id=$(printf '%s' "$ubol" | sha256sum | cut -c1-32 | tr '0-9a-f' 'a-p') && \
    printf '{"3rdparty":{"extensions":{"%s":{"defaultFiltering":"basic","disableFirstRunPage":true}}}}\n' "$extension_id" > "$policy" && \
    chmod 0444 "$policy"
COPY plugins/signal-scout/scout_runtime/__init__.py plugins/signal-scout/scout_runtime/actions.py plugins/signal-scout/scout_runtime/settings.py plugins/signal-scout/scout_runtime/process_output.py /opt/scout/scout_runtime/
COPY plugins/signal-scout/scout_runtime/browser/__init__.py plugins/signal-scout/scout_runtime/browser/chromium.py plugins/signal-scout/scout_runtime/browser/control.py plugins/signal-scout/scout_runtime/browser/_errors.py plugins/signal-scout/scout_runtime/browser/wayland.py /opt/scout/scout_runtime/browser/
COPY --chown=0:0 --chmod=0444 docker/signal-scout/chrome-policy.json /etc/opt/chrome_for_testing/policies/managed/scout.json
ENV PYTHONPATH=/opt/scout PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10000:10000
WORKDIR /tmp
ENTRYPOINT ["python3", "-m", "scout_runtime.browser.chromium"]

FROM debian:13.4@sha256:e2d08da6f42ef4b09b165d55528a12727aeed8240dc9edf888e3ec07e10ef9da AS network
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-yaml iptables util-linux ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    useradd --uid 10000 --no-create-home scout && \
    install -d -o scout -g scout -m 0700 /var/log/scout
COPY plugins/signal-scout/scout_runtime/__init__.py plugins/signal-scout/scout_runtime/actions.py plugins/signal-scout/scout_runtime/settings.py plugins/signal-scout/scout_runtime/runtime_logging.py plugins/signal-scout/scout_runtime/process_output.py /opt/scout/scout_runtime/
COPY plugins/signal-scout/scout_runtime/network/__init__.py plugins/signal-scout/scout_runtime/network/firewall.py plugins/signal-scout/scout_runtime/network/proxy.py plugins/signal-scout/scout_runtime/network/urls.py /opt/scout/scout_runtime/network/
ENV PYTHONPATH=/opt/scout PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10000:10000
CMD ["python3", "-m", "scout_runtime.network.proxy"]
