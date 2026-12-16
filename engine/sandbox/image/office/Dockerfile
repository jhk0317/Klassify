# run_macro: headless LibreOffice Calc (Basic with VBA compatibility) driven over Python-UNO by runmacro.py.
# Built by build.sh FROM the base image (sandbox user, read-only root and tmpfs layout come from there).
ARG BASE=klass-sandbox:latest
FROM ${BASE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-core-nogui libreoffice-calc-nogui python3-uno \
 && rm -rf /var/lib/apt/lists/* /usr/share/doc/* /usr/share/man/* /usr/lib/libreoffice/CREDITS.fodt \
      /usr/lib/libreoffice/share/gallery /usr/lib/libreoffice/share/template /usr/lib/libreoffice/share/wizards
COPY image/office/runmacro.py /opt/klass/office/runmacro.py
USER agent
WORKDIR /workspace
