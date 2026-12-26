import { getTimeZone, parseTimestamp } from './dateUtils.js';

/**
 * Splits raw "date - tag - LEVEL - message" lines into objects; malformed or empty lines are dropped.
 */
export function parseLogs(lines) {
  const formatter = new Intl.DateTimeFormat('sv-SE', {
    dateStyle: 'short', timeStyle: 'medium', timeZone: getTimeZone(),
  });
  return lines
    .map(line => {
      const [dateTime, tag, severity, ...message] = line.split(' - ');
      if (!message.length) return null;
      const [raw, milliseconds] = dateTime.trim().split(',');
      const date = parseTimestamp(raw);
      const stamp = Number.isNaN(date.getTime()) ? dateTime.trim()
        : formatter.format(date) + (milliseconds ? `,${milliseconds}` : '');
      return { dateTime: stamp, time: stamp.split(' ')[1] || stamp, tag: tag.trim(), severity: severity.trim(), message: message.join(' - ').trim() };
    })
    .filter(log => log && log.message);
}
