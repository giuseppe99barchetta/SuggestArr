import assert from 'node:assert/strict';
import { test } from 'node:test';

import { normalizeCountryCodes, normalizeCountryFilters } from './countryFilters.js';

test('stored country lists become upper-case two-letter codes', () => {
  assert.deepEqual(normalizeCountryCodes('gb, ie'), ['GB', 'IE']);
  assert.deepEqual(normalizeCountryCodes([{ iso_3166_1: 'us' }, 'US', 'usa', 3, null]), ['US']);
  assert.deepEqual(normalizeCountryCodes(undefined), []);
  // Same as the server: a non-ASCII letter that upper-cases to ASCII is not a code.
  assert.deepEqual(normalizeCountryCodes(['ıe', 'ie']), ['IE']);
  assert.deepEqual(normalizeCountryCodes(['ıe']), []);
});

test('only the country keys of job filters are touched', () => {
  assert.deepEqual(
    normalizeCountryFilters({ with_origin_country: 'gb,ie', without_origin_country: null, sort_by: 'x' }),
    { with_origin_country: ['GB', 'IE'], without_origin_country: [], sort_by: 'x' },
  );
  assert.deepEqual(normalizeCountryFilters({ sort_by: 'x' }), { sort_by: 'x' });
  assert.deepEqual(normalizeCountryFilters(null), {});
});
