"""
The MCP server: Claude, connected as a signed-in staff member.

What belongs here is the machinery that lets an MCP client reach the admin and
register APIs **as a user** — and nothing that duplicates what those APIs do.

* `oauth_service` — the authorization server: client registration, the consent
  code, token issue/rotation/revocation, and resolving a bearer token to the
  user it acts for.
* `catalogue` — the operations an MCP client may call, derived from the two
  apps' live route tables, and the rule that decides which are exposed.
* `dispatch` — runs one operation by sending the real route an in-process HTTP
  request carrying a short-lived access token for the user. Validation,
  permission checks, audit rows and side effects are the route's own.
* `protocol` — the JSON-RPC surface (initialize, tools/list, tools/call) and
  the five tools built on the above.

A business rule implemented here is a bug: if Claude needs to do something the
console cannot, the fix is a route (with its `require(...)`), which the MCP then
exposes on its own. See CLAUDE.md rule 12.

Import the module you need (`from app.services.mcp import catalogue`); this
package exports nothing, like `app.services` itself.
"""
