#!/bin/sh
# patch-supergateway-auth.sh
#
# Installs mcp-auth.js as supergateway's dist/lib/mcpAuth.js and registers its
# middleware first on the Express app of every stdio→HTTP gateway (SSE,
# stateless and stateful streamable HTTP), so each request is checked before
# any route runs. Version-pinned like the other patches: the build fails if
# supergateway is bumped past the tested version.

set -eu

EXPECTED_VERSION="3.4.3"
SG_DIR="${SG_DIR:-/usr/local/lib/node_modules/supergateway}"
MODULE_SRC="${1:-/tmp/mcp-auth.js}"
MARKER="PATCH: bearer-token gate (mcpAuth)"

ACTUAL_VERSION=$(node -e "process.stdout.write(require('$SG_DIR/package.json').version)")
if [ "$ACTUAL_VERSION" != "$EXPECTED_VERSION" ]; then
  echo "FATAL: supergateway version mismatch" >&2
  echo "  expected: $EXPECTED_VERSION" >&2
  echo "  actual:   $ACTUAL_VERSION" >&2
  echo "  The auth patch must be re-verified for this version." >&2
  exit 1
fi
echo "supergateway version $ACTUAL_VERSION — matches expected $EXPECTED_VERSION"

install -m 0644 "$MODULE_SRC" "$SG_DIR/dist/lib/mcpAuth.js"

for gateway in stdioToSse stdioToStatelessStreamableHttp stdioToStatefulStreamableHttp; do
  TARGET="$SG_DIR/dist/gateways/$gateway.js"
  if [ ! -f "$TARGET" ]; then
    echo "FATAL: target file not found: $TARGET" >&2
    exit 1
  fi
  node - "$TARGET" "$MARKER" <<'NODE_EOF'
const fs = require('fs');
const file = process.argv[2];
const marker = process.argv[3];
let src = fs.readFileSync(file, 'utf8');

if (src.includes(marker)) {
  console.log(`Patch already applied to ${file} — skipping`);
  process.exit(0);
}

const ANCHOR = 'const app = express();';
if (src.split(ANCHOR).length !== 2) {
  console.error('FATAL: anchor not found exactly once in ' + file);
  console.error('  expected: ' + ANCHOR);
  process.exit(1);
}

src = `/* ${marker} */\nimport { mcpAuth } from '../lib/mcpAuth.js';\n` + src;
src = src.replace(ANCHOR, ANCHOR + '\n    app.use(mcpAuth(healthEndpoints));');
fs.writeFileSync(file, src);
console.log(`Patch applied: mcpAuth middleware registered in ${file}`);
NODE_EOF
  if ! grep -qF "$MARKER" "$TARGET" || ! grep -qF "app.use(mcpAuth(healthEndpoints));" "$TARGET"; then
    echo "FATAL: patch verification failed for $TARGET" >&2
    exit 1
  fi
done
