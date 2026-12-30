import { expect, test } from '@playwright/test';

// Reconnecting must not go through Unlink: that deletes the link the server
// protects while it cannot verify who owns the Plex server.
for (const width of [1280, 390]) {
  test(`a linked Plex account can reconnect, fail and retry without unlinking at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 950 });
    await page.addInitScript(() => { window.open = () => null; });
    const unlinks = [];
    let polls = 0;
    const responses = {
      '/api/auth/me': { id: 3, username: 'Cinema fan', role: 'user' },
      '/api/config/status': { selected_service: 'plex' },
      '/api/users/me/links': [{ provider: 'plex', external_username: 'Cinema fan', verified: true }],
      '/api/users/me/link/plex/oauth-start': { pin_id: 1, auth_url: 'https://app.plex.tv/auth' },
      '/api/tmdb/languages': { languages: [] },
    };
    await page.route(url => url.pathname.startsWith('/api/'), route => {
      const path = new URL(route.request().url()).pathname;
      if (route.request().method() === 'DELETE') unlinks.push(path);
      if (path.endsWith('/avatar')) return route.fulfill({ status: 204 });
      if (path.endsWith('/oauth-poll')) {
        polls += 1;
        return polls === 1
          ? route.fulfill({ status: 503, json: { error: 'Could not verify the Plex server owner. Please try again.' } })
          : route.fulfill({ json: { status: 'linked', external_username: 'Cinema fan' } });
      }
      return route.fulfill({ json: responses[path] ?? [] });
    });
    await page.route('**/plex-preview', route => route.fulfill({
      contentType: 'text/html',
      body: `<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head>
      <body><div id="preview"></div><script type="module">
      import { mountAvatarPreview } from '/e2e/fixtures/avatarPreview.js';
      mountAvatarPreview({ service: 'plex' });
      </script></body></html>`,
    }));
    await page.goto('/plex-preview');

    const reconnect = page.getByRole('button', { name: 'Reconnect Plex account' });
    const unlink = page.getByRole('button', { name: 'Unlink', exact: true });
    const error = page.getByRole('alert').filter({ hasText: 'Could not verify the Plex server owner' });

    await reconnect.click();
    await expect(unlink).toBeDisabled();
    await expect(error).toBeVisible();
    await expect(page.getByText('Linked as Cinema fan')).toBeVisible();
    await expect(unlink).toBeEnabled();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    if (process.env.SHOT_DIR) await reconnect.locator('xpath=../..').screenshot({ path: `${process.env.SHOT_DIR}/plex-reconnect-${width}.png` });

    await reconnect.click();
    await expect.poll(() => polls).toBe(2);
    await expect(reconnect).toBeEnabled();
    await expect(error).toHaveCount(0);
    expect(unlinks).toEqual([]);
  });
}
