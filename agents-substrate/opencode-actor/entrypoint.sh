#!/bin/sh
set -eu

mkdir -p /workspace/home /workspace/repo /workspace/xdg-data /workspace/xdg-state /workspace/xdg-cache

sys_ca=/etc/ssl/certs/ca-certificates.crt
ate_ca=/run/ate/egress-trust-bundle/trust-bundle.pem
merged_ca=/tmp/ca-bundle.pem

if [ -f "${ate_ca}" ]; then
  { cat "${sys_ca}"; echo; cat "${ate_ca}"; } > "${merged_ca}"
  export SSL_CERT_FILE="${merged_ca}"
  export CURL_CA_BUNDLE="${merged_ca}"
  export GIT_SSL_CAINFO="${merged_ca}"
  export NODE_EXTRA_CA_CERTS="${ate_ca}"
fi

cd /workspace/repo
exec opencode serve --hostname 0.0.0.0 --port 4096
