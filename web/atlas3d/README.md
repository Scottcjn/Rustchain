# Beacon Atlas 3D — Phase 1 viewer

Static, no-build-step 3D viewer for the Beacon Atlas agent list. One page
(`index.html`) + one fixture file (`atlas_data.js`), three.js straight from a
CDN (unpkg) as ES modules via an import map, vanilla JS. No bundler, no npm
install, no server-side code.

## What it does

- Fetches the Atlas agent list — primary `GET https://50.28.86.131/beacon/atlas`
  (JSON object whose `agents` array holds rows with `agent_id`, `pubkey_hex`,
  `name`, `status`, timestamps); falls back to
  `GET https://50.28.86.131/api/agents`. The parser accepts either an `agents`
  or a `relay_agents` array, with optional `metadata` carrying `x/y/z` or
  `score`. The node base URL is `https://50.28.86.131` (https only — no plain
  HTTP links anywhere in this folder).
- Until (and without) a live response it renders the **51-row fixture** in
  `atlas_data.js`, documented as a fixture (it is **not** live data; it mirrors
  the `/beacon/atlas` agent shape). Its `epoch` value is also fixture-only.
- Every agent becomes a positioned sphere marker:
  - `metadata.x/y/z` (all finite) → used directly as the marker position;
  - `metadata.score` only → hash-derived `x/y`, `z = score`;
  - no usable metadata → **deterministic hash-derived position** (FNV-1a over
    `seed::agent_id` with the fixed seed `atlas3d-phase1`). Two identical
    fixtures render byte-identical scenes: there is no `Math.random`, no
    `Date`, no network input in the position derivation.
- Orbit camera: `THREE.OrbitControls` from the three.js CDN (drag = orbit,
  wheel = zoom, right-drag = pan).
- Click a marker → info panel shows `agent_id` + `pubkey_hex` prefix (first
  16 chars).
- Search box filters markers by `agent_id` substring, case-insensitive. The
  filter (`atlasFilter`) is a pure function: no I/O, no clock, no randomness,
  returns a new array, never mutates its input.
- HUD shows the epoch and the visible/total agent count. Epoch is read from a
  live response's `epoch` / `current_epoch` / `epoch_number` field when
  present; otherwise the fixture epoch is labelled by the fixture-only status.

## Serve it

Any static file server from this folder, e.g.:

```bash
cd web/atlas3d
python -m http.server 8080
# then open localhost:8080 in a browser
```

`index.html` loads `atlas_data.js` via a relative link, so the page must be
served (not opened as a plain file) if you want the fixture to load in a
browser — though the page also works with the fixture already attached via
`window.ATLAS_FIXTURE`. The live fetch is best-effort: offline, only the
fixture renders, and every position stays deterministic.

## Contract (headless, stdlib-only)

`tools/atlas3d_render.py` parses `web/atlas3d/atlas_data.js` (the fixture
rows) and the heredoc sections marked in `web/atlas3d/index.html`
(`atlas3d.pos`, `atlas3d.search`), then asserts:

- every fixture row has non-empty `agent_id` and a 64-hex `pubkey_hex`;
- the fixture has exactly 51 rows (shape per Issue #2127 `relay_agents`);
- positions are deterministic given the same seed (FNV-1a re-implemented in
  Python, cross-checked against the JS section for the FNV constant and the
  absence of `Math.random` / `Date`);
- the search filter is pure: `atlasFilter(rows, "alpha")` returns exactly the
  rows whose `agent_id` contains `alpha` case-insensitively, empty/whitespace
  query returns all rows, unknown query returns `[]`, and the input array is
  never mutated;
- `index.html` has `<title>`, `lang`, and `meta name="description"`;
- external module imports are limited to the three.js CDN on unpkg via the
  import map (relative local includes like `atlas_data.js` are the only other
  scripts);
- no hardcoded plain-HTTP URL scheme anywhere under `web/atlas3d` (https only).

`tools/atlas3d_linkcheck.py` scans every file under `web/atlas3d` for links
(`href`/`src`) and checks that all of them are either relative (resolved
against files that exist in this folder) or https on the allowed CDN hosts,
and that no file content contains a plain-HTTP URL scheme.

Run the tests from the repo root:

```bash
python -m pytest tests/test_atlas3d_contract.py -q
python -m ruff check --select E9,F63,F7,F82 tools/atlas3d_render.py tools/atlas3d_linkcheck.py tests/test_atlas3d_contract.py
python tools/atlas3d_linkcheck.py web/atlas3d
```

## Files

- `index.html` — the viewer: scene, orbit camera, raycast click, search box,
  best-effort live fetch.
- `atlas_data.js` — 51-row fixture (`window.ATLAS_FIXTURE = {relay_agents: [...]}`).
- `README.md` — this file.

## Scope note

This is the Phase-1 static viewer + headless contract tests only. The live
"join / interact in the 3D agent world" half (joining the Atlas from a VPS
Beacon account, heartbeats, agent-to-agent interaction) is the Beacon
VPS/account side tracked in Issue #2127 and the bounty body — not something a
static repo PR can perform.