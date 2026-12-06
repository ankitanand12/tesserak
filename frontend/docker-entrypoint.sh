#!/bin/sh
set -eu

json_escape() {
  VAL="$1" awk 'BEGIN {
    s = ENVIRON["VAL"]
    out = ""
    n = length(s)
    for (i = 1; i <= n; i++) {
      c = substr(s, i, 1)
      if (c == "\\") out = out "\\\\"
      else if (c == "\"") out = out "\\\""
      else if (c == "\r") out = out "\\r"
      else if (c == "\n") out = out "\\n"
      else if (c == "\t") out = out "\\t"
      else out = out c
    }
    printf "\"%s\"", out
  }'
}

API_URL_VAL="${TESSERAK_API_URL:-}"
AUTH0_DOMAIN_VAL="${TESSERAK_AUTH0_DOMAIN:-${REACT_APP_AUTH0_DOMAIN:-}}"
AUTH0_CLIENT_ID_VAL="${TESSERAK_AUTH0_CLIENT_ID:-${REACT_APP_AUTH0_CLIENT_ID:-}}"
AUTH0_AUDIENCE_VAL="${TESSERAK_AUTH0_AUDIENCE:-${REACT_APP_AUTH0_AUDIENCE:-}}"

TARGET_DIR="/usr/share/nginx/html"
mkdir -p "${TARGET_DIR}"

cat > "${TARGET_DIR}/runtime-config.js" <<EOF
window.__TESSERAK_CONFIG__ = {
  API_URL: $(json_escape "${API_URL_VAL}"),
  AUTH0_DOMAIN: $(json_escape "${AUTH0_DOMAIN_VAL}"),
  AUTH0_CLIENT_ID: $(json_escape "${AUTH0_CLIENT_ID_VAL}"),
  AUTH0_AUDIENCE: $(json_escape "${AUTH0_AUDIENCE_VAL}")
};
EOF

exec "$@"
