# M6 真实模型会话用量基线

2026-12-09 在本机通过 llama.cpp b13097 Vulkan 运行 Qwen2.5-1.5B-Instruct Q4_K_M。固定一条补偿指令、BM25 检索和合成账本，真实模型运行查询玩家、检索规范、生成草稿三个回合。随后由独立主体审批并冲正，余额从 500 到 501 再回到 500，独立重放与当前状态一致。

| 完整会话 | 耗时 | 模型调用 | 重试 | 有用量 | 输入 token | 输出 token | 合计 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 固定提示，业务验收通过 | 1,643.892 ms | 3 | 0 | 3/3 | 1,045 | 150 | 1,195 |

耗时从 Agent 开始处理到冲正及重放核对完成。SDK 自动重试关闭，评测按每次请求尝试记录端点用量。端点返回缺失时保留空值。表中是单次本机运行的实际 token 数，范围为该模型、任务和配置。[成功会话原始记录](OPS-M6-model-cost.json)

探索期间，第一版提示出现过早提案，终止前 3 次调用含 1 次重试，输入 603、输出 161 token。第二版在第三轮重复检索，3 次调用，输入 1,082、输出 142 token。最终提示在每轮声明当前动作和出参，草稿阶段仍通过原有的引用与写入校验。另有诊断调用。[第一版失败复跑](https://github.com/ironmanc2014/arbiter-agent/blob/fc8db1ab6220b72b54c7364a7c441a34068234e3/docs/OPS-M6-model-cost-v1-replay.json) · [第二版失败复跑](https://github.com/ironmanc2014/arbiter-agent/blob/fc8db1ab6220b72b54c7364a7c441a34068234e3/docs/OPS-M6-model-cost-v2-replay.json)

## 复跑

使用同一量化文件，SHA-256 为 `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e`。模型和便携运行时已下载到下列本机缓存目录。在两个 PowerShell 窗口分别启动本地端点和评测。[模型文件](https://modelscope.cn/api/v1/models/Qwen/Qwen2.5-1.5B-Instruct-GGUF/repo?Revision=master&FilePath=qwen2.5-1.5b-instruct-q4_k_m.gguf) · [llama.cpp b13097](https://github.com/ggml-org/llama.cpp/releases/tag/b13097)

```powershell
$opsModelCache = Join-Path $env:TEMP 'arbiter-ops-llama-b13097'
& (Join-Path $opsModelCache 'llama-server.exe') -m (Join-Path $opsModelCache 'qwen2.5-1.5b-modelscope.gguf') --alias qwen2.5-1.5b-instruct-q4_k_m --host 127.0.0.1 --port 18447 -c 8192 -np 1 -ngl auto --reasoning off --no-warmup
```

```powershell
$m6Out = Join-Path $env:TEMP ('ops-m6-' + [guid]::NewGuid().ToString('N') + '.json')
python -X utf8 -m eval.ops_model_cost --base-url http://127.0.0.1:18447/v1 --model qwen2.5-1.5b-instruct-q4_k_m --out $m6Out
```

---

## M6 三组实验的口径与结论（补记 2026-12-09）

三份原始记录：[OPS-M6-retrieval-probe.json](https://github.com/ironmanc2014/arbiter-agent/blob/fc8db1ab6220b72b54c7364a7c441a34068234e3/docs/OPS-M6-retrieval-probe.json)、`OPS-M6-retrieval.json`、`OPS-M6-topology.json`。
12 条运营场景，模型 `qwen2.5-1.5b-instruct-q4_k_m`。

### 1. 模型参与度不同，三组不能混为一谈

| 记录 | 规划 | 检索 | 调用 | 输出 token | 这一组实际测的是什么 |
|---|---|---|---:|---:|---|
| `retrieval-probe` | 固定工具顺序 | BM25 / 混合加重排 | 31 / 31 | 1,615 / 1,678 | 题集绑定查询，模型生成工具和草稿响应 |
| `retrieval` | 固定工具顺序 | BM25 / 混合加重排 | 30 / 30 | 1,547 / 1,611 | 在相同查询上比较检索配置 |
| `topology` | 固定工具顺序 | 混合加重排 | 30 / 40 | 1,611 / 1,890 | 对比有无引用 Agent |

输出用量均从原始记录逐次求和。三组均调用本地真实模型，工具顺序由代码规定，实际查询来自题集。探针两臂各记录 7 次检索，14 次查询均与题集查询逐字一致。

### 2. 核心发现：离线检索指标与端到端成功率背离

| 口径 | BM25 | 混合+重排 |
|---|---:|---:|
| M5 离线：30 题严格 Recall@5 | 26/30 | **29/30** |
| M6 probe：固定动作、题集查询下的端到端通过 | **8/12** | 7/12 |
| M6 retrieval：固定调用端到端通过 | **11/12** | 10/12 |
| M6 retrieval：gold 全部被引用 | **7** | 5 |

M5 的 qa-16 在扩大候选后排第 15，重排升到第 14，仍低于前五。M6 使用另一套场景，混合组的一道越权题在草稿引用校验处失败，BM25 组走到审批拒绝。这两套评测分别记录离线检索指标与业务动作是否符合预期。

### 3. 多 Agent 对照：这个场景不值得

| | 单 Agent | 双 Agent |
|---|---:|---:|
| 通过 | 10/12 | 11/12 |
| 模型调用 | 30 | 40 |
| 输入 token | 10,650 | 16,085（+51%） |

固定动作实验中双 Agent 多通过 1 道，输入 token 增加约 51%。本版保留单 Agent，收益估计基于各臂一次运行。

### 4. 分母说明

两组端到端实验均为 12 条场景，但只起了 10 个模型会话——
有 2 条场景在进入模型前就结束。通过率分母仍是 12，
但涉及模型行为的指标（调用数、token）分母实际是 10，报告里必须分开写。

### 5. 复跑条件

`eval/ops_cases.py --model-dir <路径> --experiment retrieval|topology --out <json>`。
需要本地模型服务在跑；本轮结束后服务已停止，端口无监听，故未复跑。
第一轮（3 条卡在检索前）的记录保留，未覆盖。

新一轮由模型自行选择工具和查询，两组各跑 12 条。详见 [M6 模型选工具对照](OPS-M6-model-actions.md)。
