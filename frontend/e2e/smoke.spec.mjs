/**
 * Bid_Inspection 主链路 E2E 冒烟测试（只读，不修改业务数据）。
 * 用法：
 *   BASE_URL=http://127.0.0.1:8890 LOGIN_USER=admin LOGIN_PASS='BidCheck@2026!' npx playwright test frontend/e2e/smoke.spec.mjs
 */
import { test, expect } from "@playwright/test";

const BASE_URL = process.env.BASE_URL || "http://127.0.0.1:8890";
const LOGIN_USER = process.env.LOGIN_USER || "admin";
const LOGIN_PASS = process.env.LOGIN_PASS || "BidCheck@2026!";

test("主链路只读冒烟：Cookie 登录 -> 工作台 -> 项目各页签 -> 系统运维", async ({ page }) => {
  const consoleErrors = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });
  page.on("pageerror", (err) => consoleErrors.push(err.message));

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(BASE_URL, { waitUntil: "networkidle" });

  // 1. 登录并验证 HttpOnly Cookie 会话（localStorage 不存明文 token）
  await expect(page.locator("#login-title")).toBeVisible();
  await page.fill("#login-username", LOGIN_USER);
  await page.fill("#login-password", LOGIN_PASS);
  await page.click('#login-form button[type="submit"]');
  await expect(page.locator("#app-shell")).toBeVisible({ timeout: 15000 });

  // 若弹出初始密码提醒则关闭
  const dismissPwd = page.locator(".modal [data-close]");
  if (await dismissPwd.isVisible().catch(() => false)) {
    await dismissPwd.click();
  }

  const storedToken = await page.evaluate(() => localStorage.getItem("bid_token"));
  expect(storedToken).toBeNull();

  // 刷新后 Cookie 保活
  await page.reload({ waitUntil: "networkidle" });
  await expect(page.locator("#app-shell")).toBeVisible();
  await expect(page.locator("h1")).toContainText("工作台");

  // 2. 系统运维面板：指标 + 存储连通性测试 + 孤儿文件 Dry-run 预览
  await page.click('.side-nav a[data-nav="ops"]');
  await expect(page.locator("h1")).toContainText("系统运维");
  await expect(page.locator("#ops-storage-test")).toBeVisible();
  await page.click("#ops-storage-test");
  await expect(page.locator("#ops-cleanup-result")).toContainText("连通性正常");
  await page.click("#ops-cleanup-preview");
  await expect(page.locator("#ops-cleanup-result")).toContainText("预览结果");

  // 3. 系统配置：确保无外网百度链接
  await page.click('.side-nav a[data-nav="settings"]');
  await expect(page.locator("h1")).toContainText("系统配置");
  const baiduLinks = await page.locator('a[href*="cloud.baidu.com"]').count();
  expect(baiduLinks).toBe(0);

  // 4. 项目列表 -> 进入首个项目验证各核心页签
  await page.click('.side-nav a[data-nav="projects"]');
  await expect(page.locator("h1")).toContainText("项目管理");
  const firstEnter = page.locator("table tbody a.btn").first();
  if (await firstEnter.isVisible().catch(() => false)) {
    await firstEnter.click();
    await expect(page.locator(".tabs")).toBeVisible();

    // 文件管理：批量导入入口存在
    await page.click('.tabs a[href*="tab=files"]');
    await expect(page.locator("#bulk-import-btn")).toBeVisible();

    // 分析任务：主从分栏
    await page.click('.tabs a[href*="tab=task"]');
    await expect(page.locator(".task-layout")).toBeVisible();

    // 分析报告：PDF / Word / Excel 按钮存在
    await page.click('.tabs a[href*="tab=report"]');
    await expect(page.locator("#download-pdf")).toBeVisible();

    // 比对分析：若存在结果则校验批量审核栏与专注阅读切换
    await page.click('.tabs a[href*="tab=analysis"]');
    const batchBar = page.locator("#ev-batch-bar");
    if (await batchBar.isVisible().catch(() => false)) {
      await page.click("#viewer-focus");
      await expect(page.locator("body")).toHaveClass(/viewer-focus-mode/);
      await page.click("#viewer-focus");
    }
  }

  expect(consoleErrors, `控制台出现错误: ${consoleErrors.join("; ")}`).toEqual([]);
});
