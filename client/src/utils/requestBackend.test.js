import { test } from 'node:test';
import assert from 'node:assert/strict';
import { backendLabel, deliversViaArr, deliversViaSeer, deliversViaWatchlist } from './requestBackend.js';

test("'both' delivers through Seer, so Seer wins when it is tested first", () => {
  assert.equal(deliversViaSeer('both'), true);
  assert.equal(deliversViaArr('both'), true);
  assert.equal(backendLabel('both'), 'Seer');
});

test('a missing or empty backend means Seer, as the setting default does', () => {
  for (const value of [undefined, null, '', 'seer']) {
    assert.equal(deliversViaSeer(value), true, `${value} should deliver via Seer`);
    assert.equal(deliversViaArr(value), false);
    assert.equal(deliversViaWatchlist(value), false);
  }
});

test('the watchlist delivers through neither Seer nor Radarr/Sonarr', () => {
  assert.equal(deliversViaSeer('plex_watchlist'), false);
  assert.equal(deliversViaArr('plex_watchlist'), false);
  assert.equal(deliversViaWatchlist('plex_watchlist'), true);
  assert.equal(backendLabel('plex_watchlist'), 'Plex watchlist');
});

test('direct delivery is Radarr/Sonarr only', () => {
  assert.equal(deliversViaSeer('arr'), false);
  assert.equal(deliversViaArr('arr'), true);
  assert.equal(backendLabel('arr'), 'Radarr/Sonarr');
});
