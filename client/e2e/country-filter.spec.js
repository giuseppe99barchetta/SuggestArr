import { expect, test } from '@playwright/test';

const COUNTRIES = [
  { iso_3166_1: 'AU', english_name: 'Australia' },
  { iso_3166_1: 'IE', english_name: 'Ireland' },
  { iso_3166_1: 'GB', english_name: 'United Kingdom' },
  { iso_3166_1: 'US', english_name: 'United States of America' },
];

async function openJob(page, job) {
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route(url => !['127.0.0.1', 'localhost'].includes(url.hostname), route => route.abort());
  await page.route(url => url.pathname.startsWith('/api/'), route => {
    const path = new URL(route.request().url()).pathname;
    const responses = {
      '/api/config/status': { selected_service: 'jellyfin' },
      '/api/jobs/countries': { status: 'success', countries: COUNTRIES },
      '/api/jobs/llm/status': { configured: false },
    };
    return route.fulfill({ json: responses[path] ?? { status: 'success', users: [], genres: [], regions: [], servers: [], languages: [] } });
  });
  await page.route('**/country-filter-preview', route => route.fulfill({
    contentType: 'text/html',
    body: `<html><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
      <body><div id="preview" style="padding:16px;max-width:1200px;margin:auto"></div><script type="module">
      import {createApp,h} from '/node_modules/.vite/deps/vue.js';
      import JobModal from '/src/components/settings/jobs/JobModal.vue';
      import {useAuth,markAuthReady} from '/src/composables/useAuth.js';
      import '/src/assets/main.css';
      useAuth().currentUser.value={id:7,username:'owner',role:'admin'};
      markAuthReady();
      window.savedJob=null;
      const app=createApp({render:()=>h(JobModal,{job:${JSON.stringify(job)},onSave:value=>{window.savedJob=value;}})});
      app.config.globalProperties.$toast={error(){},success(){},open(){}};
      app.mount('#preview');
      </script></body></html>`,
  }));
  await page.goto('/country-filter-preview');
  return errors;
}

const DISCOVER = { id: 3, name: 'UK films', job_type: 'discover', media_type: 'movie', schedule_type: 'preset',
  schedule_value: 'daily', filters: { with_origin_country: 'gb', without_origin_country: [{ iso_3166_1: 'us' }] } };

for (const width of [1280, 390]) {
  test(`Country of origin filters at ${width}px`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: 900 });
    const errors = await openJob(page, DISCOVER);
    const dialog = page.getByRole('dialog');
    // Legacy stored shapes show as named chips.
    await expect(dialog.getByRole('button', { name: 'Remove United Kingdom' })).toBeVisible();
    await expect(dialog.getByRole('button', { name: 'Remove United States of America' })).toBeVisible();
    const include = dialog.getByRole('combobox', { name: /^Countries of Origin/ });
    // A country already chosen in either list is not offered again.
    await expect(include.locator('option')).toHaveText(['Add a country...', 'Australia', 'Ireland']);
    await include.selectOption('IE');
    await expect(dialog.getByRole('button', { name: 'Remove Ireland' })).toBeVisible();
    await expect(include).toHaveValue('');
    await dialog.getByRole('button', { name: 'Remove Ireland' }).scrollIntoViewIfNeeded();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await dialog.screenshot({ path: testInfo.outputPath(`country-filters-${width}.png`) });
    await dialog.getByRole('button', { name: /^(Save|Update)/ }).first().click();
    await expect.poll(() => page.evaluate(() => window.savedJob)).not.toBeNull();
    const saved = await page.evaluate(() => window.savedJob);
    expect(saved.filters.with_origin_country).toEqual(['GB', 'IE']);
    expect(saved.filters.without_origin_country).toEqual(['US']);
    expect(errors).toEqual([]);
  });
}

test('an imported job saves normalised countries with the filters collapsed', async ({ page }) => {
  const errors = await openJob(page, { ...DISCOVER, job_type: 'recommendation',
    filters: { with_origin_country: 'gb,ie' } });
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('Name', { exact: true }).fill('Renamed');
  await dialog.getByRole('button', { name: /^(Save|Update)/ }).first().click();
  await expect.poll(() => page.evaluate(() => window.savedJob)).not.toBeNull();
  expect((await page.evaluate(() => window.savedJob)).filters.with_origin_country).toEqual(['GB', 'IE']);
  expect(errors).toEqual([]);
});
