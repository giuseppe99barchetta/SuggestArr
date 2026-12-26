import test from 'node:test';
import assert from 'node:assert/strict';
import { setTimeZone } from './dateUtils.js';
import { yearRecapSeason } from './yearRecapSeason.js';

test('Home invitation runs from December 15 through January 31 inclusive', () => {
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2026, 11, 14, 23, 59, 59))), { available: false, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2026, 11, 15))), { available: true, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2026, 11, 31, 23, 59, 59))), { available: true, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2027, 0, 1))), { available: true, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2027, 0, 31, 23, 59, 59))), { available: true, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2027, 1, 1))), { available: false, year: 2027 });
  for (let month = 1; month < 11; month += 1) {
    assert.equal(yearRecapSeason(new Date(Date.UTC(2026, month, 15))).available, false);
  }
});

test('development can preview the annual recap throughout the year', () => {
  for (let month = 0; month < 12; month += 1) {
    assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2026, month, 1)), true), {
      available: true, year: month === 0 ? 2025 : 2026,
    });
  }
  assert.deepEqual(yearRecapSeason(new Date(Date.UTC(2026, 9, 19)), false), { available: false, year: 2026 });
});

test('invitation opens and closes at midnight in the configured time zone', t => {
  t.after(() => setTimeZone('UTC'));
  setTimeZone('America/Los_Angeles');
  assert.deepEqual(yearRecapSeason(new Date('2026-12-15T07:59:59Z')), { available: false, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date('2026-12-15T08:00:00Z')), { available: true, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date('2027-02-01T07:59:59Z')), { available: true, year: 2026 });
  assert.deepEqual(yearRecapSeason(new Date('2027-02-01T08:00:00Z')), { available: false, year: 2027 });
});
