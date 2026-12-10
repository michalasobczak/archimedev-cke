#!/usr/bin/env bash
# CI for CKE. Usage: scripts/ci.sh [build|test|all]   (default: all)
#   build – python3 -m compileall + node --check on the page's inline scripts (if node is available)
#   test  – unittest discovery in tests/
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

tmp_base="${TMPDIR:-/tmp}"
tmp_base="${tmp_base%/}"
export PYTHONPYCACHEPREFIX="$tmp_base/cke-pycache"

step_compile() {
  echo "==> compileall"
  python3 -m compileall -q cke tests
  echo "compileall OK"
}

step_node() {
  echo "==> node --check"
  if ! command -v node >/dev/null 2>&1; then
    echo "SKIPPED: no node in PATH."
    return 0
  fi
  local tmp f
  tmp="$(mktemp -d "$tmp_base/cke-js.XXXXXX")"
  python3 - "$tmp" cke/static/index.html <<'PY'
import os, re, sys
out = sys.argv[1]
for p in sys.argv[2:]:
    src = open(p, encoding="utf-8").read()
    for i, s in enumerate(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", src, re.S)):
        with open(os.path.join(out, os.path.basename(p) + "." + str(i) + ".js"), "w", encoding="utf-8") as fh:
            fh.write(s)
PY
  for f in "$tmp"/*.js; do
    [ -e "$f" ] || continue
    node --check "$f" || { rm -rf "$tmp"; return 1; }
  done
  rm -rf "$tmp"
  echo "node --check OK"
}

step_test() {
  echo "==> tests (unittest)"
  CKE_QUIET=1 python3 -m unittest discover -s tests -t .
}

case "${1:-all}" in
  build) step_compile; step_node ;;
  test)  step_test ;;
  all)   step_compile; step_node; step_test ;;
  *) echo "Usage: $0 [build|test|all]" >&2; exit 2 ;;
esac
