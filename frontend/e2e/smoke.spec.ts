import { expect, test } from '@playwright/test'

test('all six entry pages have stable routes', async ({ page }) => {
  for (const path of ['/overview', '/articles', '/sources', '/jobs', '/forecasts', '/schedules']) {
    await page.goto(path)
    await expect(page.locator('body')).toContainText(/概览|资讯|来源|任务|预测|调度|后端离线/)
  }
})
