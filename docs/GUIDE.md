# OMO 引导与使用手册

> L2 治理内核：Phase / Task / Debt / Audit 生命周期，以及受治理的状态变更入口。

## 这是什么

OMO 是体系的**治理内核**：所有受治理的状态变更（目标、任务、债务、审计）都通过它留痕，
避免直接写 `.omo/`。它同时提供 CLI、MCP、SSE 守护进程与 c2g 策略入口。

## 安装

```bash
uv sync
```

## 快速开始

```bash
# 治理审计
uv run python -m omo.cli governance audit

# 直接写面检查（非 broker 的直接 .omo 写入属违规）
uv run python -m omo.cli lint direct-omo-io

# 启动 MCP 服务
uv run omo-mcp
```

## 命令参考

| 入口 | 用途 |
|---|---|
| `omo` | 主 CLI（治理生命周期） |
| `omo-mcp` | MCP Server（Agent 调用） |
| `omo-sse-daemon` | SSE 守护进程 |
| `omo-debt` | 债务评分与分级 |
| `c2g` / `c2g-mcp` | 战略需求 ingress（Concept/Pitch/Bet → 治理任务） |
| `cards` | 卡片工具 |

## 示例

- [`../examples/omo_governance_demo.sh`](../examples/omo_governance_demo.sh)

## 红线

- 不直接写 `.omo/`；状态变更走 OMO CLI / MCP / 注册 broker。
- 新治理面必须同时具备运行时行为、registry 条目与验证门禁。

## 延伸阅读

- [README.md](../README.md) · [docs/DEVELOPMENT.md](DEVELOPMENT.md)
