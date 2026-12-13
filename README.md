# mcp-silverbullet

MCP server for [SilverBullet](https://silverbullet.md). It runs next to
SilverBullet, talks to its `/.fs` HTTP API, and serves MCP over
Streamable HTTP at `http://127.0.0.1:8000/mcp`.

## Tools

Each tool's description (`tools/list`) states its contract: return
shape, paging, preconditions and errors.

- Pages: `read_page`, `page_exists`, `write_page`, `create_page`,
  `delete_page`, `move_page`, `list_pages`, `diff_pages`
- Edits (read, edit, write back with `If-Match`; `dry_run`, auto-retry
  on a concurrent edit): `append_to_page`, `prepend_to_page`,
  `patch_page_lines`, `patch_page_replace`, `check_task`
- Search: `search_index` (SilverBullet's server-side index; no page bodies
  travel)
- Tasks: `list_tasks`
- Attachments (non-`.md` files by exact path, base64, byte-exact):
  `read_attachment`, `write_attachment`, `move_attachment`,
  `delete_attachment`. Both move tools rewrite backlinks by default.
- Server: `server_info` (version), `eval_lua` (needs SilverBullet's
  Runtime API, i.e. Chrome on the server)
- Resource: `silverbullet://page/{name}`
- Journal tools, only when enabled (they read the space directory
  directly): `search_pages`, `pages_touching_topic`, `find_backlinks`,
  `journal_histogram`, `tag_summary`, `recent_pages`

Page names get `.md` appended unless they already end in `.md`, so
`Report.shortlist` reaches `Report.shortlist.md`.
`read_page` and `list_pages` page their results; follow `next_offset` until
it is `null`.

## Run

Needs Nix, or Python 3.11–3.13 with [uv](https://docs.astral.sh/uv/),
and a running SilverBullet.

```bash
export MCP_SILVERBULLET_SB_URL=http://127.0.0.1:3000
# JWT mode (default), e.g. behind Cloudflare Access:
export MCP_SILVERBULLET_JWT_ISSUER=https://<team>.cloudflareaccess.com
export MCP_SILVERBULLET_JWT_AUDIENCE=<access-app-aud-tag>
export MCP_SILVERBULLET_JWT_JWKS_URL=https://<team>.cloudflareaccess.com/cdn-cgi/access/certs
# or a static shared secret:
# export MCP_SILVERBULLET_AUTH_MODE=static MCP_SILVERBULLET_TOKEN=$(openssl rand -hex 32)
nix run .#mcp-silverbullet      # or: uv sync && uv run mcp-silverbullet
```

Cloudflare Access, nginx and cloudflared setup:
[`docs/cloudflare-setup.md`](docs/cloudflare-setup.md).

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `MCP_SILVERBULLET_AUTH_MODE` | `jwt` | `jwt` or `static` |
| `MCP_SILVERBULLET_TOKEN` | | Bearer secret for `static` mode |
| `MCP_SILVERBULLET_JWT_ISSUER` | | Required in `jwt` mode |
| `MCP_SILVERBULLET_JWT_AUDIENCE` | | Required in `jwt` mode |
| `MCP_SILVERBULLET_JWT_JWKS_URL` | | Required in `jwt` mode |
| `MCP_SILVERBULLET_JWT_ALGORITHMS` | `RS256` | Comma-separated allow-list |
| `MCP_SILVERBULLET_JWT_LEEWAY_SECONDS` | `30` | Clock skew |
| `MCP_SILVERBULLET_SB_URL` | `http://127.0.0.1:3000` | SilverBullet origin |
| `MCP_SILVERBULLET_SB_TOKEN` | `MCP_SILVERBULLET_TOKEN` | Bearer sent to SilverBullet; empty sends none |
| `MCP_SILVERBULLET_RESOURCE_URL` | `http://127.0.0.1:8000/mcp` | Public URL for OAuth discovery |
| `MCP_SILVERBULLET_HOST` / `_PORT` | `127.0.0.1` / `8000` | Bind address |
| `MCP_SILVERBULLET_ALLOWED_HOSTS` | | Extra `Host` values, comma-separated |
| `MCP_SILVERBULLET_JOURNAL_TOOLS` | | `1` enables journal tools |
| `MCP_SILVERBULLET_SPACE_PATH` | | Space directory; required by journal tools |
| `MCP_SILVERBULLET_LIST_PAGES_HYDRATE_ETAGS` | | `1` fills `list_pages` etags (one GET per row) |
| `MCP_SILVERBULLET_LOG_LEVEL` | `INFO` | `DEBUG` also logs redacted inbound HTTP |
| `MCP_SILVERBULLET_DEBUG` | | `1` is the same as `LOG_LEVEL=DEBUG` |

uvicorn's `Invalid HTTP request received` usually means HTTP/2 or TLS
reached this HTTP/1.1 port. With `DEBUG`, the bridge logs which one.

## Dev

```bash
uv run --with pytest --with pytest-asyncio --with respx pytest -q
nix flake check
```

Live end-to-end tests run when `MCP_SILVERBULLET_LIVE_SB_URL` and
`MCP_SILVERBULLET_LIVE_SB_TOKEN` are set, and skip otherwise. License: MIT.
