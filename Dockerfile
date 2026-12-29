# Billworkplace PRO — self-hosted e-invoice validator container.
# Every productive artifact is pinned. Uploaded documents are handled only in /tmp.
# Pinned by digest (multi-arch index of the tag); update tag and digest together.
FROM eclipse-temurin:17.0.21.1_2-jre-jammy@sha256:5a08413e590b6e5a47435cd77447bd965c76317a627dcc9b8239a43db5bde096

ARG KOSIT_VERSION=1.6.3
ARG KOSIT_SHA256=799e64befca97d4080e03608c80b85dd5a5ecc5f4ae4f35d1116ec2855b9a7c9
ARG XRECHNUNG_RELEASE=2026-08-31
ARG XRECHNUNG_VERSION=3.0.2
ARG XRECHNUNG_SHA256=2530cd107c414511c5d0462ec10f886910395abfca820db82e83d70bf01221a8
ARG MUSTANG_VERSION=2.27.0
ARG MUSTANG_SHA256=b1e6b4acc5ff0ea9458d3c57f21291f2614560a10e9ac9bb47df826b5b7641b0
ARG VERAPDF_VERSION=1.30.4
ARG VERAPDF_GPG_FINGERPRINT=13DD102B4DD69354D12DE5A83184863278B17FE7
ARG PEPPOL_BIS_RELEASE=f5d43f6656d6b202eca2edf7cd9180090c1f763b
# Git tree of that commit; update together with the commit.
ARG PEPPOL_BIS_TREE=7fb3cfb5084e513fa343425f9b7d2d9a706fb8f0

LABEL org.opencontainers.image.title="Billworkplace E-Invoice Validator" \
      org.opencontainers.image.source="https://github.com/billworkplace/validator" \
      org.opencontainers.image.licenses="GPL-3.0-or-later AND GPL-2.0-or-later AND (GPL-2.0-only WITH Classpath-exception-2.0) AND Apache-2.0 AND MPL-2.0 AND EUPL-1.2 AND EDL-1.0 AND EPL-2.0 AND OFL-1.1 AND BSD-3-Clause AND MIT"

# Without BWP_VALIDATOR_TOKEN the service refuses every route except the bare
# readiness of /health; only BWP_VALIDATOR_ALLOW_UNAUTHENTICATED=1 (loopback
# development) serves them without one. The job budget caps one request
# across all three tools.
ENV DEBIAN_FRONTEND=noninteractive \
    JAVA_TOOL_OPTIONS="-Xms64m -Xmx1024m" \
    BWP_VALIDATOR_TOKEN="" \
    BWP_VALIDATOR_ALLOW_UNAUTHENTICATED="0" \
    BWP_VALIDATOR_MAX_CONCURRENCY="1" \
    BWP_VALIDATOR_TIMEOUT_SECONDS="120" \
    BWP_VALIDATOR_JOB_BUDGET_SECONDS="280" \
    BWP_VALIDATOR_MAX_UPLOAD_MB="20" \
    BWP_VALIDATOR_TEMP_DIR="/tmp/bwp-validator" \
    BWP_VALIDATOR_LOG_LEVEL="INFO" \
    BWP_OCR_TIMEOUT_SECONDS="60"

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl dirmngr git gnupg python3 python3-pip unzip \
        tesseract-ocr tesseract-ocr-deu tesseract-ocr-eng poppler-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/validator

# KoSIT validationtool and XRechnung 3.x / EN 16931 scenarios.
RUN set -eux; \
    curl -fsSL --retry 3 -o validationtool.jar \
      "https://github.com/itplr-kosit/validator/releases/download/v${KOSIT_VERSION}/validator-${KOSIT_VERSION}-standalone.jar"; \
    echo "${KOSIT_SHA256}  validationtool.jar" | sha256sum -c -; \
    curl -fsSL --retry 3 -o /tmp/xrechnung.zip \
      "https://github.com/itplr-kosit/validator-configuration-xrechnung/releases/download/v${XRECHNUNG_RELEASE}/xrechnung-${XRECHNUNG_VERSION}-validator-configuration-${XRECHNUNG_RELEASE}.zip"; \
    echo "${XRECHNUNG_SHA256}  /tmp/xrechnung.zip" | sha256sum -c -; \
    mkdir -p scenarios/xrechnung; \
    unzip -q /tmp/xrechnung.zip -d scenarios/xrechnung; \
    rm /tmp/xrechnung.zip

