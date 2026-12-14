// Bearer-token gate for every HTTP endpoint supergateway serves.
// Installed as supergateway/dist/lib/mcpAuth.js and wired in by
// patch-supergateway-auth.sh after `const app = express()` in each gateway.
//
// MCP_AUTH_TOKEN      the token every request must carry as `Authorization: Bearer <token>`
// MCP_AUTH_DISABLED   "true" serves without a token when none is set (a set
//                     token is always checked); anything else with an empty
//                     token stops the process at startup
// Health endpoints (--healthEndpoint) stay open so probes need no token, and
// so does OPTIONS: a CORS preflight carries no Authorization header and the
// cors middleware that answers it is registered after this gate.
import { timingSafeEqual } from 'node:crypto';

const token = process.env.MCP_AUTH_TOKEN ?? '';
const disabled = (process.env.MCP_AUTH_DISABLED ?? '').toLowerCase() === 'true';

if (!token && !disabled) {
  console.error('[mcp-auth] MCP_AUTH_TOKEN is not set. Set it, or set MCP_AUTH_DISABLED=true to serve without one.');
  process.exit(1);
}
if (!token) {
  console.error('[mcp-auth] MCP_AUTH_DISABLED=true: serving without a token');
}

const expected = Buffer.from(token);

function presented(req) {
  const [scheme, ...rest] = (req.headers.authorization ?? '').split(' ');
  if (scheme.toLowerCase() !== 'bearer') return Buffer.alloc(0);
  return Buffer.from(rest.join(' ').trim());
}

export function tokenMatches(candidate) {
  // Length leaks nothing useful; timingSafeEqual needs equal lengths.
  return candidate.length === expected.length && timingSafeEqual(candidate, expected);
}

export function mcpAuth(healthEndpoints = []) {
  const open = new Set(healthEndpoints);
  return (req, res, next) => {
    if (!token || req.method === 'OPTIONS' || (req.method === 'GET' && open.has(req.path)) || tokenMatches(presented(req))) {
      return next();
    }
    res.status(401).set('WWW-Authenticate', 'Bearer').json({ error: 'Unauthorized: missing or invalid bearer token' });
  };
}
