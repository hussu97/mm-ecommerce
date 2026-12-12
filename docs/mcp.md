# The Melting Moments MCP server

Claude can use the admin console and the register's API **as you**: look up
orders, change a product's price, check stock at a branch, close out a POS
shift. It works through the [Model Context Protocol](https://modelcontextprotocol.io),
from the API at:

```
https://api.meltingmomentscakes.com/mcp
```

Nothing to install, and no key to copy. You sign in with your normal console
login (password or passkey) and approve the connection once.

## Connecting

**Before you start:** your role needs the **Connect Claude (MCP)** permission
(`mcp.connect`, in Roles → Administration). No role has it by default — a
super-admin grants it to the roles that should have it.

### Claude (claude.ai, desktop, mobile)

1. Settings → Connectors → **Add custom connector**.
2. Name: `Melting Moments`. URL: `https://api.meltingmomentscakes.com/mcp`.
   Leave the OAuth client ID/secret blank — Claude registers itself.
3. Click **Connect**. The admin console opens; sign in if asked.
4. On the consent screen, choose whether to **Allow changes** (off = read-only),
   then **Allow**.

On a Team/Enterprise plan an owner may need to add the connector for the
organisation first.

### Claude Code

```bash
claude mcp add --transport http melting-moments https://api.meltingmomentscakes.com/mcp
```

Then run `/mcp` inside Claude Code and pick `melting-moments` to sign in. The
consent screen opens in your browser exactly as above.

### Disconnecting

Console → **Security → Connected apps → Disconnect**. It stops working on the
next call. A connection also ends by itself when:

- your password changes,
- your account is deactivated or stops being staff,
- your role loses `mcp.connect`,
- it goes unused for 30 days.

## What it can do

Exactly what you can do in the console and on the register — no more. The
server exposes five tools:

| Tool | What it does |
|---|---|
| `whoami` | Who the connection acts as, their role and permissions, and whether it may write. |
| `search_operations` | Finds API operations by keyword or area (orders, products, inventory, POS shifts…). |
| `describe_operation` | The parameters and request/response shape of one operation. |
| `api_get` | Calls a read operation. |
| `api_mutate` | Calls a write operation (POST/PUT/PATCH/DELETE). Refused on a read-only connection. |

There is no tool per screen on purpose: Claude searches the API, reads the
operation's contract, and calls it. So a new feature in the console is
available to Claude on the next deploy, with nothing extra to build.

**Never available, by rule:** signing in, passwords, passkeys, and connecting
or disconnecting apps (`/auth/*`, `/mcp/*`); routes only a paired iPad or the
push service may call; and customer-side storefront actions (checkout, cart,
customer addresses, payment webhooks).

## Security model

- **It is you.** Each tool call becomes an ordinary request to the admin or POS
  API carrying a five-minute token for your account. The route's own
  permission check, validation and audit logging run as they do in the
  console: the audit log records the action under your name, from Claude's
  network address.
- **OAuth 2.1, by the book.** Protected-resource metadata (RFC 9728),
  authorization-server metadata (RFC 8414), dynamic client registration
  (RFC 7591), PKCE with S256 only, audience-bound tokens (RFC 8707), token
  revocation (RFC 7009).
- **Tokens are opaque and short.** Access tokens last an hour, refresh tokens
  30 days and rotate on every use; only SHA-256 hashes are stored. Replaying a
  used refresh token or authorization code revokes the whole connection.
- **Redirects are checked.** A client may only register `https` redirect URIs
  (or `http` to this machine, for Claude Code). The consent screen shows where
  access will be sent, and warns when it is not Claude.
- **Read-only is enforced server-side**, not by the client's good manners.

## How it stays in sync with the API (canon rule 12)

The MCP server holds no copy of the API. Its operations are read from the same
route tables the admin and POS apps serve (`app/services/mcp/catalogue.py`), and
each call is dispatched in-process to that app (`dispatch.py`). The rule for
what is exposed:

- every `GET`;
- every write behind a staff gate — `require("perm")`, `get_admin_user`,
  `get_current_staff_user`;
- named exceptions in `catalogue.INCLUDED` / `catalogue.EXCLUDED`, each with
  its reason.

`apps/api/tests/unit/test_mcp_catalogue.py` enforces it: it reads the admin
console's source and fails if the console calls any route (method included)
that the MCP server would refuse, and it fails on any new unexposed write that
is not pinned as customer-facing or public.

## Code map

| File | Role |
|---|---|
| `app/api/v1/mcp.py` | `/mcp` JSON-RPC endpoint, `/oauth/*`, `/.well-known/*`, and the consent/connection routes the console uses. |
| `app/services/mcp/oauth_service.py` | Clients, codes, grants, token rotation, revocation. |
| `app/services/mcp/protocol.py` | MCP lifecycle and the five tools. |
| `app/services/mcp/catalogue.py` | Derives the operation list from the route tables. |
| `app/services/mcp/dispatch.py` | Makes the in-process request as the user. |
| `app/models/mcp.py`, migration `336_mcp_oauth` | `mcp_clients`, `mcp_authorization_codes`, `mcp_grants`. |
| `apps/admin/app/(dashboard)/mcp/authorize/page.tsx` | Consent screen. |
| `apps/admin/app/(dashboard)/security/page.tsx` | Connected apps. |
