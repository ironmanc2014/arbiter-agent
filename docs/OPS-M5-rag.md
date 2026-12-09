# M5 运营规范检索对照

同一版本的 5 份示例规范共 28 个 chunk。份额 Recall@5 对逐题 gold 命中比例取平均。严格 Recall@5 是前五覆盖全部 gold 的题目比例，用来判定漏召回题是否修复。

## 原 30 题

| 检索配置 | 份额 Recall@5 | 严格 Recall@5 | MRR@10 | 查询中位数 / 最大值 |
|---|---:|---:|---:|---:|
| BM25 | 0.8833 | 0.8667（26/30） | 0.6883 | 0.081 / 0.107 ms |
| Dense | 0.8333 | 0.8333（25/30） | 0.6667 | 3.327 / 4.551 ms |
| 混合 | 0.9167 | 0.9000（27/30） | 0.6864 | 3.429 / 4.673 ms |
| 混合加重排 | 0.9667 | 0.9667（29/30） | 0.7372 | 3.558 / 4.828 ms |

计时为 Windows 本机 CPU 热查询，包含查询编码和对应排序，索引构建另计。原 30 题用于选配置，表中的差异描述这批题的结果。[原 30 题逐题数据与冻结记录](OPS-M5-rag-tuning.json)

| 目标题 | BM25 gold 排名 | Dense gold 排名 | 混合 gold 排名 | 重排后 gold 排名 | 修复验收 |
|---|---:|---:|---:|---:|---|
| `qa-06` | 8、5 | 3、2 | 6、2 | 5、2 | 通过，两条均进前五 |
| `qa-15` | 6 | 6 | 7 | 4 | 通过 |
| `qa-16` | 18 | 17 | 15 | 14 | 未通过，候选已有 gold，最终排序仍靠后 |
| `qa-18` | 6 | 2 | 4 | 3 | 通过 |

BM25 原来完整命中的 26 题在混合加重排配置下全部保留。Dense 单独使用时，`qa-13`、`qa-23`、`qa-24` 回退。重排前后各题的候选集合一致。

Dense 采用 BGE small 中文模型的 INT8 ONNX 权重。混合取每路前 20 条做等权倒数排名融合。重排对候选的 BM25、全文向量相似度和段内最高向量相似度分别归一化，权重为 0.50、0.25、0.25。冻结记录固定源码、模型文件、文档内容指纹和运行时版本。[模型权重](https://huggingface.co/Xenova/bge-small-zh-v1.5)

## 冻结后的 10 道新题

另一位 Agent 只从原规范独立出题并逐题核对出处，gold 待人工复核。10 题共 13 条 gold，其中 3 题需要两条 gold。运行前检查源码、模型文件、运行时、检索配置和文档指纹与冻结记录一致，并检查两批题目的 ID 和题面无重叠。[新题及标注依据](../corpus/ops_rag_holdout.json) · [逐题结果](OPS-M5-rag-holdout.json)

| 检索配置 | 份额 Recall@5 | 严格 Recall@5 | MRR@10 |
|---|---:|---:|---:|
| BM25 | 0.9000 | 0.9000（9/10） | 0.7343 |
| Dense | 0.9000 | 0.9000（9/10） | 0.6343 |
| 混合 | 0.9000 | 0.9000（9/10） | 0.6200 |
| 混合加重排 | 1.0000 | 1.0000（10/10） | 0.8033 |

新增完整命中来自 `ops-holdout-07`，对应的事件恢复说明从第 7 升到第 5。BM25 完整命中的 9 题全部保留。样本范围是同一套示例规范上的 10 道新题。

## 复跑

先安装仓库根目录的 `requirements.txt`，再准备向量检索依赖。模型和 tokenizer 下载到用户缓存，ONNX Runtime 安装到同一缓存的独立目录。

```powershell
$ragCache = Join-Path $env:LOCALAPPDATA 'Arbiter\m5-bge-small-zh-v1.5'
python -m pip install tokenizers==0.22.2 huggingface_hub==1.7.2
python -m rag.dense --model-dir $ragCache
python -m pip install --target (Join-Path $ragCache 'deps') --no-deps onnxruntime==1.24.4
$env:PYTHONPATH = Join-Path $ragCache 'deps'
$m5Out = Join-Path $env:TEMP ('ops-m5-' + [guid]::NewGuid().ToString('N') + '.json')
python -X utf8 -m eval.ops_rag_compare --model-dir $ragCache --out $m5Out
$m5HoldoutOut = Join-Path $env:TEMP ('ops-m5-holdout-' + [guid]::NewGuid().ToString('N') + '.json')
python -X utf8 -m eval.ops_rag_compare --model-dir $ragCache --qa corpus/ops_rag_holdout.json --frozen docs/OPS-M5-rag-tuning.json --out $m5HoldoutOut
```
