# Beacon Atlas 3D: phase 1 viewer

Static, no-build-step 3D viewer for the Beacon agent list. One page
(`index.html`), one helper file (`atlas_core.js`), and the three.js r161 copy
already vendored in `web/museum/vendor/`. Nothing is loaded from a CDN.

## What it does

- Loads the agent list from the same origin that serves the page:
  `GET /beacon/atlas`, then `GET /beacon/api/agents` if the first fails.
  The response is a plain JSON array of
  `{agent_id, name, relay, status, ...}` (`status` is `active` or
  `presumed_dead`). `{agents: [...]}` and `{relay_agents: [...]}` are accepted
  too.
- Shows only what the service returned. If neither request yields agents the
  page shows an empty state. There is no placeholder data.
- Every agent becomes a sphere at a deterministic position (FNV-1a over
  `seed::agent_id`, fixed seed `atlas3d-phase1`), so an agent stays in the same
  place between visits.
- Active agents are bright and coloured; agents that are not active are small,
  grey and dimmed. The header shows total, active and inactive counts, and an
  "active only" checkbox hides the inactive ones.
- Search filters by `agent_id` or `name`, case-insensitive.
- Click a marker for name, `agent_id`, status, relay/native, and provider and
  model when the service reports them.
- The epoch comes from `GET /epoch` on the same origin when that is reachable.

Agent fields are remote input: they are length-limited in `normalizeAgents`
and written to the page with text nodes only.

## Serve it

The page uses same-origin paths, so it has to be served by a host that also
answers `/beacon/atlas` or `/beacon/api/agents` (for example behind the same
nginx as the Beacon service). The relative import of `../museum/vendor/` means
`web/atlas3d/` and `web/museum/vendor/` must be published side by side.

Opened from a plain static server with no Beacon routes, it shows the empty
state.

## Check it

```
python tools/atlas3d_render.py tests/fixtures/atlas3d_agents_sample.json
python tools/atlas3d_linkcheck.py web/atlas3d
python -m pytest tests/test_atlas3d_contract.py -q
```

`tests/fixtures/atlas3d_agents_sample.json` is 14 rows copied from the real
`/beacon/api/agents` response (8 active, 6 presumed dead). It is test input
only and is not loaded by the page. The tests that run `atlas_core.js` need
`node` on the PATH and are skipped without it.
