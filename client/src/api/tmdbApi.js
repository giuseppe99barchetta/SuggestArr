import axios from 'axios';
import { trailerTarget } from '../utils/trailer.js';

const MAX_RETRIES = 3;
const BASE_RETRY_DELAY = 1000; // ms
const CATALOG_TTL = 2 * 60 * 60 * 1000;
const delay = (ms) => new Promise(resolve => setTimeout(resolve, ms));
let cachedImages = null;
let cachedAt = 0;
let pendingRequest = null;

/**
 * Fetch movie backdrop URLs via the backend TMDB proxy.
 *
 * The backend loads the API key from the database and calls TMDB on behalf
 * of the client. The key is never sent to or visible in the browser.
 *
 * Results are shared by all consumers for two hours.
 *
 * @returns {Promise<string[]|null>} Full image URLs or null on failure / not configured.
 */
export const fetchRandomMovieImages = async () => {
  if (cachedImages && Date.now() - cachedAt < CATALOG_TTL) return cachedImages;
  if (pendingRequest) return pendingRequest;

  pendingRequest = fetchMovieImages();
  try {
    const images = await pendingRequest;
    if (images) {
      cachedImages = images;
      cachedAt = Date.now();
    }
    return images;
  } finally {
    pendingRequest = null;
  }
};

const fetchMovieImages = async () => {
  const randomPage = Math.floor(Math.random() * 100) + 1;

  for (let attempt = 1; attempt <= MAX_RETRIES; attempt++) {
    try {
      const response = await axios.get('/api/tmdb/popular', {
        params: { page: randomPage, include_adult: false },
        timeout: 10000,
      });

      const movies = response.data?.results;
      if (!movies?.length) {
        throw new Error('No movies found on page');
      }

      return movies
        .filter(movie => movie.backdrop_path)
        .map(movie => `https://image.tmdb.org/t/p/w1280${movie.backdrop_path}`);
    } catch (error) {
      // Backend rate-limit pass-through
      if (error.response?.status === 429 && error.response.headers['retry-after']) {
        const retryAfter = parseInt(error.response.headers['retry-after']) * 1000;
        console.warn(`Rate limit hit. Waiting ${retryAfter}ms...`);
        await delay(retryAfter);
        continue;
      }

      // TMDB not configured — fail silently, fallback to default images
      if (error.response?.status === 400) {
        return null;
      }

      if (attempt === MAX_RETRIES) {
        console.error('Failed to fetch movie image after retries:', error.message || error);
        return null;
      }

      const delayMs = BASE_RETRY_DELAY * Math.pow(2, attempt - 1);
      console.warn(`Attempt ${attempt} failed (${error.message || error.code}), retry in ${delayMs}ms...`);
      await delay(delayMs);
    }
  }

  return null;
};

const WATCH_PROVIDER_BATCH_LIMIT = 50;
const WATCH_PROVIDER_CACHE_TTL = 5 * 60 * 1000;
const watchProviderCache = new Map();
let cachedWatchRegion = null;
let cachedConfiguredProviderIds = null;
let cachedMetaAt = 0;

/**
 * Derive the canonical ``<media_type>:<tmdb_id>`` cache key for a media item.
 *
 * @param {object|null} item - Request, workflow, or media object.
 * @returns {string|null} Canonical key or null if no valid TMDb ID is present.
 */
export function watchProviderKey(item) {
  const target = trailerTarget(item);
  return target ? `${target.mediaType}:${target.tmdbId}` : null;
}

/**
 * Clear the in-memory watch provider batch cache (intended for tests).
 */
export function clearWatchProvidersCache() {
  watchProviderCache.clear();
  cachedWatchRegion = null;
  cachedConfiguredProviderIds = null;
  cachedMetaAt = 0;
}

/**
 * Fetch and cache regional flatrate streaming providers for a list of media items.
 *
 * Uses `/api/tmdb/watch-providers/batch`, deduplicating items already in the
 * in-memory cache and failing silently on network/server errors.
 *
 * @param {Array<object>} items - Request or workflow items.
 * @param {{ post: Function }} [http=axios] - HTTP client with a `post` method.
 * @returns {Promise<{ region: string|null, configuredProviderIds: number[], providersByKey: Object<string, Array> }>}
 */
