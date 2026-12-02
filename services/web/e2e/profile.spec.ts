import { expect, test } from '@playwright/test';

test('shows the profile name, phone and demo password', async ({ page }) => {
  await page.route('**/profile', route => route.fulfill({
    json: {
      name: 'Александр Васин',
      username: 'accountant',
      phone: '+375295576128',
      password: 'demo-pass',
      can_sign: true,
    },
  }));

  await page.goto('/');
  await page.locator('summary').filter({ hasText: 'Профиль' }).click();

  const profile = page.getByRole('region', { name: 'Профиль пользователя' });
  await expect(profile).toBeVisible();
  await expect(profile.getByText('Александр Васин')).toBeVisible();
  await expect(profile.getByText('accountant')).toBeVisible();
  await expect(profile.getByText('+375295576128')).toBeVisible();
  await expect(profile.getByText('demo-pass')).toBeVisible();
});
