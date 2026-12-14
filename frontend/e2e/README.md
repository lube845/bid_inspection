# 前端主链路 E2E 冒烟测试

覆盖：HttpOnly Cookie 登录与刷新保活、工作台、系统运维（存储连通性测试 + 孤儿清理 Dry-run）、系统配置零外网检查、项目管理、文件管理批量导入入口、分析任务主从分栏、分析报告 PDF 导出入口与三栏专注阅读。

## 运行方式

```bash
BASE_URL=http://127.0.0.1:8890 \
LOGIN_USER=admin \
LOGIN_PASS='BidCheck@2026!' \
npx playwright test frontend/e2e/smoke.spec.mjs
```
