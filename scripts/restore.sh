#!/usr/bin/env bash
# 从 backup.sh 生成的备份恢复 PostgreSQL 数据库与 storage 卷。
#
# 这是破坏性操作：会删除当前数据库与上传文件后覆盖。必须显式传入 --confirm。
#
# 用法：
#   ./scripts/restore.sh                       # 只预览将要恢复的备份
#   ./scripts/restore.sh --confirm             # 恢复 BACKUP_DIR 下最新一份备份
#   ./scripts/restore.sh --confirm \
#     --db backups/db_20260101_030000.sql.gz \
#     --storage backups/storage_20260101_030000.tar.gz
#
# 可选环境变量：
#   BACKUP_DIR       备份目录（默认 <repo>/backups）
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
BACKUP_DIR="${BACKUP_DIR:-${ROOT_DIR}/backups}"
STORAGE_VOLUME="${STORAGE_VOLUME:-}"

CONFIRM=0
DB_FILE=""
STORAGE_FILE=""

usage() {
  sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --confirm|-y)
      CONFIRM=1
      shift
      ;;
    --backup-dir)
      [ $# -ge 2 ] || { echo "--backup-dir 需要参数" >&2; exit 2; }
      BACKUP_DIR="$2"
      shift 2
      ;;
    --db)
      [ $# -ge 2 ] || { echo "--db 需要参数" >&2; exit 2; }
      DB_FILE="$2"
      shift 2
      ;;
    --storage)
      [ $# -ge 2 ] || { echo "--storage 需要参数" >&2; exit 2; }
      STORAGE_FILE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "未知参数：$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ ! -d "${BACKUP_DIR}" ]; then
  echo "错误：备份目录不存在：${BACKUP_DIR}" >&2
  exit 1
fi
BACKUP_DIR="$(cd "${BACKUP_DIR}" && pwd)"

if [ -z "${DB_FILE}" ]; then
  DB_FILE="$(ls -1t "${BACKUP_DIR}"/db_*.sql.gz 2>/dev/null | head -n 1 || true)"
fi
if [ -z "${STORAGE_FILE}" ]; then
  STORAGE_FILE="$(ls -1t "${BACKUP_DIR}"/storage_*.tar.gz 2>/dev/null | head -n 1 || true)"
fi
if [ -z "${DB_FILE}" ] || [ ! -f "${DB_FILE}" ]; then
  echo "错误：找不到数据库备份文件（可用 --db 指定）" >&2
  exit 1
fi
if [ -z "${STORAGE_FILE}" ] || [ ! -f "${STORAGE_FILE}" ]; then
  echo "错误：找不到文件备份（可用 --storage 指定）" >&2
  exit 1
fi

STORAGE_VOLUME="${STORAGE_VOLUME:-}"
if [ -z "${STORAGE_VOLUME}" ]; then
  STORAGE_VOLUME="$(docker volume ls -q \
    --filter "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME}" \
    --filter "label=com.docker.compose.volume=storage" | head -n 1)"
fi
if [ -z "${STORAGE_VOLUME}" ]; then
  echo "错误：无法定位 storage 卷。请显式设置 STORAGE_VOLUME=..." >&2
  exit 1
fi

echo "即将执行破坏性恢复："
echo "  数据库目标：${POSTGRES_DB}（用户 ${POSTGRES_USER}）"
echo "  数据库备份：${DB_FILE}"
echo "  文件备份：  ${STORAGE_FILE}"
echo "  storage 卷：${STORAGE_VOLUME}"
echo "  操作：停止 api/worker → 删除并重建数据库 → 解压覆盖 storage 卷 → 重启服务"
echo

if [ "${CONFIRM}" -ne 1 ]; then
  echo "未执行恢复。确认无误后追加 --confirm 重新运行。" >&2
  exit 1
fi

if [ -f "${BACKUP_DIR}/SHA256SUMS" ]; then
  if command -v sha256sum >/dev/null 2>&1; then
    echo "校验备份完整性 ..."
    ( cd "${BACKUP_DIR}" && sha256sum -c SHA256SUMS )
  else
    echo "警告：宿主机没有 sha256sum，跳过完整性校验。" >&2
  fi
else
  echo "警告：未找到 SHA256SUMS，跳过完整性校验。" >&2
fi

echo "启动数据库 ..."
${COMPOSE} up -d db redis
for _ in $(seq 1 30); do
  if ${COMPOSE} exec -T db pg_isready -U "${POSTGRES_USER}" -d postgres >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

echo "停止 api / worker-parse / worker-analysis ..."
${COMPOSE} stop api worker-parse worker-analysis >/dev/null 2>&1 || true

echo "恢复数据库 ..."
${COMPOSE} exec -T db psql \
  -U "${POSTGRES_USER}" -d postgres -v ON_ERROR_STOP=1 \
  -v dbname="${POSTGRES_DB}" \
  -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = :'dbname' AND pid <> pg_backend_pid();" \
  >/dev/null
${COMPOSE} exec -T db dropdb -U "${POSTGRES_USER}" --if-exists "${POSTGRES_DB}"
${COMPOSE} exec -T db createdb -U "${POSTGRES_USER}" "${POSTGRES_DB}"
gunzip -c "${DB_FILE}" | ${COMPOSE} exec -T db psql \
  -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" -v ON_ERROR_STOP=1 >/dev/null

echo "恢复上传文件 ..."
docker run --rm \
  -v "${STORAGE_VOLUME}:/data" \
  -v "$(dirname "${STORAGE_FILE}"):/backup:ro" \
  alpine:3.20 \
  sh -c "rm -rf /data/* /data/.[!.]* /data/..?* 2>/dev/null || true; tar -xzf '/backup/$(basename "${STORAGE_FILE}")' -C /data"

echo "重启服务 ..."
${COMPOSE} up -d

echo
echo "恢复完成。请访问管理台确认项目、文件与历史分析结果。"
