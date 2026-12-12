#!/usr/bin/env bash
# 备份 PostgreSQL 数据库与上传文件（storage 卷）。
#
# 纯 Docker 实现：宿主机不需要安装 pg_dump / psql。
#   - 数据库：docker compose exec -T db pg_dump | gzip
#   - 文件：一次性 alpine 容器挂载 storage 卷后 tar.gz
#
# 用法：
#   ./scripts/backup.sh
#   BACKUP_DIR=/mnt/backups RETENTION_DAYS=30 ./scripts/backup.sh
#
# 可选环境变量：
#   BACKUP_DIR       备份输出目录（默认 <repo>/backups）
#   RETENTION_DAYS   保留天数，超期自动删除（默认 14）
#   STORAGE_VOLUME   storage 卷名（默认按 compose 标签自动探测）
#   COMPOSE          compose 命令（默认 "docker compose"）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

if [ -f .env ]; then
  # shellcheck disable=SC1091
  set -a
  . ./.env
  set +a
fi

COMPOSE="${COMPOSE:-docker compose}"
COMPOSE_PROJECT_NAME="${COMPOSE_PROJECT_NAME:-bid-inspection}"
POSTGRES_USER="${POSTGRES_USER:-bid}"
POSTGRES_DB="${POSTGRES_DB:-bid_inspection}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"

mkdir -p "${BACKUP_DIR}"
BACKUP_DIR="$(cd "${BACKUP_DIR}" && pwd)"

# 定位 compose 创建的 storage 卷。项目名与 docker-compose.yml 顶部的 name 一致。
STORAGE_VOLUME="${STORAGE_VOLUME:-}"
if [ -z "${STORAGE_VOLUME}" ]; then
  STORAGE_VOLUME="$(docker volume ls -q \
    --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME}" \
    --filter "label=com.docker.compose.volume=storage" | head -n 1)"
fi
if [ -z "${STORAGE_VOLUME}" ]; then
  echo "错误：无法定位 storage 卷。请先启动服务，或显式设置 STORAGE_VOLUME=..." >&2
  echo "可用：docker volume ls --filter label=com.docker.compose.volume=storage" >&2
  exit 1
fi

TS="$(date +%Y%m%d_%H%M%S)"
DB_FILE="db_${TS}.sql.gz"
STORAGE_FILE="storage_${TS}.tar.gz"
DB_TMP="${BACKUP_DIR}/.${DB_FILE}.tmp"
STORAGE_TMP="${BACKUP_DIR}/.${STORAGE_FILE}.tmp"

cleanup_tmp() {
  rm -f "${DB_TMP}" "${STORAGE_TMP}"
}
trap cleanup_tmp EXIT

if [ -z "$(${COMPOSE} ps -q db 2>/dev/null || true)" ]; then
  echo "错误：db 容器未运行，请先执行 docker compose up -d" >&2
  exit 1
fi

echo "[1/3] 导出 PostgreSQL：${POSTGRES_DB}"
${COMPOSE} exec -T db pg_dump \
  -U "${POSTGRES_USER}" \
  -d "${POSTGRES_DB}" \
  --no-owner --no-acl | gzip > "${DB_TMP}"
mv "${DB_TMP}" "${BACKUP_DIR}/${DB_FILE}"

echo "[2/3] 打包 storage 卷：${STORAGE_VOLUME}"
docker run --rm \
  -v "${STORAGE_VOLUME}:/data:ro" \
  -v "${BACKUP_DIR}:/backup" \
  alpine:3.20 \
  sh -c "tar -czf '/backup/.${STORAGE_FILE}.tmp' -C /data ."
mv "${STORAGE_TMP}" "${BACKUP_DIR}/${STORAGE_FILE}"

echo "[3/3] 清理 ${RETENTION_DAYS} 天前的旧备份并生成 SHA256SUMS"
find "${BACKUP_DIR}" -maxdepth 1 -type f \
  \( -name 'db_*.sql.gz' -o -name 'storage_*.tar.gz' -o -name 'SHA256SUMS' \) \
  -mtime +"${RETENTION_DAYS}" -delete

(
  cd "${BACKUP_DIR}"
  # shellcheck disable=SC2035
  sha256sum db_*.sql.gz storage_*.tar.gz > SHA256SUMS
)

echo
echo "备份完成：${BACKUP_DIR}"
echo "  数据库：${DB_FILE}"
echo "  文件：  ${STORAGE_FILE}"
echo "  校验：  SHA256SUMS"
