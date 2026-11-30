# AgentCore Runtime requires linux/arm64; the same file builds amd64 for local tests.
#
# Amazon Linux 2023 with the snapshot-safe OpenSSL: on AgentCore Runtime V2 every session starts
# from a memory snapshot, and a regular OpenSSL would give every session the same random state.
# openssl-snapsafe-libs reseeds after a restore. Python's ssl module links the system OpenSSL.
FROM public.ecr.aws/amazonlinux/amazonlinux:2023

ENV PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    CRAWL4_AI_BASE_DIRECTORY=/tmp CRAWL4AI_NO_CLOUD_NOTICE=1 \
    HOME=/tmp

WORKDIR /app
COPY requirements.txt .
# strict=0: skip names a release doesn't ship; the checks below fail the build if anything needed is missing
RUN dnf swap -y openssl-libs openssl-snapsafe-libs \
 && dnf install -y --setopt=strict=0 --setopt=install_weak_deps=False \
      python3.11 python3.11-pip shadow-utils fontconfig \
      libatomic alsa-lib atk at-spi2-atk cups-libs libdrm libXcomposite libXdamage libXext libXfixes \
      libXrandr libxkbcommon libxshmfence mesa-libgbm nss nspr pango cairo \
      google-noto-sans-cjk-vf-fonts google-noto-sans-cjk-ttc-fonts google-noto-sans-fonts \
 && ln -sf /usr/bin/python3.11 /usr/local/bin/python \
 && python -m pip install --no-cache-dir --compile -r requirements.txt \
 && python -m playwright install --only-shell chromium \
 && dnf clean all && rm -rf /var/cache/dnf /tmp/.cache \
 && rpm -q openssl-snapsafe-libs \
 && fc-list :lang=zh | grep -q . \
 && ! ldd $(find /opt/ms-playwright -name headless_shell -type f | head -1) | grep "not found"

COPY app/ ./app/
RUN python -m compileall -q /app/app

# run as an unprivileged user
RUN useradd -r -u 10001 -d /tmp app
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/ping',timeout=4)"
CMD ["python", "-m", "app.server"]
