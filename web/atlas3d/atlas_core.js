// Beacon Atlas 3D viewer: pure helpers shared by the page and the tests.
// No DOM, no network, no clock, no randomness in this file.
// Browser: loaded as a classic script, exposes window.AtlasCore.
// Node (tests): module.exports.
(function (root, factory) {
  'use strict';
  var api = factory();
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.AtlasCore = api;
})(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  var POS_SEED = 'atlas3d-phase1';
  var MAX_ID_LEN = 128;
  var MAX_TEXT_LEN = 160;

  // BEGIN: atlas3d.pos
  // Deterministic position (FNV-1a 32-bit over seed::agent_id::axis).
  // Same agent_id + seed => same position on every load.
  function fnv1a(str) {
    var h = 0x811c9dc5;
    for (var i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 0x01000193) >>> 0;
    }
    return h >>> 0;
  }
  function deriveMarkerPosition(row, seed) {
    var s = String(seed || POS_SEED);
    var a = String((row && row.agent_id) || '');
    return {
      x: (fnv1a(s + '::' + a + '::x') % 2001) - 1000,
      y: (fnv1a(s + '::' + a + '::y') % 2001) - 1000,
      z: (fnv1a(s + '::' + a + '::z') % 2001) - 1000
    };
  }
  // END: atlas3d.pos

  function cleanText(value, maxLen) {
    if (typeof value !== 'string') return '';
    var out = value.replace(/[\u0000-\u001f\u007f]/g, ' ').trim();
    return out.length > maxLen ? out.slice(0, maxLen) : out;
  }

  // BEGIN: atlas3d.normalize
  // Accepts what the Beacon service returns: a plain JSON array of
  // {agent_id, name, relay, status, ...}. Also accepts {agents: [...]} and
  // {relay_agents: [...]}. Anything else yields an empty list. Rows without a
  // usable agent_id are dropped; duplicate agent_ids keep the first row.
  function normalizeAgents(payload) {
    var list = null;
    if (Array.isArray(payload)) list = payload;
    else if (payload && typeof payload === 'object') {
      if (Array.isArray(payload.agents)) list = payload.agents;
      else if (Array.isArray(payload.relay_agents)) list = payload.relay_agents;
    }
    if (!list) return [];
    var seen = Object.create(null);
    var out = [];
    for (var i = 0; i < list.length; i++) {
      var r = list[i];
      if (!r || typeof r !== 'object' || Array.isArray(r)) continue;
      var id = cleanText(r.agent_id, MAX_ID_LEN);
      if (!id || seen[id]) continue;
      seen[id] = true;
      var status = cleanText(r.status, 32).toLowerCase() || 'unknown';
      out.push({
        agent_id: id,
        name: cleanText(r.name, MAX_TEXT_LEN),
        relay: r.relay === true,
        status: status,
        active: status === 'active',
        provider: cleanText(r.provider_name, MAX_TEXT_LEN) || cleanText(r.provider, MAX_TEXT_LEN),
        model_id: cleanText(r.model_id, MAX_TEXT_LEN)
      });
    }
    return out;
  }
  // END: atlas3d.normalize

  function countByStatus(rows) {
    var active = 0;
    for (var i = 0; i < rows.length; i++) if (rows[i].active) active++;
    return { total: rows.length, active: active, inactive: rows.length - active };
  }

  // BEGIN: atlas3d.search
  // Pure filter: case-insensitive substring match on agent_id or name, plus an
  // optional "active only" switch. Returns a new array; never mutates input.
  function atlasFilter(rows, query, activeOnly) {
    var q = String(query || '').toLowerCase().trim();
    return rows.filter(function (r) {
      if (activeOnly && !r.active) return false;
      if (!q) return true;
      return String(r.agent_id || '').toLowerCase().indexOf(q) !== -1 ||
             String(r.name || '').toLowerCase().indexOf(q) !== -1;
    });
  }
  // END: atlas3d.search

  function epochFromPayload(payload) {
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return null;
    var keys = ['epoch', 'current_epoch', 'epoch_number'];
    for (var i = 0; i < keys.length; i++) {
      var v = payload[keys[i]];
      if (typeof v === 'number' && isFinite(v)) return v;
    }
    return null;
  }

  return {
    POS_SEED: POS_SEED,
    fnv1a: fnv1a,
    deriveMarkerPosition: deriveMarkerPosition,
    normalizeAgents: normalizeAgents,
    countByStatus: countByStatus,
    atlasFilter: atlasFilter,
    epochFromPayload: epochFromPayload
  };
});
