import { calendarDate } from './dateUtils.js';

/** Seasonal in production; always available in the Vite development server. */
export function yearRecapSeason(date = new Date(), development = import.meta.env?.DEV === true) {
  const [year, month, day] = calendarDate(date).split('-').map(Number);
  return {
    available: development || month === 1 || (month === 12 && day >= 15),
    year: year - (month === 1 ? 1 : 0),
  };
}
