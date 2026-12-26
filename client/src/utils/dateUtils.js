import { computed, ref } from 'vue';

const timeZone = ref('UTC');
const dateOnly = /^\d{4}-\d{2}-\d{2}$/;

export function getTimeZone() {
  return timeZone.value;
}

/** The server supplies the installation zone to every account at startup. */
export function setTimeZone(name) {
  if (name === timeZone.value) return;
  try {
    // An older browser may have an older IANA database than the server.
    new Intl.DateTimeFormat('en', { timeZone: name || 'UTC' });
    timeZone.value = name || 'UTC';
  } catch {
    timeZone.value = 'UTC';
  }
}

/** Offset-free ISO and SQL timestamps in the API are UTC. Preserve explicit offsets and HTTP dates. */
export function parseTimestamp(value) {
  if (value instanceof Date) return value;
  if (value == null) return new Date(NaN);
  if (typeof value === 'string') {
    value = value.trim();
    if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(value)) {
      value = value.replace(' ', 'T');
      if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(value)) value += 'Z';
    }
  }
  return new Date(value);
}

export function formatDateTime(value, locale, options) {
  const date = parseTimestamp(value);
  if (Number.isNaN(date.getTime())) return 'N/A';
  return date.toLocaleString(locale, { ...options, timeZone: getTimeZone() });
}

export function formatCalendarDate(value, locale, options) {
  const date = parseTimestamp(value);
  if (Number.isNaN(date.getTime())) return 'N/A';
  // Date-only fields describe calendar days, not midnight instants.
  return date.toLocaleDateString(locale, { ...options, timeZone: dateOnly.test(value) ? 'UTC' : getTimeZone() });
}

// Swedish numeric dates use YYYY-MM-DD, suitable for HTML date inputs and comparing calendar days.
const dayFormatter = computed(() => new Intl.DateTimeFormat('sv-SE', { timeZone: getTimeZone() }));

export function calendarDate(value = new Date()) {
  if (dateOnly.test(value)) return value;
  const date = parseTimestamp(value);
  return Number.isNaN(date.getTime()) ? '' : dayFormatter.value.format(date);
}

/**
 * Formats a date string into a human-readable relative format
 * @param {string} dateString - ISO date string
 * @returns {string} Formatted date string
 */
export function formatDate(dateString) {
  if (!dateString) return 'N/A';

  const day = calendarDate(dateString);
  if (!day) return 'N/A';

  // Compare date labels on a uniform scale, even when the local day was 23 or 25 hours long.
  const diffDays = (Date.parse(calendarDate()) - Date.parse(day)) / 86400000;

  if (diffDays === 0) return 'today';
  if (diffDays === 1) return 'yesterday';
  if (diffDays < 7) return `${diffDays} days ago`;
  if (diffDays < 30) {
    const weeks = Math.floor(diffDays / 7);
    return weeks === 1 ? '1 week ago' : `${weeks} weeks ago`;
  }
  if (diffDays < 365) {
    const months = Math.floor(diffDays / 30);
    return months === 1 ? '1 month ago' : `${months} months ago`;
  }
  const years = Math.floor(diffDays / 365);
  return years === 1 ? '1 year ago' : `${years} years ago`;
}

/**
 * Default export for convenience
 */
export default {
  formatDate
};
/**
 * Short distance between now and a date, in either direction:
 * "in 2h 14m", "in 3 days", "5m ago", "2 days ago".
 * @param {string|Date} value - Date or ISO string
 * @param {Date} [now] - Reference time (for tests)
 * @returns {string} Relative label, or '' for a missing/invalid date
 */
export function timeFromNow(value, now = new Date()) {
  const date = parseTimestamp(value);
  if (!value || Number.isNaN(date.getTime())) return '';
  const minutes = Math.round((date - now) / 60000);
  const abs = Math.abs(minutes);
  let label;
  if (abs < 1) return 'just now';
  if (abs < 60) label = `${abs}m`;
  // Minutes only matter for what is coming up; "18h ago" reads better than "18h 36m ago".
  else if (abs < 24 * 60) label = `${Math.floor(abs / 60)}h${minutes > 0 && abs % 60 ? ` ${abs % 60}m` : ''}`;
  else {
    const days = Math.round(abs / (24 * 60));
    label = days === 1 ? '1 day' : `${days} days`;
  }
  return minutes > 0 ? `in ${label}` : `${label} ago`;
}
