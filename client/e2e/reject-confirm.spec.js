import { expect, test } from "@playwright/test";

// "Don't ask again" in the reject dialog makes later single rejections immediate,
// and My profile turns the confirmation back on.

const token = "eyJhbGciOiJub25lIn0.eyJzdWIiOiIxIiwidXNlcm5hbWUiOiJhZG1pbiIsInJvbGUiOiJhZG1pbiJ9.";
const ITEMS = [
  { id: 41, tmdb_id: "41", title: "First pick", media_type: "movie", rating: 8.1, name: "Manual job", status: "awaiting_approval", backend: "arr" },
  { id: 42, tmdb_id: "42", title: "Second pick", media_type: "movie", rating: 7.4, name: "Manual job", status: "awaiting_approval", backend: "arr" },
];

export async function mockApi(page) {
  const rejected = [];
  await page.route((url) => !["127.0.0.1", "localhost"].includes(url.hostname), (route) => route.abort());
  await page.route(/\/src\/data\/releaseNotes\.js/, route => route.fulfill({ contentType: 'application/javascript', body: 'export const RELEASES_URL = ""; export const WHATS_NEW = {id:"none",title:"none",slides:[]};' }));
  await page.addInitScript(() => {
    localStorage.setItem("suggestarr_tour_done", "1");
    localStorage.setItem("suggestarr_jobs_tour_done", "1");
  });
  await page.route("http://localhost:5000/**", async (route) => {
    const request = route.request();
    const apiPath = new URL(request.url()).pathname;
    const json = (body, status = 200) => route.fulfill({
      status,
      contentType: "application/json",
      headers: { "access-control-allow-origin": "http://127.0.0.1:5173", "access-control-allow-credentials": "true" },
      body: JSON.stringify(body),
    });

    if (apiPath === "/api/auth/status") return json({ auth_setup_complete: true, app_setup_complete: true });
    if (apiPath === "/api/auth/login" || apiPath === "/api/auth/refresh") return json({ access_token: token });
    if (apiPath === "/api/auth/me") return json({ id: 1, username: "admin", role: "admin" });
    if (apiPath === "/api/config/fetch") return json({ AUTH_MODE: "enabled" });
    if (apiPath === "/api/config/status") return json({ setup_completed: true, is_complete: true });
    if (apiPath === "/api/jobs") return json({ status: "success", jobs: [{ id: 7, name: "Manual job", job_type: "discover", media_type: "movie", enabled: true, delivery_mode: "manual" }] });
    if (apiPath === "/api/automation/requests/workflow/reject" && request.method() === "POST") {
      rejected.push(...request.postDataJSON().ids);
      return json({ status: "success", updated: 1 });
    }
    if (apiPath.startsWith("/api/automation/requests/workflow")) {
      const items = ITEMS.filter(item => !rejected.includes(item.id));
      return json({ items, total: items.length, page: 1, pages: 1 });
    }
    if (apiPath === "/api/automation/requests") return json({ data: [], total_pages: 1, total_sources: 0, total_requests: 0, request_users: [] });
    return json({});
  });
  return rejected;
}

export async function signIn(page) {
  await page.goto("/login");
  await page.getByLabel("Username").fill("admin");
  await page.getByLabel("Password").fill("e2e-password");
  await page.getByRole("button", { name: "Sign In" }).click();
  await expect(page).toHaveURL(/\/dashboard$/);
}

test("don't ask again skips later reject confirmations until My profile turns them back on", async ({ page }) => {
  const rejected = await mockApi(page);
  await signIn(page);
  await page.goto("/requests?status=awaiting_approval");
  await expect(page.getByText("First pick").first()).toBeVisible();

  await page.getByRole("button", { name: "Reject request" }).first().click();
  const dialog = page.getByRole("dialog");
  await dialog.getByText("Don't ask again").click();
  await dialog.getByRole("button", { name: "Reject request" }).click();
  await expect.poll(() => rejected).toEqual([41]);

  // The next single rejection goes out at once.
  await expect(page.getByText("First pick")).toHaveCount(0);
  await page.getByRole("button", { name: "Reject request" }).first().click();
  await expect.poll(() => rejected).toEqual([41, 42]);
  await expect(page.getByRole("dialog")).toHaveCount(0);

  await page.getByRole("link", { name: "Profile", exact: true }).click();
  const toggle = page.getByRole("switch", { name: /Confirm before rejecting/ });
  await expect(toggle).toHaveAttribute("aria-checked", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-checked", "true");
  expect(await page.evaluate(() => localStorage.getItem("suggestarr_confirm_reject"))).toBeNull();
});
