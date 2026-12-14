#!/usr/bin/env bash
# 生成内网离线交付包：镜像 tar + 校验和 + 编排与环境模板 + 部署说明。
#
# 在能联网的构建机执行：
#   ./scripts/offline-bundle.sh
#   BUNDLE_DIR=/mnt/usb/bid-offline ./scripts/offline-bundle.sh
#
# 产出目录（默认 <repo>/offline_bundle）：
#   images/postgres-16-alpine.tar
#   images/redis-7-alpine.tar
#   images/bid-inspection-api-1.0.0.tar
#   images/bid-inspection-worker-1.0.0.tar
#   images/bid-inspection-frontend-1.0.0.tar
#   SHA256SUMS
#   docker-compose.offline.yml
#   .env.example
#   nginx.https.conf.example
#   scripts/backup.sh / scripts/restore.sh
#   DEPLOY_OFFLINE.md
#
# 目标机无需联网，也无需源码：docker load → sha256sum -c → 配 .env → compose up。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

# 固定标签，必须与 docker-compose.offline.yml 中的 image 一致
VERSION="1.0.0"
API_IMAGE="bid-inspection-api:${VERSION}"
WORKER_IMAGE="bid-inspection-worker:${VERSION}"
FRONTEND_IMAGE="bid-inspection-frontend:${VERSION}"
POSTGRES_IMAGE="postgres:16-alpine"
REDIS_IMAGE="redis:7-alpine"

BUNDLE_DIR="${BUNDLE_DIR:-${ROOT_DIR}/offline_bundle}"
IMAGES_DIR="${BUNDLE_DIR}/images"

command -v docker >/dev/null 2>&1 || {
  echo "错误：未找到 docker，请在能联网的构建机上执行。" >&2
  exit 1
}

echo "[1/5] 构建后端镜像（api / worker 共用同一镜像内容）"
docker build -t "${API_IMAGE}" ./backend
docker tag "${API_IMAGE}" "${WORKER_IMAGE}"

echo "[2/5] 构建前端镜像"
docker build -t "${FRONTEND_IMAGE}" ./frontend

echo "[3/5] 拉取基础镜像"
docker pull "${POSTGRES_IMAGE}"
docker pull "${REDIS_IMAGE}"

echo "[4/5] 导出镜像到 ${IMAGES_DIR}"
rm -rf "${IMAGES_DIR}"
mkdir -p "${IMAGES_DIR}"
docker save "${POSTGRES_IMAGE}" -o "${IMAGES_DIR}/postgres-16-alpine.tar"
docker save "${REDIS_IMAGE}" -o "${IMAGES_DIR}/redis-7-alpine.tar"
docker save "${API_IMAGE}" -o "${IMAGES_DIR}/bid-inspection-api-${VERSION}.tar"
docker save "${WORKER_IMAGE}" -o "${IMAGES_DIR}/bid-inspection-worker-${VERSION}.tar"
docker save "${FRONTEND_IMAGE}" -o "${IMAGES_DIR}/bid-inspection-frontend-${VERSION}.tar"

echo "[5/5] 复制编排与运维脚本，生成校验和与部署说明"
cp docker-compose.offline.yml "${BUNDLE_DIR}/docker-compose.offline.yml"
cp .env.example "${BUNDLE_DIR}/.env.example"
cp frontend/nginx.https.conf.example "${BUNDLE_DIR}/nginx.https.conf.example"
mkdir -p "${BUNDLE_DIR}/scripts"
cp scripts/backup.sh scripts/restore.sh "${BUNDLE_DIR}/scripts/"
chmod +x "${BUNDLE_DIR}/scripts/backup.sh" "${BUNDLE_DIR}/scripts/restore.sh"

cat > "${BUNDLE_DIR}/DEPLOY_OFFLINE.md" <<EOF
# 内网离线部署说明

本包由 \`scripts/offline-bundle.sh\` 生成，镜像标签固定为 \`${VERSION}\`。
目标机不需要联网，也不需要源码目录（本目录即完整交付物）。

## 1. 导入镜像并校验

\`\`\`bash
cd $(basename "${BUNDLE_DIR}")
sha256sum -c SHA256SUMS
for f in images/*.tar; do docker load -i "\$f"; done
docker images | grep -E 'bid-inspection|postgres|redis'
\`\`\`

校验失败说明传输损坏，请重新拷贝，不要跳过。

## 2. 准备 .env

\`\`\`bash
cp .env.example .env
\`\`\`

上线前至少确认：

- [ ] \`SECRET_KEY\`：改为足够长的随机值（生产环境使用默认值会拒绝启动）
- [ ] \`POSTGRES_PASSWORD\`：改为强口令
- [ ] \`ADMIN_PASSWORD\`：改为强口令，不要保留 \`admin123\`
- [ ] \`ALLOW_DEFAULT_ADMIN_PASSWORD=false\`
- [ ] \`ENVIRONMENT=production\`、\`SEED_DEMO=false\`、\`EXPOSE_API_DOCS=false\`
- [ ] \`API_PORT\` / \`WEB_PORT\`：默认 8002 / 8890；**不要复用宿主机的 8888**，
      除非确认空闲。改了 \`WEB_PORT\` 后同步修改 \`CORS_ORIGINS\`。
- [ ] 如需结构化日志：\`LOG_FORMAT=json\`（默认 \`text\`），\`LOG_LEVEL=INFO\`

## 3. 启动

\`\`\`bash
docker compose -f docker-compose.offline.yml up -d
docker compose -f docker-compose.offline.yml ps
\`\`\`

## 4. 健康检查

\`\`\`bash
curl -fsS "http://127.0.0.1:\${API_PORT:-8002}/health"
curl -fsS "http://127.0.0.1:\${API_PORT:-8002}/api/v1/health"
\`\`\`

浏览器访问 \`http://<服务器IP>:\${WEB_PORT:-8890}\`。

## 5. 运维

- 备份：\`COMPOSE="docker compose -f docker-compose.offline.yml" ./scripts/backup.sh\`
- 恢复：\`COMPOSE="docker compose -f docker-compose.offline.yml" ./scripts/restore.sh --confirm\`
- 日志：\`docker compose -f docker-compose.offline.yml logs -f api worker-parse worker-analysis\`
- 停止：\`docker compose -f docker-compose.offline.yml down\`（保留数据卷）

> 公网访问必须在反向代理上启用 HTTPS，参考 \`nginx.https.conf.example\`。
> 离线镜像不带开发依赖，如需重建请回到联网构建机重新执行打包脚本。
EOF

(
  cd "${BUNDLE_DIR}"
  # shellcheck disable=SC2035
  sha256sum images/*.tar > SHA256SUMS
)

echo
echo "离线包已生成：${BUNDLE_DIR}"
du -sh "${IMAGES_DIR}" "${BUNDLE_DIR}/SHA256SUMS" 2>/dev/null || true
echo "将整个目录拷贝到内网目标机，按 DEPLOY_OFFLINE.md 操作。"
