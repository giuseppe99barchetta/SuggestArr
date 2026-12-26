import assert from 'node:assert/strict';
import { mock, test } from 'node:test';
import {
  calendarDate, formatCalendarDate, formatDate, formatDateTime, getTimeZone, parseTimestamp, setTimeZone, timeFromNow,
} from './dateUtils.js';

const now = new Date('2026-10-09T12:00:00Z');
const at = minutes => new Date(now.getTime() + minutes * 60000);

test('timeFromNow reads both directions', () => {
  assert.equal(timeFromNow(at(134), now), 'in 2h 14m');
  assert.equal(timeFromNow(at(-5), now), '5m ago');
  assert.equal(timeFromNow(at(-120), now), '2h ago');
  assert.equal(timeFromNow(at(-125), now), '2h ago');
  assert.equal(timeFromNow(at(3 * 24 * 60), now), 'in 3 days');
  assert.equal(timeFromNow(at(-24 * 60), now), '1 day ago');
  assert.equal(timeFromNow(at(0), now), 'just now');
  assert.equal(timeFromNow(null, now), '');
  assert.equal(timeFromNow('nope', now), '');
});

test('formatDate says "1 week ago", not "1 weeks ago"', () => {
  const eightDaysAgo = new Date(Date.now() - 8 * 24 * 3600 * 1000).toISOString();
  assert.equal(formatDate(eightDaysAgo), '1 week ago');
});

test('formatDate stays relative past a month', () => {
  const daysAgo = days => new Date(Date.now() - days * 24 * 3600 * 1000).toISOString();
  assert.equal(formatDate(daysAgo(40)), '1 month ago');
  assert.equal(formatDate(daysAgo(100)), '3 months ago');
  assert.equal(formatDate(daysAgo(400)), '1 year ago');
  assert.equal(formatDate(daysAgo(800)), '2 years ago');
});

test('formatDate counts the day before a DST change as yesterday', () => {
  setTimeZone('Europe/Rome'); // clocks went forward on 2026-03-29, a 23-hour day
  mock.timers.enable({ apis: ['Date'], now: new Date('2026-03-30T12:00:00+02:00') });
  try {
    assert.equal(formatDate('2026-03-29T12:00:00+02:00'), 'yesterday');
  } finally {
    mock.timers.reset();
    setTimeZone('UTC');
  }
});

test('UTC is the default and naive API timestamps, explicit offsets and HTTP dates agree', () => {
  assert.equal(getTimeZone(), 'UTC');
  for (const value of ['2026-10-09 12:00:00', '2026-10-09T12:00:00.000000', '2026-10-09T05:00:00-07:00',
    'Fri, 09 Oct 2026 12:00:00 GMT']) {
    assert.equal(parseTimestamp(value).getTime(), now.getTime());
    assert.equal(timeFromNow(value, now), 'just now');
  }
});

test('local dates, relative labels and timestamps follow the saved timezone', t => {
  t.after(() => setTimeZone('UTC'));
  t.mock.timers.enable({ apis: ['Date'], now: new Date('2026-07-01T07:15:00Z') });
  setTimeZone('America/Los_Angeles');
  const lastNight = '2026-07-01T06:45:00';
  assert.equal(formatDate(lastNight), 'yesterday');
  assert.equal(timeFromNow(lastNight), '30m ago');
  assert.equal(calendarDate(lastNight), '2026-06-30');
  assert.equal(formatDateTime(lastNight, 'en-GB', { timeStyle: 'short' }), '23:45');
  assert.equal(calendarDate('2026-07-01'), '2026-07-01');
  assert.equal(formatCalendarDate('2026-07-01', 'en-US'), '7/1/2026');
  setTimeZone('Asia/Kathmandu');
  assert.equal(formatDate(lastNight), 'today');
  assert.equal(formatDateTime(lastNight, 'en-GB', { timeStyle: 'short' }), '12:30');
  setTimeZone('Invalid/Example');
  assert.equal(getTimeZone(), 'UTC');
});
