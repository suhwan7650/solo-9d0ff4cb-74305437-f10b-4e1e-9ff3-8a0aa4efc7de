#!/usr/bin/env bash
# 端到端演示：对正在运行的服务（Docker Compose 或本地 uvicorn）走一遍
#   跨域批查 -> 撤源路由 -> 撤导入关系 -> 错误更新被拒绝且原配置保留
# 用法: BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
PY="${PYTHON:-python3}"

section() {
  printf '\n======================================================================\n'
  printf '== %s\n' "$1"
  printf '======================================================================\n'
}

# 输出 JSON：优先 jq，其次 python json.tool，最后原样
pretty() {
  if command -v jq >/dev/null 2>&1; then jq .;
  elif command -v "$PY" >/dev/null 2>&1; then "$PY" -m json.tool;
  else cat; fi
}

# request <METHOD> <PATH> [JSON_BODY]  —— 打印状态码与美化响应体
request() {
  local method="$1" path="$2" body="${3:-}"
  local tmp; tmp="$(mktemp)"
  local code
  if [ -n "$body" ]; then
    code="$(curl -sS -o "$tmp" -w '%{http_code}' \
      -X "$method" -H 'Content-Type: application/json' --data "$body" \
      "$BASE_URL$path")"
  else
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE_URL$path")"
  fi
  printf '[HTTP %s] %s %s\n' "$code" "$method" "$path"
  pretty < "$tmp"
  rm -f "$tmp"
}

echo "园区备份网段共享 · 虚拟路由域导入服务 —— 端到端演示"
echo "目标服务: $BASE_URL"
date -u '+UTC %Y-%m-%d %H:%M:%S'

# 等待服务就绪
section "0. 等待 /api/health 就绪"
for i in $(seq 1 30); do
  if curl -fsS "$BASE_URL/api/health" >/dev/null 2>&1; then
    request GET /api/health
    break
  fi
  sleep 1
done

section "1. 重置为内置演示配置（保证每次演示起点一致）"
request POST /api/admin/reset

section "2. 录入结果总览：5 个虚拟路由域、各自本地路由数与导入顺序"
request GET /api/domains

section "3. 跨域批查 vrf-office（9 个目的地址，整批同一配置快照）"
request POST /api/lookup/batch '{
  "domain": "vrf-office",
  "destinations": ["10.10.1.5","10.10.2.7","10.10.9.9","10.20.0.1",
                   "172.20.1.1","172.31.5.5","192.168.100.7",
                   "192.168.5.5","8.8.8.8"]
}'

section "4. 跨域批查 vrf-dmz（导入顺序与 office 相反：peer 在前）"
request POST /api/lookup/batch '{
  "domain": "vrf-dmz",
  "destinations": ["10.10.2.7","192.168.100.7","10.10.1.5","172.31.5.5","10.20.0.1"]
}'

section "5. 跨域批查 vrf-chain（只导入 vrf-office 的本地路由，禁止级联转供）"
request POST /api/lookup/batch '{
  "domain": "vrf-chain",
  "destinations": ["10.10.1.5","10.10.2.7","10.20.0.1","192.0.2.5"]
}'

section "6. 撤回源路由：删除 backup-core 的 10.10.0.0/16"
request DELETE /api/domains/backup-core/routes/10.10.0.0/16
printf '\n-- 撤回后重新批查 vrf-office（同 /16 改走 backup-peer）--\n'
request POST /api/lookup/batch '{
  "domain": "vrf-office",
  "destinations": ["10.10.2.7","10.10.9.9","10.20.0.1","10.10.1.5"]
}'

section "7. 撤回导入关系：删除 vrf-office -> backup-core"
request DELETE /api/domains/vrf-office/imports/backup-core
printf '\n-- 撤回后重新批查 vrf-office（core 的 /8 消失=>不可达；重叠 /24 改走 peer）--\n'
request POST /api/lookup/batch '{
  "domain": "vrf-office",
  "destinations": ["10.20.0.1","192.168.100.7","10.10.2.7","10.10.1.5","8.8.8.8"]
}'

section "8. 错误更新被拒绝，原配置保留（版本号不变）"
request GET /api/health
printf '\n-- 8a. 非法前缀更新（应 400，路由表不变）--\n'
request PUT /api/domains/backup-core/routes \
  '{"prefix":"10.9.9.9/33","next_hop":"10.0.0.1"}'
printf '\n-- 8b. 导入顺序引用不存在的源域（应 400，导入顺序不变）--\n'
request PUT /api/domains/vrf-office/imports \
  '{"sources":["backup-core","typo-source"]}'
printf '\n-- 8c. 核对 vrf-office 当前导入顺序仍为 [backup-peer]（第 7 步后的状态）--\n'
request GET /api/domains/vrf-office

section "9. 单地址查路（/docs 里也可直接 Try it out）"
request GET '/api/domains/vrf-dmz/lookup?ip=10.10.2.7'

printf '\n演示完成。可在浏览器打开 %s/docs 交互操作。\n' "$BASE_URL"
