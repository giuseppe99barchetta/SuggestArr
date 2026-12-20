/** Job filter keys holding countries of origin (ISO 3166-1 alpha-2 codes). */
export const COUNTRY_FILTER_KEYS = ['with_origin_country', 'without_origin_country'];

/**
 * Normalize a stored country filter into upper-case two-letter codes, like the server does for
 * stored jobs: accepts a list of codes or `{ iso_3166_1 }` objects, or a comma-separated string.
 *
 * @param {*} value The stored filter value.
 * @returns {string[]} De-duplicated codes in their original order.
 */
export function normalizeCountryCodes(value) {
  const entries = typeof value === 'string' ? value.split(',') : Array.isArray(value) ? value : [];
  const codes = entries
    .map(entry => (entry && typeof entry === 'object' ? entry.iso_3166_1 : entry))
    .filter(code => typeof code === 'string')
    .map(code => code.trim())
    // Checked before upper-casing, as the server does: 'ı'.toUpperCase() is the ASCII 'I'.
    .filter(code => /^[A-Za-z]{2}$/.test(code))
    .map(code => code.toUpperCase());
  return [...new Set(codes)];
}

/**
 * Copy of job filters with both country lists normalized, so saving a job imported with a legacy
 * shape passes the server's strict check even when the filters section was never opened.
 *
 * @param {object} filters Job filters.
 * @returns {object} The filters with normalized country lists (keys that are absent stay absent).
 */
export function normalizeCountryFilters(filters) {
  const result = { ...(filters || {}) };
  for (const key of COUNTRY_FILTER_KEYS) {
    if (key in result) result[key] = normalizeCountryCodes(result[key]);
  }
  return result;
}
