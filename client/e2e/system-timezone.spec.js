import { expect, test } from '@playwright/test';
import { WHATS_NEW } from '../src/data/releaseNotes.js';
import { SEEN_STORAGE_KEY } from '../src/utils/whatsNew.js';

const token = 'eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIiwidXNlcm5hbWUiOiJhZG1pbiIsInJvbGUiOiJhZG1pbiJ9.';

test('System saves the timezone used by scheduled automation', async ({ page }) => {
  const zone = 'America/Los_Angeles';
  let config = { AUTH_MODE: 'enabled' };
  await page.route(url => !['127.0.0.1', 'localhost'].includes(url.hostname), route => route.abort());
  await page.addInitScript(({ storageKey, releaseId }) => {
    localStorage.setItem(storageKey, JSON.stringify([releaseId]));
    localStorage.setItem('suggestarr_had_session', '1');
    localStorage.setItem('suggestarr_tour_done', '1');
    localStorage.setItem('suggestarr_jobs_tour_done', '1');
  }, { storageKey: SEEN_STORAGE_KEY, releaseId: WHATS_NEW.id });
  await page.route('http://localhost:5000/**', route => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    const json = body => route.fulfill({
      json: body,
      headers: { 'access-control-allow-origin': 'http://127.0.0.1:5173', 'access-control-allow-credentials': 'true' },
    });
    if (path === '/api/auth/status') return json({ auth_setup_complete: true, app_setup_complete: true });
    if (path === '/api/auth/refresh') return json({ access_token: token });
    if (path === '/api/auth/me') return json({ id: 1, username: 'admin', role: 'admin' });
    if (path === '/api/config/status') return json({ setup_completed: true, is_complete: true, timezone: config.TIMEZONE ?? 'UTC' });
    if (path === '/api/config/fetch') return json(config);
    if (path === '/api/config/section/advanced' && request.method() === 'POST') {
      config = { ...config, ...request.postDataJSON() };
      return json({ status: 'success' });
    }
    return json({ jobs: [], users: [], languages: [], items: [], data: [], total: 0, log: [] });
  });

  await page.goto('/dashboard/system');
  const timezone = page.getByLabel('Timezone', { exact: true });
  await expect(timezone).toHaveValue('UTC');
  await timezone.selectOption(zone);
  const saved = page.waitForResponse(response =>
    new URL(response.url()).pathname === '/api/config/section/advanced' && response.request().method() === 'POST');
  await page.getByRole('button', { name: 'Save changes' }).click();
  expect((await saved).request().postDataJSON()).toMatchObject({ TIMEZONE: zone });

  await page.reload();
  await expect(timezone).toHaveValue(zone);
  await page.goto('/dashboard/approvals');
  await expect(page.getByText(/Checked daily at 04:30/)).toContainText(zone);
});
