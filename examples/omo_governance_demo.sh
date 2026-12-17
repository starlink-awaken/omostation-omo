#!/usr/bin/env bash
# OMO 治理内核演示。
# 运行：cd omostation-omo && uv run bash examples/omo_governance_demo.sh
set -euo pipefail

echo "== 1. 治理审计 =="
uv run python -m omo.cli governance audit || echo "(需完整工作区上下文)"

echo
echo "== 2. 直接写面 lint =="
uv run python -m omo.cli lint direct-omo-io || echo "(发现违规时会列出)"

echo
echo "== 3. CLI 帮助 =="
uv run omo --help | head -20