# Official KoSIT mirror for Peppol BIS Billing 3.0, pinned to an immutable
# commit. The rules are XSLT that KoSIT runs, so they are fetched with git,
# which checks every object against its hash, and taken only when the commit
# and its tree are the pinned ones. A downloaded archive has no checksum of
# its own: GitHub builds it on request.
RUN set -eux; \
    git -c init.defaultBranch=main init -q /tmp/peppol-bis; \
    git -C /tmp/peppol-bis -c transfer.fsckObjects=true fetch -q --depth 1 \
      https://github.com/itplr-kosit/validator-configuration-bis.git "${PEPPOL_BIS_RELEASE}"; \
    test "$(git -C /tmp/peppol-bis rev-parse FETCH_HEAD)" = "${PEPPOL_BIS_RELEASE}"; \
    test "$(git -C /tmp/peppol-bis rev-parse 'FETCH_HEAD^{tree}')" = "${PEPPOL_BIS_TREE}"; \
    mkdir -p scenarios/peppol-bis; \
    git -C /tmp/peppol-bis archive --format=tar FETCH_HEAD | tar -x -C scenarios/peppol-bis; \
    rm -rf /tmp/peppol-bis

# Maven Central publishes the executable shaded Mustang CLI JAR. Its SHA-256
# is pinned here instead of trusting the SHA-1 sidecar served next to it.
RUN set -eux; \
    curl -fsSL --retry 3 -o mustang-cli.jar \
      "https://repo.maven.apache.org/maven2/org/mustangproject/Mustang-CLI/${MUSTANG_VERSION}/Mustang-CLI-${MUSTANG_VERSION}.jar"; \
    echo "${MUSTANG_SHA256}  mustang-cli.jar" | sha256sum -c -

# veraPDF's stable Greenfield installer is verified with its official GPG signature.
RUN set -eux; \
    curl -fsSL --retry 3 -o /tmp/verapdf.zip \
      "https://software.verapdf.org/rel/1.30/verapdf-greenfield-${VERAPDF_VERSION}-installer.zip"; \
    curl -fsSL --retry 3 -o /tmp/verapdf.zip.asc \
      "https://software.verapdf.org/rel/1.30/verapdf-greenfield-${VERAPDF_VERSION}-installer.zip.asc"; \
    export GNUPGHOME="$(mktemp -d)"; \
    gpg --batch --keyserver hkps://keyserver.ubuntu.com --recv-keys 78B17FE7; \
    test "$(gpg --batch --with-colons --fingerprint 78B17FE7 | awk -F: '/^fpr:/ { print $10; exit }')" = "${VERAPDF_GPG_FINGERPRINT}"; \
    gpg --batch --verify /tmp/verapdf.zip.asc /tmp/verapdf.zip; \
    rm -rf "$GNUPGHOME" /tmp/verapdf.zip.asc; \
    mkdir -p /tmp/verapdf-installer; \
    unzip -q /tmp/verapdf.zip -d /tmp/verapdf-installer; \
    rm /tmp/verapdf.zip

COPY verapdf-auto-install.xml /tmp/verapdf-auto-install.xml

RUN set -eux; \
    INSTALL_SCRIPT="$(find /tmp/verapdf-installer -type f -name 'verapdf-install' -print -quit)"; \
    test -n "$INSTALL_SCRIPT"; \
    echo "Using veraPDF installer: $INSTALL_SCRIPT"; \
    chmod +x "$INSTALL_SCRIPT"; \
    "$INSTALL_SCRIPT" /tmp/verapdf-auto-install.xml; \
    test -x /opt/validator/verapdf-installed/verapdf; \
    mkdir -p /opt/validator/verapdf-installed/bin; \
    printf '#!/bin/sh\nexec /opt/validator/verapdf-installed/verapdf "$@"\n' \
      > /opt/validator/verapdf-installed/bin/verapdf; \
    chmod +x /opt/validator/verapdf-installed/bin/verapdf; \
    /opt/validator/verapdf-installed/bin/verapdf --version; \
    rm -rf /tmp/verapdf-installer /tmp/verapdf-auto-install.xml

