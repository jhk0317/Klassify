# The sandbox a bench run's execution tools run in: bash, python3, node and PowerShell over the run's
# world files. Built from sandbox/ by build.sh as klass-sandbox-base; the fake internet's CA is added on top
# by image/ca/Dockerfile (klass-sandbox).
FROM ubuntu:24.04
ARG PWSH_VERSION=7.4.6
ENV DEBIAN_FRONTEND=noninteractive TZ=Asia/Seoul LANG=C.UTF-8 LC_ALL=C.UTF-8 \
    POWERSHELL_TELEMETRY_OPTOUT=1 DOTNET_CLI_TELEMETRY_OPTOUT=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update && apt-get install -y --no-install-recommends \
      python3 python-is-python3 python3-pip python3-requests python3-pandas python3-openpyxl \
      nodejs gawk ca-certificates curl wget jq file less zip unzip tzdata libicu74 \
 && case "$(dpkg --print-architecture)" in arm64) arch=arm64 ;; amd64) arch=x64 ;; *) exit 1 ;; esac \
 && curl -fsSL -o /tmp/pwsh.tgz "https://github.com/PowerShell/PowerShell/releases/download/v${PWSH_VERSION}/powershell-${PWSH_VERSION}-linux-${arch}.tar.gz" \
 && mkdir -p /opt/microsoft/powershell/7 && tar -xzf /tmp/pwsh.tgz -C /opt/microsoft/powershell/7 && rm /tmp/pwsh.tgz \
 && chmod +x /opt/microsoft/powershell/7/pwsh \
 && ln -s /opt/microsoft/powershell/7/pwsh /usr/local/bin/pwsh && ln -s /usr/local/bin/pwsh /usr/local/bin/powershell \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 10001 -s /bin/bash agent && mkdir -p /workspace && chown agent:agent /workspace
# run_notebook_cell: the Jupyter kernel layer (image/notebook/install.sh).
COPY image/notebook/ /opt/klass/notebook/
RUN sh /opt/klass/notebook/install.sh
USER agent
WORKDIR /workspace
