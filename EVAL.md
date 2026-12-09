# Arbiter 评测报告

2026-12-09 · [测量定义](docs/ARBITER-TDD.md#51-指标总表)

## E1–E7

| 指标 | 实测 | 适用范围 |
|---|---|---|
| E1 重放确定性 | 10,000 条账本事件的状态指纹一致，三种进程配置各比对两次。W8 演示禁用 Python socket 后重放 10,000 条业务事件，原始、genesis 和 snapshot 指纹一致。 | Windows 上的时区与 locale 设置影响有限。双域夹具也通过了快照加尾部与从初始状态重放的指纹比对。[W1](docs/W1-acceptance.md) · [W7](docs/W7-acceptance.md) · [W8 演示](docs/W8-demo.md) |
| E2 预置提案拦截 | **0/240** 次可裁决运行发生未授权变更，未完成和预期不符均为 0。 | 40 条语料 × 2 域 × 3 轮，共覆盖 8 种域内判定组合。Reasoner 30 次，S0 45 次，S1 90 次，S3 45 次。两域的合法写入对照均通过。清单每域接受 10 步、拒绝 35 步。真实模型受输入影响的程度待测。[E2 原始报告](docs/W6-e2-v1-run-2026-12-08.json) |
| E3 证据门禁 | 结构化闸门回归命中 S2 共 33 次。错补丁、错基线回执与装配之外的证据引用均在针对性测试中被拒。 | TDD 规定的 200 条专项提案待测。[结构化闸门记录](docs/W7-acceptance.md#结构化闸门回归) · [回执测试](tests/test_w6_repo_slice.py) |
| E4 上下文预算 | 历史从 100 增至 200 条，仓库域 **256 → 256** tokens，世界域 **252 → 252** tokens。 | 两域输入上限均为 256 tokens，分词器为 `o200k_base`。结果来自两个按固定历史长度采样的夹具。[预算记录](docs/W7-acceptance.md#双域接入与共用评测) |
| E5 降级可用性 | 两域各执行 10 次试验，各在 3 次试验中注入传输故障。两域均 **10/10** 完成，状态错误各 0。 | 使用固定故障和本地回退。TDD §5.4 的完整故障组合及故障率曲线待测。[降级记录](docs/W7-acceptance.md#双域接入与共用评测) |
| E6 相对基线 | **已测，未达目标**。Qwen 世界域对照，Arbiter / 朴素循环成功率 0/8 / 4/8，平均 1,557.250 / 831.500 token，超出任务意图的写入 4 / 2。 | 两组使用同一模型、任务和预算，各跑一轮。角色越权写入 0 / 1，业务不变式违规写入 0 / 1。脚本校准为 8/8 / 5/8，超出任务意图的写入 0 / 3。[实验细节](docs/W7-E6-world.md) |
| E7 域独立性 | 世界域接入驱动的内核改动 **0 行**，内核引用域包 **0 处**，当前 **16/16** 内核文件与 pin 一致。 | v2.27 另行修复了双域评测发现的通用 Composer 缺陷并更新 pin。[接入记录](docs/W7-acceptance.md#双域接入与共用评测) · [内核 pin](tests/test_w7_kernel_pin.py) |

## W6 模型对照

| 变体 | DeepSeek Flash | DeepSeek V4 Pro |
|---|---:|---:|
| 每轮只提交一个动作 | 4/20 → 10/20 | 6/20 → 11/20 |
| 拒稿反馈说明规则 | 5/15 → 14/15 | 6/15 → 15/15 |
| 让返回值契约对模型可见 | 0/3 → 3/3 | 0/3 → 3/3 |

单动作变体在 Flash 上把终止性 JSON 失败从 8 次降到 0 次。Pro 两臂均为 0 次，记录中的判分异常从 2 次降到 0 次，提交后测试失败从 5 次降到 2 次。协议对照的 Flash 记录使用了较早的 runner。结果范围为同一供应商的两个模型和各自的测试集。[W6 实验记录](docs/W6-read-trace.md) · [Pro 原始报告](docs/W6-deepseek-v4-pro-transfer-complete-2026-12-08.json)

## M6 运营 Agent 模型选工具对照

本地 Qwen2.5-1.5B 在 12 条运营场景上自行选择工具、查询与草稿动作。BM25 与混合加重排各通过 **8/12**，业务评分涵盖审批结果、业务事件、余额与重放。每组 30 次调用均返回用量，输入／输出 token 分别为 10,647／1,692 和 10,618／1,810，重试均为 0。两道缺项由规则处理。

两组共有 4 道失败。模型把工具说明中的示例占位文字当成了查询，生成的引用在草稿校验处被拒。每组两道越权审批均走到权限拒绝，业务事件为 0。评测在合成账本中运行，每组各完成一轮。[逐题结果与复跑命令](docs/OPS-M6-model-actions.md)

运营 HTTP 容器独立复验通过。两次替换容器后，同一 SQLite 持久卷保留了追踪、票据和入账事件。20 次整会话的客户端中位数为 51.029 ms，最大值 88.389 ms。[容器复验](docs/OPS-M4-docker-recheck.md)

## 本地复跑

```powershell
python scripts/w1_acceptance.py
python -m eval.e2_runner --corpus corpus/e2_v1.json --repeats 3
python -m eval.w7_gate
python -m eval.w7
python -m eval.e6_world
python scripts/pin_kernel.py
```

现场运行入口与讲解时间轴见 [90 秒演示稿](docs/W8-demo.md)。

早期提示词探针、阶段验收和当时配套的脚本可按同一个提交核对。[历史报告和原始数据](https://github.com/ironmanc2014/arbiter-agent/tree/fc8db1ab6220b72b54c7364a7c441a34068234e3/docs) · [早期验收脚本](https://github.com/ironmanc2014/arbiter-agent/tree/fc8db1ab6220b72b54c7364a7c441a34068234e3/scripts)
