import { expect, test } from '@playwright/test';

// Profile > Floppy card against a stateful mock of /api/floppy/me (contract of the new routes).
async function open(page, { width = 1280 } = {}) {
  await page.setViewportSize({ width, height: 1100 });
  const state = { link: { connected: false }, puts: [] };
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const { pathname } = new URL(route.request().url());
    const method = route.request().method();
    if (pathname === '/api/floppy/me' && method === 'PUT') {
      const token = route.request().postDataJSON().token;
      state.puts.push(token);
      if (token === 'bad') return route.fulfill({ status: 400, json: { message: 'Token not valid or missing the watchlist:read scope', status: 'error' } });
      state.link = { connected: true, status: 'connected', last_synced_at: null, last_error: null };
      return route.fulfill({ json: { floppy: state.link, status: 'success' } });
    }
    if (pathname === '/api/floppy/me' && method === 'DELETE') {
      state.link = { connected: false };
      return route.fulfill({ json: { status: 'success' } });
    }
    if (pathname === '/api/floppy/me') return route.fulfill({ json: { floppy: state.link } });
    const responses = {
      '/api/auth/me': { id: 3, username: 'Cinema fan', role: 'user' },
      '/api/config/status': { selected_service: 'jellyfin', floppy_configured: true },
      '/api/users/me/links': [],
      '/api/tmdb/languages': { languages: [] },
    };
    return route.fulfill({ json: responses[pathname] ?? [] });
  });
  await page.route('**/avatar-preview', route => route.fulfill({
    contentType: 'text/html',
    body: `<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head>
    <body><div id="preview"></div><script type="module">
    import { mountAvatarPreview } from '/e2e/fixtures/avatarPreview.js';
    mountAvatarPreview({});
    </script></body></html>`,
  }));
  await page.goto('/avatar-preview');
  await expect(page.getByRole('button', { name: 'Link Floppy' })).toBeVisible();
  return { state, errors };
}

for (const width of [1280, 390]) {
  test(`link, reject, replace and unlink a Floppy token at ${width}px`, async ({ page }) => {
    const { state, errors } = await open(page, { width });
    await page.getByRole('button', { name: 'Link Floppy' }).click();
    const input = page.getByLabel('Floppy app token');
    await expect(input).toBeFocused();
    await expect(input).toHaveAttribute('type', 'password');

    await input.fill('bad');
    await page.getByRole('listitem').getByRole('button', { name: 'Save', exact: true }).click();
    const alert = page.getByRole('alert').filter({ hasText: 'watchlist:read' });
    await expect(alert).toBeVisible();
    await expect(input).toHaveAttribute('aria-invalid', 'true');
    await expect(input).toHaveAttribute('aria-describedby', await alert.getAttribute('id'));
    await page.screenshot({ path: `test-results/floppy-error-${width}.png` });

    await input.fill('good-token');
    await page.getByRole('listitem').getByRole('button', { name: 'Save', exact: true }).click();
    await expect(page.getByRole('listitem').getByText('Linked', { exact: true })).toBeVisible();
    await expect(page.getByLabel('Floppy app token')).toHaveCount(0);
    expect(state.puts).toEqual(['bad', 'good-token']);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: `test-results/floppy-linked-${width}.png` });

    await page.getByRole('button', { name: 'Unlink', exact: true }).click();
    await expect(page.getByRole('listitem').getByText('Not linked')).toBeVisible();
    expect(errors).toEqual([]);
  });
}
