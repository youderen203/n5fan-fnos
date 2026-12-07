#!/bin/bash
# ============================================================
# build.sh — 校验并一键打包 n5fan.fpk（飞牛 fnOS 应用包）
# ============================================================
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
PROJ="${ROOT}/n5fan"

echo "==> 1. 权限与语法预检"
chmod +x "${PROJ}/cmd/"* "${PROJ}/app/scripts/"* "${PROJ}/app/server/n5fand.py"

for shf in "${PROJ}/cmd/"* "${PROJ}/app/scripts/n5fan-lib" "${PROJ}/app/scripts/n5fan-kmod" "${PROJ}/app/scripts/n5fan-restore" "${PROJ}/app/scripts/n5fan-watchdog" "${PROJ}/app/scripts/n5fan-probe"; do
  bash -n "${shf}"
done
echo "    Shell 脚本语法检查通过"

python3 -m py_compile \
  "${PROJ}/app/server/"*.py \
  "${PROJ}/app/server/hal/"*.py \
  "${PROJ}/app/scripts/n5fanctl"
echo "    Python 语法检查通过"

python3 - "${PROJ}" <<'PY'
import json, sys, os
proj = sys.argv[1]
json_files = [
    "config/privilege",
    "config/resource",
    "wizard/install",
    "wizard/config",
    "wizard/uninstall",
    "app/ui/config",
    "app/data/ec_map.json",
    "app/data/presets.json",
]
for rel in json_files:
    p = os.path.join(proj, rel)
    with open(p, "r", encoding="utf-8") as fh:
        json.load(fh)
print(f"    {len(json_files)} 个 JSON 配置文件解析通过")
PY

echo "==> 2. 清理 Python 缓存目录 (__pycache__)"
find "${PROJ}" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
find "${PROJ}" -name "*.pyc" -o -name ".DS_Store" -delete 2>/dev/null || true

echo "==> 3. 查找 fnpack 打包工具"
OS="$(uname -s | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m)"
case "${ARCH}" in
  x86_64|amd64) ARCH="amd64" ;;
  arm64|aarch64) ARCH="arm64" ;;
esac

FNPACK=""
for cand in \
  "${ROOT}/.tools/fnpack-1.2.3-${OS}-${ARCH}" \
  "${ROOT}/.tools/fnpack-${OS}-${ARCH}" \
  "${ROOT}/.tools/fnpack" \
  "$(command -v fnpack 2>/dev/null || true)"; do
  if [ -n "${cand}" ] && [ -x "${cand}" ]; then
    FNPACK="${cand}"
    break
  fi
done

if [ -z "${FNPACK}" ]; then
  echo "ERROR: 未找到适用于 ${OS}/${ARCH} 的 fnpack，请下载放到 ${ROOT}/.tools/" >&2
  exit 1
fi
echo "    使用工具: ${FNPACK}"

echo "==> 4. 执行 fnpack build"
rm -f "${PROJ}/n5fan.fpk"
( cd "${PROJ}" && "${FNPACK}" build )

FPK="${PROJ}/n5fan.fpk"
if [ ! -f "${FPK}" ]; then
  echo "ERROR: 未生成 ${FPK}" >&2
  exit 1
fi

echo "==> 5. 产物校验"
ls -lh "${FPK}"
tar -tzf "${FPK}"
echo "打包完成: ${FPK}"
