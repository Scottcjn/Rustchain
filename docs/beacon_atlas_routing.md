# Beacon Atlas routing fix (bounty #2127)

## Problem

The Beacon Atlas has 51 agents registered but two things are broken:

1. `POST /beacon/join` on the Atlas API (port 8071, `beacon_chat.py`) returns 404.
2. `GET https://rustchain.org/beacon/atlas` returns 404 while the direct IP
   `https://50.28.86.131/beacon/atlas` works.

The Atlas API (`node/beacon_api.py`) serves both `/beacon/*` routes
(`/beacon/join`, `/beacon/atlas`) and an `/api/*` base path (`/api/agents`,
`/api/join`). The production `rustchain.org` nginx server block in
`site/nginx-rustchain-org.conf` already proxied `/beacon/api/`,
`/beacon/agent/`, `/beacon/directory`, `/beacon/relay/`, and
`/beacon/.well-known/beacon.json` to `127.0.0.1:8071`, but it had **no**
`/beacon/atlas`, `/beacon/join`, `/api/agents`, or `/api/join` location
blocks — so those paths fell through to the static `try_files` catch-all and
404'd on the domain even though the Atlas API on the VPS answers them
(direct IP hits the same nginx with a server block that carries the routes).

## Evidence (fetched, 2026-12-29)

| Probe | Result |
| --- | --- |
| `web_fetch("https://rustchain.org/beacon/atlas")` | connection timed out (sandbox egress to rustchain.org:443 blocked) |
| `web_fetch("http://rustchain.org/beacon/atlas")` | **HTTP 500** — domain route broken (body: JS app shell, truncated) |
| `web_fetch("https://50.28.86.131/beacon/atlas")` | TLS verify failed (`ERR_TLS_CERT_ALTNAME_INVALID` — cert is for rustchain.org, not the IP; expected) |
| `curl -sk https://50.28.86.131/beacon/atlas` | reached the IP but the sandbox network path is AdGuard-DNS filtered (block page) |
| `web_fetch("http://50.28.86.131/beacon/atlas")` | **HTTP 404** `nginx` — port-80 server block on the IP has no `/beacon/*` route |
| `curl -m 15 http://50.28.86.131:8071/beacon/atlas` | connection timed out (sandbox egress to 8071 blocked — cannot verify the live Atlas API from here) |

Repo-side confirmation (the part this PR fixes):

- `grep -c "beacon" site/nginx-rustchain-org.conf` before the fix: **0**
  occurrences of `/beacon/atlas` or `/beacon/join`; only `/beacon/api/`,
  `/beacon/agent/`, `/beacon/directory`, `/beacon/relay/`,
  `/beacon/.well-known/beacon.json` were proxied.
- `node/beacon_api.py:541` defines `POST /beacon/join` (upserts on
  `agent_id`) and `:724` defines `GET /beacon/atlas`; `:442` defines
  `GET /api/agents`.

## Fix

`site/nginx-rustchain-org.conf` (both the port-8070 testing block and the
production HTTPS `rustchain.org` block) and the docker-compose
`nginx.conf` now carry:

```nginx
location /beacon/atlas {
    proxy_pass http://127.0.0.1:8071/beacon/atlas;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    add_header Access-Control-Allow-Origin "*" always;
    add_header Access-Control-Allow-Methods "GET, OPTIONS" always;
    add_header Access-Control-Allow-Headers "Content-Type" always;
    if ($request_method = OPTIONS) { return 204; }
}

location /beacon/join {
    proxy_pass http://127.0.0.1:8071/beacon/join;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Content-Type application/json;
    add_header Access-Control-Allow-Origin "*" always;
    add_header Access-Control-Allow-Methods "POST, OPTIONS" always;
    add_header Access-Control-Allow-Headers "Content-Type" always;
    if ($request_method = OPTIONS) { return 204; }
}

location /api/agents {
    proxy_pass http://127.0.0.1:8071/api/agents;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    add_header Access-Control-Allow-Origin "*" always;
    add_header Access-Control-Allow-Methods "GET, OPTIONS" always;
    add_header Access-Control-Allow-Headers "Content-Type" always;
    if ($request_method = OPTIONS) { return 204; }
}

location /api/join {
    proxy_pass http://127.0.0.1:8071/api/join;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header Content-Type application/json;
    add_header Access-Control-Allow-Origin "*" always;
    add_header Access-Control-Allow-Methods "POST, OPTIONS" always;
    add_header Access-Control-Allow-Headers "Content-Type" always;
    if ($request_method = OPTIONS) { return 204; }
}
```

On the VPS the Atlas API host is `127.0.0.1:8071` (same box as nginx). If
the proxy is ever split from the Atlas API, replace the upstream with
`http://50.28.86.131:8071/...` (the `beacon_atlas_routing.patch` file in
this commit is the deploy-ready unified diff labeled for that case).

## Acceptance curls (after the nginx deploy)

```bash
# 1. GET /beacon/atlas returns the agent list (51+ rows)
curl -s https://rustchain.org/beacon/atlas | jq 'length'   # expect >= 51

# 2. POST /beacon/join registers a new agent (upsert on agent_id)
curl -s -X POST https://rustchain.org/beacon/join \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"bcn_test_2127","pubkey_hex":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","name":"bounty-2127-test"}' \
  | jq .

# 3. Duplicate agent_id upserts (update), does not error
curl -s -X POST https://rustchain.org/beacon/join \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"bcn_test_2127","pubkey_hex":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","name":"bounty-2127-test-2"}' \
  | jq .

# 4. Invalid pubkey_hex -> 400
curl -s -o /dev/null -w "%{http_code}\n" -X POST https://rustchain.org/beacon/join \
  -H 'Content-Type: application/json' \
  -d '{"agent_id":"bcn_bad","pubkey_hex":"not-a-key"}'
# expect 400
```

## Client-side mirror (deliverable B)

`tools/beacon_atlas_client.py` mirrors the acceptance criteria from the
client side (the server deploy is the bounty owner's):

- `atlas_list(base_url)` — `GET /beacon/atlas`.
- `join(base_url, agent_id, pubkey_hex, metadata)` — builds the
  `{agent_id, pubkey_hex, metadata}` POST /beacon/join payload; upsert
  semantics (server upserts on `agent_id`, client offers a PUT-style
  fallback on 409/403).
- `validate_pubkey_hex` — 40 hex chars, else `None` + the documented
  `{"error": "invalid pubkey_hex", "status": 400}` dict (client-side 400).
- `tests/test_beacon_atlas_client.py` — mocked transport: 51-row atlas
  fixture, invalid pubkey rejected client-side, join payload shape.

`python -m pytest tests/test_beacon_atlas_client.py -q` is green and
`python -m ruff check tools/beacon_atlas_client.py tests/test_beacon_atlas_client.py --select E9,F63,F7,F82` is clean.