# Optional build identity, passed by the release workflow: the git revision
# (also carried into the manifest) and the content of the VERSION file. Declared
# here so that a new revision does not rebuild the layers above.
ARG IMAGE_REVISION=
ARG IMAGE_VERSION=
LABEL org.opencontainers.image.version="${IMAGE_VERSION}" \
      org.opencontainers.image.revision="${IMAGE_REVISION}"

# The manifest names what this image pinned; every verdict carries it (see
# _provenance() in app.py), so the plugin can tell an updated image behind
# the same URL from the one that produced a stored verdict.
RUN set -eux; \
    printf '{"image":"%s","tools":{"kosit":"%s","mustang":"%s","verapdf":"%s"},"scenarios":{"xrechnung":{"release":"%s","version":"%s","sha256":"%s"},"peppol_bis":{"release":"%s","tree":"%s"}}}\n' \
      "${IMAGE_REVISION}" "${KOSIT_VERSION}" "${MUSTANG_VERSION}" "${VERAPDF_VERSION}" \
      "${XRECHNUNG_RELEASE}" "${XRECHNUNG_VERSION}" "${XRECHNUNG_SHA256}" "${PEPPOL_BIS_RELEASE}" "${PEPPOL_BIS_TREE}" \
      > /opt/validator/manifest.json; \
    python3 -c 'import json; json.load(open("/opt/validator/manifest.json"))'

COPY requirements.txt /opt/validator/requirements.txt
COPY app.py /opt/validator/app.py
COPY NOTICE /opt/validator/NOTICE
COPY LICENSE /opt/validator/LICENSE
COPY SOURCES.md /opt/validator/SOURCES.md
COPY VERSION /opt/validator/VERSION
COPY licenses/ /opt/validator/licenses/
# Every command of this RUN must succeed. `pdftoppm -h` prints its usage and
# exits 99; only a missing binary (127) may fail that probe. pip installs
# exactly the hashed wheels of requirements.txt and is removed afterwards,
# like the build-only tools; curl stays for the health check.
RUN set -eux; \
    pip3 install --no-cache-dir --require-hashes --only-binary=:all: -r /opt/validator/requirements.txt; \
    test -s /opt/validator/validationtool.jar; \
    test -s /opt/validator/mustang-cli.jar; \
    test -f /opt/validator/scenarios/xrechnung/scenarios.xml; \
    test -f /opt/validator/scenarios/peppol-bis/scenarios.xml; \
    test -x /opt/validator/verapdf-installed/bin/verapdf; \
    java -jar /opt/validator/validationtool.jar --help >/dev/null; \
    java -jar /opt/validator/mustang-cli.jar --help >/dev/null; \
    /opt/validator/verapdf-installed/bin/verapdf --version; \
    groupadd --gid 10001 validator; \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin validator; \
    install -d -o validator -g validator -m 700 /tmp/bwp-validator; \
    tesseract --version; \
    pdftoppm_status=0; \
    pdftoppm -h >/dev/null 2>&1 || pdftoppm_status=$?; \
    test "$pdftoppm_status" -ne 127; \
    apt-get purge -y --auto-remove dirmngr git gnupg python3-pip unzip; \
    rm -rf /var/lib/apt/lists/* /root/.cache

# The operating-system packages of the finished image with their source
# packages: SOURCES.md points here for the versions fixed at build time.
RUN set -eux; \
    dpkg-query -W -f='${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\n' \
      | sort > /opt/validator/os-packages.tsv; \
    test -s /opt/validator/os-packages.tsv

# A fixed UID/GID, so a read-only deployment can mount the writable home
# tmpfs for this user (uid=10001 in compose.yaml and run-standalone.sh).
USER validator
EXPOSE 8080
# /health answers without the token, with the bare readiness only.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD curl -fsS http://localhost:8080/health || exit 1
# The worker timeout sits above the job budget; the service ends a request at
# its budget itself.
# gunicorn's control interface is not used, so it opens no socket.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "4", "--timeout", "330", "--graceful-timeout", "30", "--no-control-socket", "app:app"]
