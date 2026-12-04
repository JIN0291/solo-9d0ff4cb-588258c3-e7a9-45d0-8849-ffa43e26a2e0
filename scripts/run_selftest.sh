#!/usr/bin/env bash
# 交付前自测入口：单元测试 + 单流 ECN 四场景 + 双流公平三场景 +（若有 Flask）HTTP 冒烟。
# 在仓库根目录执行：bash scripts/run_selftest.sh
set -euo pipefail

cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"

echo "############################################################"
echo "# 1/4 单元测试（队列策略 / 协议 / ECN 套接字 / 双流调度器）"
echo "############################################################"
"$PY" -m unittest discover -s tests -p 'test_*.py' -v

echo
echo "############################################################"
echo "# 2/4 单流 ECN 无头自测（畅通 / 中断 / 关 ECN / 轻载）"
echo "############################################################"
"$PY" scripts/selftest.py "$@"

echo
echo "############################################################"
echo "# 3/4 双流公平争用无头自测（三阶段 / 全程争用 / 丢包隔离）"
echo "############################################################"
"$PY" scripts/dual_selftest.py "$@"

echo
echo "############################################################"
echo "# 4/4 Flask HTTP 冒烟（需要 Flask；容器镜像内自带）"
echo "############################################################"
if "$PY" -c "import flask" 2>/dev/null; then
  "$PY" scripts/http_smoke.py
else
  echo "当前解释器未安装 Flask，跳过 HTTP 冒烟。"
  echo "可在容器内运行本脚本（docker compose run --rm selftest），"
  echo "或本地安装依赖：pip install -r requirements.txt"
fi

echo
echo "全部自测步骤完成。报告见 reports/selftest-result.json 与 reports/dual-selftest-result.json"
