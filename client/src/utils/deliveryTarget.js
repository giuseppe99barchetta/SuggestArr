/**
 * Where queued requests are delivered, from the `backend` field of each queue row
 * (`seer`, `arr`, `plex_watchlist`; rows from before the field existed have none and are
 * Seer's).
 *
 * This reads the backend each row was *stamped* with when it was enqueued, which survives a
 * later change of REQUEST_BACKEND. For what the current setting delivers to, see
 * `requestBackend.js`. Anything unrecognised counts as Seer, so an older row keeps its
 * meaning — but a new backend must be added here, or its rows are mislabelled as Seer's.
 */
const ROW_TARGETS = { arr: 'arr', plex_watchlist: 'watchlist' };
const TARGET_NAMES = { seer: 'Seer', arr: 'Radarr/Sonarr', watchlist: 'Plex watchlist' };

export function deliveryCounts(items) {
  const counts = { seer: 0, arr: 0, watchlist: 0 };
  for (const item of items || []) counts[ROW_TARGETS[item?.backend] || 'seer'] += 1;
  return counts;
}

/** "Seer", "Plex watchlist", or "Seer (2) and Radarr/Sonarr (1)" for a mixed batch. */
export function deliveryLabel(items) {
  const counts = deliveryCounts(items);
  const present = Object.keys(TARGET_NAMES).filter(target => counts[target] > 0);
  if (present.length <= 1) return TARGET_NAMES[present[0] || 'seer'];
  const parts = present.map(target => `${TARGET_NAMES[target]} (${counts[target]})`);
  return `${parts.slice(0, -1).join(', ')} and ${parts[parts.length - 1]}`;
}

/** Short wording for the approval toast, including profile overrides that direct rows ignored. */
export function approvalNotice(items, ignoredOverrides = 0) {
  const base = `Queued for ${deliveryLabel(items)}`;
  return ignoredOverrides > 0
    ? `${base}. The chosen profile was ignored for ${ignoredOverrides} Radarr/Sonarr ${ignoredOverrides === 1 ? 'item' : 'items'}, which keep their own.`
    : base;
}
