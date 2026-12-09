/**
 * What the configured REQUEST_BACKEND delivers to, mirroring `delivers_via_*` in
 * api_service/config/config.py. Use these instead of comparing the string: a two-way
 * `=== 'arr'` / else check silently treats every future backend as Seer's.
 *
 * This is about the *setting*. For the backend an already-queued row was stamped with,
 * which survives a change of setting, see `deliveryTarget.js`.
 */

/**
 * True when the backend hands requests to Seer.
 *
 * `both` delivers through Seer and reads Radarr/Sonarr only for the library check, so
 * anything that follows a request's fate treats it as Seer. **Test this before**
 * `deliversViaArr`: a backend can answer true to both, and Seer wins.
 */
export function deliversViaSeer(backend) {
  return backend === 'both' || !backend || backend === 'seer';
}

/** True when the backend can add titles straight to Radarr/Sonarr. */
export function deliversViaArr(backend) {
  return backend === 'arr' || backend === 'both';
}

/** True when deliveries only land on the Plex watchlist, so nothing is ever downloaded. */
export function deliversViaWatchlist(backend) {
  return backend === 'plex_watchlist';
}

/** How to name the delivery target in the interface. */
export function backendLabel(backend) {
  if (deliversViaWatchlist(backend)) return 'Plex watchlist';
  return deliversViaSeer(backend) ? 'Seer' : 'Radarr/Sonarr';
}
