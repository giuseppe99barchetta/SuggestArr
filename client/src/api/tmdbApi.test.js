import test from 'node:test';
import assert from 'node:assert/strict';
import axios from 'axios';
import {
  clearWatchProvidersCache,
  fetchRandomMovieImages,
  loadWatchProvidersBatch,
  summarizeCardWatchProviders,
} from './tmdbApi.js';

test('shares the TMDb catalog for two hours and deduplicates refreshes', async () => {
  const originalGet = axios.get;
  const originalNow = Date.now;
  let now = 1;
  let calls = 0;

  Date.now = () => now;
  axios.get = async () => {
    calls += 1;
    return { data: { results: [{ backdrop_path: `/image-${calls}.jpg` }] } };
  };

  try {
    const [first, concurrent] = await Promise.all([
      fetchRandomMovieImages(),
      fetchRandomMovieImages(),
    ]);
    assert.deepEqual(first, concurrent);
    assert.equal(calls, 1);

    now += 2 * 60 * 60 * 1000 - 1;
    await fetchRandomMovieImages();
    assert.equal(calls, 1);

    now += 1;
    await fetchRandomMovieImages();
    assert.equal(calls, 2);

    now += 2 * 60 * 60 * 1000;
    axios.get = async () => { throw { response: { status: 400 } }; };
    assert.equal(await fetchRandomMovieImages(), null);
  } finally {
    axios.get = originalGet;
    Date.now = originalNow;
  }
});

test('loadWatchProvidersBatch deduplicates, caches, and degrades silently on errors', async () => {
  clearWatchProvidersCache();
  const postCalls = [];
  const http = {
    async post(url, payload) {
      postCalls.push({ url, payload });
      return {
        data: {
          status: 'success',
          region: 'IT',
          configured_provider_ids: [8],
          providers: {
            'movie:27205': [
              { id: 283, name: 'Crunchyroll', logo_path: '/c.png' },
              { id: 8, name: 'Netflix', logo_path: '/n.png' },
            ],
          },
        },
      };
    },
  };

  const first = await loadWatchProvidersBatch([
    { media_type: 'movie', tmdb_id: 27205 },
    { media_type: 'movie', request_id: '27205' },
    { media_type: 'tv', tmdb_id: 1399 },
  ], http);

  assert.equal(postCalls.length, 1);
  assert.deepEqual(postCalls[0].payload.items, [
    { media_type: 'movie', tmdb_id: 27205 },
    { media_type: 'tv', tmdb_id: 1399 },
  ]);
  assert.equal(first.region, 'IT');
  assert.deepEqual(first.configuredProviderIds, [8]);
  assert.equal(first.providersByKey['movie:27205'].length, 2);
  assert.deepEqual(first.providersByKey['tv:1399'], []);

  // Second call for cached items makes no HTTP request.
  const second = await loadWatchProvidersBatch([{ media_type: 'movie', tmdb_id: 27205 }], http);
  assert.equal(postCalls.length, 1);
  assert.equal(second.providersByKey['movie:27205'].length, 2);

  // Network error on uncached item degrades silently.
  const failingHttp = {
    async post() { throw new Error('offline'); },
  };
  const fallback = await loadWatchProvidersBatch([{ media_type: 'movie', tmdb_id: 999 }], failingHttp);
  assert.deepEqual(fallback.providersByKey['movie:999'], []);

  // Omitted keys (e.g. transient backend TMDb failure) are not poisoned in cache and retry next call.
  let retryCalls = 0;
  const retryHttp = {
    async post() {
      retryCalls += 1;
      return {
        data: {
          status: 'success',
          region: 'IT',
          configured_provider_ids: [8],
          providers: retryCalls === 1
            ? {}
            : { 'movie:999': [{ id: 8, name: 'Netflix', logo_path: '/n.png' }] },
        },
      };
    },
  };
  const firstRetry = await loadWatchProvidersBatch([{ media_type: 'movie', tmdb_id: 999 }], retryHttp);
  assert.deepEqual(firstRetry.providersByKey['movie:999'], []);
  const secondRetry = await loadWatchProvidersBatch([{ media_type: 'movie', tmdb_id: 999 }], retryHttp);
  assert.equal(retryCalls, 2);
  assert.equal(secondRetry.providersByKey['movie:999'][0].name, 'Netflix');
});

test('loadWatchProvidersBatch chunks requests exceeding 50 uncached items', async () => {
  clearWatchProvidersCache();
  const chunkSizes = [];
  const http = {
    async post(url, payload) {
      chunkSizes.push(payload.items.length);
      return { data: { status: 'success', region: 'IT', configured_provider_ids: [], providers: {} } };
    },
  };
  const items = Array.from({ length: 55 }, (_, i) => ({ media_type: 'movie', tmdb_id: i + 1 }));
  await loadWatchProvidersBatch(items, http);
  assert.deepEqual(chunkSizes, [50, 5]);
});

test('summarizeCardWatchProviders prioritizes configured providers and caps inline logos', () => {
  const summary = summarizeCardWatchProviders([
    { id: 119, name: 'Prime Video', logo_path: '/p.png' },
    { id: 283, name: 'Crunchyroll', logo_path: '/c.png' },
    { id: 8, name: 'Netflix', logo_path: '/n.png' },
    { id: 337, name: 'Disney+', logo_path: '/d.png' },
    { id: 999, name: 'No Logo', logo_path: null },
  ], [8]);

  assert.equal(summary.visible.length, 3);
  assert.equal(summary.visible[0].name, 'Netflix');
  assert.equal(summary.overflowCount, 1);
  assert.deepEqual(summary.matchedConfigured.map(p => p.name), ['Netflix']);
  assert.equal(summary.label, 'Netflix, Prime Video, Crunchyroll, Disney+');
});
