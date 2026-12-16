# The fake internet's CA as a thin layer over the CA-free base, so HTTPS to any host verifies inside the sandbox.
# Built by build.sh with a context holding only sandbox-ca.crt (the CA key never enters a build context).
ARG BASE=klass-sandbox-base:latest
FROM ${BASE}
USER root
COPY sandbox-ca.crt /usr/local/share/ca-certificates/klass-sandbox-ca.crt
RUN update-ca-certificates
ENV NODE_EXTRA_CA_CERTS=/usr/local/share/ca-certificates/klass-sandbox-ca.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
USER agent
WORKDIR /workspace
