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
super-admin grants it to the roles that should have it. Console admins and
super-admin roles hold every permission, this one included, so they can connect
without a grant.

To work on the register (the POS surface), the account also needs **register
access** (`pos.register.access`), the same permission the iPad checks.

### Claude (claude.ai, desktop, mobile)

1. Settings → Connectors → **Add custom connector**.
2. Name: `Melting Moments`. URL: `https://api.meltingmomentscakes.com/mcp`.
   Leave the OAuth client ID/secret blank — Claude registers itself.
3. Click **Connect**. The admin console opens; sign in if asked.
4. On the consent screen, choose whether to **Allow changes** (it starts off,
   which means read-only), then **Allow**. Approve only a connection you just
   started yourself.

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

An ended connection is revoked, not paused: giving the permission back or
reactivating the account does not bring it back. Connect again instead.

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
customer addresses, payment webhooks). Routes Claude can otherwise reach still
refuse to set a staff password or PIN, or to issue or show a device pairing
code: those stay with a person in the console.

**Retrying writes.** `api_mutate` takes an optional `idempotency_key`, sent as
the `Idempotency-Key` header, so a route that honours it will not repeat a
write if Claude retries after a timeout. A call that runs past 60 seconds is
reported as timed out; it may still have completed.

**Large results** are cut to about 40,000 characters by dropping trailing list
items, so what comes back is still valid JSON, with a note saying how many
items were left out. Ask for a smaller page or a filter.

## Security model

- **It is you.** Each tool call becomes an ordinary request to the admin or POS
  API carrying a five-minute token for your account. The route's own
  permission check, validation and audit logging run as they do in the
  console: the audit log records the action under your name, marked with the
  app that made it (`changes.via`, e.g. `mcp:Claude`). The token names the app
  in an RFC 8693 `act` claim, which is how routes that set credentials tell a
  connected app from a person.
- **OAuth 2.1, by the book.** Protected-resource metadata (RFC 9728),
  authorization-server metadata (RFC 8414), dynamic client registration
  (RFC 7591), PKCE with S256 only, tokens bound to this server's `/mcp`
  (RFC 8707; a request for another resource is refused), token revocation
  (RFC 7009), and the issuer on the redirect (RFC 9207).
- **Tokens are opaque and short.** Access tokens last an hour, refresh tokens
  30 days and rotate on every use; only SHA-256 hashes are stored. Replaying
  any refresh token the connection has already spent revokes the whole
  connection. A token spent within the last 30 seconds is refused but does not
  revoke, because two parallel refreshes are not an attack. Replaying an
  authorization code while it is still valid revokes the connection it made.
  A password change ends every connection, including a code not yet
  exchanged.
- **Redirects are checked.** A client may only register `https` redirect URIs
  (or `http` to this machine, for Claude Code), at most five. The consent
  screen shows where access will be sent, and warns when it is not Claude, or
  when it is a program on this computer, whose name proves nothing.
  Registrations that never connect are cleared after a day, and registration is
  capped per hour.
- **Read-only is enforced server-side**, not by the client's good manners.
  Write is granted only if the app asked for it and you ticked it.
- **Bounded.** 240 calls a minute per connection, batches of at most 20 (and
  none on protocol 2025-06-18 or later, as the spec requires), 60 seconds per
  call.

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
| `app/models/mcp.py`, migration `336_mcp_oauth` | `mcp_clients`, `mcp_authorization_codes`, `mcp_grants`, `mcp_spent_refresh_tokens`. |
| `app/core/permissions.py` `ensure_person` | Refuses a connected app on routes that set credentials. |
| `apps/admin/app/(dashboard)/mcp/authorize/page.tsx` | Consent screen. |
| `apps/admin/app/(dashboard)/security/page.tsx` | Connected apps. |
