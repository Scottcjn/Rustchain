# Beacon Atlas routing fix (bounty #2127)

## Problem

`GET https://rustchain.org/beacon/atlas` returns 404, while the same path on
the node's IP returns the agent list. `POST /beacon/join` has the same gap on
the domain.

`site/nginx-rustchain-org.conf` already proxied `/beacon/api/`,
`/beacon/agent/`, `/beacon/directory`, `/beacon/relay/` and
`/beacon/.well-known/beacon.json` to the Beacon service on `127.0.0.1:8071`,
but had no block for `/beacon/atlas` or `/beacon/join`, so those two fell
through to the static catch-all.

Routes in `node/beacon_api.py`: `POST /beacon/join`, `GET /beacon/atlas`,
`GET /api/agents`. There is no `/api/join` route.

## Observed (read-only requests, 2026-12-30)

| Request | Result |
| --- | --- |
| `GET https://rustchain.org/beacon/atlas` | 404 |
| `GET https://50.28.86.131/beacon/atlas` (certificate check off) | 200, JSON list of agents |
| `GET https://rustchain.org/beacon/api/agents` | 200, same list (existing `/beacon/api/` block) |

## Fix

Both server blocks in `site/nginx-rustchain-org.conf` gain two exact-match
locations:

```nginx
location = /beacon/atlas {
    proxy_pass http://127.0.0.1:8071/beacon/atlas;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}

location = /beacon/join {
    proxy_pass http://127.0.0.1:8071/beacon/join;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Notes:

- No `add_header Access-Control-Allow-Origin` in these blocks. The running
  service already sends that header; the existing `/beacon/api/` block adds a
  second copy, and `GET https://rustchain.org/beacon/api/agents` currently
  returns `Access-Control-Allow-Origin: *` twice, which browsers reject for
  cross-origin reads. That existing block is not changed here.
- The client's `Content-Type` is passed through unchanged.
- The agent list was already public at `/beacon/api/agents`, so no top-level
  `/api/agents` route is added.

**The repository file is not deployed automatically.** The live site changes
only when this config is rolled out on the server and nginx is reloaded
(`nginx -t` first).

## Checks after the rollout

```bash
# 1. The agent list is reachable on the domain
curl -s -o /dev/null -w "%{http_code}\n" https://rustchain.org/beacon/atlas   # expect 200

# 2. Exactly one CORS header
curl -s -D - -o /dev/null https://rustchain.org/beacon/atlas | grep -ci access-control-allow-origin   # expect 1

# 3. A malformed key is refused (this request registers nothing)
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://rustchain.org/beacon/join \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"bcn_bad","pubkey_hex":"not-a-key"}'                         # expect 400
```

## Client

`tools/beacon_atlas_client.py`:

- `atlas_list(base_url)`: `GET /beacon/atlas`. Accepts a bare list (what the
  site answered on 2026-12-30) or `{"agents": [...]}` (what
  `node/beacon_api.py` answers).
- `join(base_url, agent_id=..., pubkey_hex=..., name=None, coinbase_address=None)`:
  `POST /beacon/join`, reports the server's answer. No retry and no "upsert"
  path: the server refuses a different key for an existing `agent_id` (403),
  and changes to an existing agent need a signed Beacon request.
- `validate_pubkey_hex`: 64 hex characters (32 bytes), which is what the
  server requires.

`tests/test_beacon_atlas_client.py` runs with no network. It includes contract
tests that drive the real handlers in `node/beacon_api.py` through the client.

```bash
python -m pytest tests/test_beacon_atlas_client.py -q
```
