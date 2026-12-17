# 408-Dashboard 协作与发布规范

## 默认过测直推与自动发布
- **测试通过后默认直接发布上线，无需再次确认**：
  - 后端/Web 改动在 `pytest` 与前端语法/视觉检查通过后，默认直接提交推送 `main` 并部署到杭州生产服（`ubuntu@hz.arcol.site` / `https://platform.arcol.site/`）。
  - 涉及 Android 客户端代码或离线资源（`android/app/src/main/assets/dashboard/`）改动时，在 `./gradlew :app:compileDebugKotlin :app:testDebugUnitTest --no-daemon` 通过后，一并递增 `android/app/build.gradle.kts` 版本号、补充 `docs/releases/<tag>.md`、打标签推送以触发 GitHub Actions 构建 APK 并发布 Release。
- **保留热备与原子回滚（硬约束）**：
  - 每次杭州服部署前必须使用 `sqlite3.backup` 对 `/opt/408-dashboard/shared/data/dashboard.sqlite3` 做热备份至 `/opt/408-dashboard/shared/backups/`。
  - 新版本必须解包至独立 `/opt/408-dashboard/releases/<release-dir>` 目录，归属 `www-data:www-data` 并以 `www-data` 身份执行 `py_compile` 校验。
  - 切换前将原 `current` 软链保存为 `/opt/408-dashboard/previous`，再原子切换 `/opt/408-dashboard/current` 并重启 `408-dashboard.service`，确保随时可秒级回滚。
  - 重启后必须核验 `systemctl is-active`、本地 `127.0.0.1:43127/`、`/login`、公网 `https://platform.arcol.site/` 返回 `200`，并检查新增表/列迁移到位。