export async function loadWatchProvidersBatch(items, http = axios) {
  const targets = [];
  const seen = new Set();

  for (const item of items || []) {
    const key = watchProviderKey(item);
    if (!key) continue;
    if (!seen.has(key)) {
      seen.add(key);
      const [media_type, tmdbId] = key.split(':');
      targets.push({ key, media_type, tmdb_id: Number(tmdbId) });
    }
  }

  const buildResult = () => {
    const providersByKey = {};
    for (const entry of targets) {
      providersByKey[entry.key] = watchProviderCache.get(entry.key) || [];
    }
    return {
      region: cachedWatchRegion,
      configuredProviderIds: cachedConfiguredProviderIds || [],
      providersByKey,
    };
  };

  if (!targets.length) {
    return buildResult();
  }

  const cacheFresh = cachedConfiguredProviderIds !== null
    && (Date.now() - cachedMetaAt) < WATCH_PROVIDER_CACHE_TTL;
  if (!cacheFresh) {
    watchProviderCache.clear();
  }

  const uncached = cacheFresh
    ? targets.filter(entry => !watchProviderCache.has(entry.key))
    : targets;

  if (!uncached.length) {
    return buildResult();
  }

  try {
    for (let i = 0; i < uncached.length; i += WATCH_PROVIDER_BATCH_LIMIT) {
      const chunk = uncached.slice(i, i + WATCH_PROVIDER_BATCH_LIMIT).map(({ media_type, tmdb_id }) => ({
        media_type,
        tmdb_id,
      }));
      const { data } = await http.post('/api/tmdb/watch-providers/batch', { items: chunk }, { timeout: 10000 });
      const nextRegion = data?.region || null;
      const nextConfigured = Array.isArray(data?.configured_provider_ids)
        ? data.configured_provider_ids.map(Number).filter(Number.isFinite)
        : [];
      const metaChanged = cachedConfiguredProviderIds !== null && (
        nextRegion !== cachedWatchRegion
        || JSON.stringify(nextConfigured) !== JSON.stringify(cachedConfiguredProviderIds)
      );
      if (metaChanged) {
        watchProviderCache.clear();
      }
      cachedWatchRegion = nextRegion;
      cachedConfiguredProviderIds = nextConfigured;
      cachedMetaAt = Date.now();

      const returned = data?.providers || {};
      for (const entry of chunk) {
        const key = `${entry.media_type}:${entry.tmdb_id}`;
        if (Array.isArray(returned[key])) {
          watchProviderCache.set(key, returned[key]);
        }
      }
    }
  } catch {
    // Streaming badges are purely informational; degrade silently if unavailable.
  }

  return buildResult();
}

/**
 * Summarize streaming providers for display on a compact media card.
 *
 * @param {Array<object>} providers - Regional flatrate providers for one title.
 * @param {Array<number>} configuredIds - User's configured streaming provider IDs.
 * @param {number} [maxVisible=3] - Maximum number of logos to display inline.
 * @returns {{ visible: Array<object>, overflowCount: number, matchedConfigured: Array<object>, label: string }}
 */
export function summarizeCardWatchProviders(providers, configuredIds = [], maxVisible = 3) {
  const withLogos = (providers || []).filter(provider => provider?.logo_path && provider?.name);
  const configuredSet = new Set((configuredIds || []).map(Number).filter(Number.isFinite));
  const sorted = [...withLogos].sort((a, b) => {
    const aMatch = configuredSet.has(Number(a.id)) ? 0 : 1;
    const bMatch = configuredSet.has(Number(b.id)) ? 0 : 1;
    return aMatch - bMatch;
  });
  const matchedConfigured = sorted.filter(provider => configuredSet.has(Number(provider.id)));
  const visible = sorted.slice(0, maxVisible);
  const overflowCount = Math.max(0, sorted.length - visible.length);
  const label = sorted.map(provider => provider.name).join(', ');
  return { visible, overflowCount, matchedConfigured, label };
}
