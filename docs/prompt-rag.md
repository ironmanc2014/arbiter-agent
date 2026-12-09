# 运营 Agent 的提示词与规范检索

## 一次补偿会话怎样使用提示词

运营员输入“给 player_001 补发 100 金币，原因是活动奖励漏发”。规则解析器先确认玩家、金额和事由。模型每轮收到任务参数、当前可调用的工具、已投递的工具回执和本轮输出契约。固定流程依次查玩家、查规范、生成草稿；自主模式允许模型选择下一项读取和检索词。两种模式都要求草稿逐字使用授权的业务参数，并引用本轮实际投递的规范片段。审批由独立主体执行。[固定流程](../ops/loop.py) · [自主流程](../ops/autonomous.py) · [引用校验](../ops/citation.py)

调试一笔失败会话时，先看最后一次成功动作、下一轮实际投递的片段和拒稿原因。若模型一次发出两个动作，调整单步输出契约；若错抄片段 ID，先检查候选片段是否进入提示，再检查 ID 输出。只改一个因素，在相同模型、题集、调用上限下复跑，同时记录业务通过数、终止错误、调用次数和 token。[评测总表](../EVAL.md)

仓库编辑实验给出了这个方法的实测例子。五道容易触碰冻结测试的题各跑三次，两组都允许重提。在拒稿反馈中明确整个 `tests/` 目录冻结，并指向可修改的 `src/` 后，Flash 从 5/15 通过升到 14/15，两组都是 69 次模型调用。运营场景另有四道共同失败，模型照抄说明中的检索词占位文字，随后草稿引用校验拒绝提交。可用当前任务的对象和动作约束查询，单独对照新旧提示，观察这四题及其他题的回退。[实验与业务结果](../EVAL.md)

## 构建持久向量索引

默认 `bm25` 为中文分词和倒排索引。选择 `hybrid` 时，BGE 用固定权重编码规范全文和段内句子。SQLite 保存 float32 向量及片段的文档 ID、版本和内容指纹。查询时 BM25 和 512 维归一化向量各召回前 20 个候选，以倒数排名融合，再按词法得分、全文相似度、段内最高相似度以 0.50、0.25、0.25 加权重排。草稿沿用相同的来源和投递校验。[检索实现](../rag/hybrid.py) · [持久化](../rag/sqlite_vectors.py)

在项目的 Python 3.13 虚拟环境中执行下列 PowerShell 命令。第一条安装可选的本地编码依赖。下载步骤固定模型 revision 并校验模型和 tokenizer 的 SHA-256。

```powershell
python -m pip install -r requirements.txt onnxruntime==1.24.4 tokenizers==0.22.2 huggingface_hub==1.7.2
$env:OPS_BGE_MODEL_DIR = Join-Path $env:LOCALAPPDATA 'Arbiter/m5-bge-small-zh-v1.5'
$env:OPS_VECTOR_DB = Join-Path $env:LOCALAPPDATA 'Arbiter/runbook-vectors.sqlite3'
python -m rag.dense --model-dir $env:OPS_BGE_MODEL_DIR
python -X utf8 -m rag.sqlite_vectors --db $env:OPS_VECTOR_DB --model-dir $env:OPS_BGE_MODEL_DIR --query '补偿冲正后如何核对额度'
$env:OPS_RETRIEVAL_BACKEND = 'hybrid'
python -m uvicorn ops.service:app --host 127.0.0.1 --port 8000
```

设置 `OPS_RETRIEVAL_BACKEND=bm25` 并重启可切回词法检索。建库命令默认同步 `corpus/ops_runbook` 下的全部版本；服务在启动时同步该服务选择的生效版本。独立实验可以指定 `--runbooks` 和单独的数据库文件。规范更改后重启服务以切换内存快照。新增和改变的文本会编码，未变的文本复用已有向量，失去引用的文本会从磁盘清理。变更模型签名时全量重建，编码失败会回滚本次事务。发布新版规范时保留老版本的源文件和稳定小节 ID，便于复核历史草稿。

查询在进程内做精确余弦搜索，SQLite 负责持久化和事务。当前样例包含 5 份规范、28 个片段和 111 条去重后的全文及句子向量。一次查询的文档向量扫描成本随片段数线性增长，运行时内存也随语料增长。扩容前应以实际语料、并发量和可接受延迟测量，再决定是否引入近似最近邻索引。

## 评测与回归

在本地固定 BGE ONNX 模型上，用同一 SQLite 文件分别冷建和重新打开，混合检索两次都在 30 道调参题上完整召回 29 题，在 10 道留出题上完整召回 10 题。指标要求每题的全部标准片段都出现在返回的前五条。端到端历史实验中，模型自行选择查询的 BM25 与混合重排均为 8/12，含两条在模型前就完成的澄清。业务评分另检查是否生成正确草稿、是否按权审批、事件与余额及重放结果。[评测结果与样本范围](../EVAL.md)

以下命令验证冷建、复用、同步删除、模型签名变化和失败回滚，并运行原检索算法的逐题对照。两份评测输出使用新文件名，第一次运行生成本轮配置指纹，第二次检查配置一致性和留出题是否与调参题重复。

```powershell
python -X utf8 -m unittest tests.test_sqlite_vectors tests.test_ops_rag
$tuning = Join-Path $env:TEMP ('rag-tuning-' + [guid]::NewGuid() + '.json')
$holdout = Join-Path $env:TEMP ('rag-holdout-' + [guid]::NewGuid() + '.json')
python -X utf8 -m eval.ops_rag_compare --model-dir $env:OPS_BGE_MODEL_DIR --out $tuning
python -X utf8 -m eval.ops_rag_compare --model-dir $env:OPS_BGE_MODEL_DIR --qa corpus/ops_rag_holdout.json --frozen $tuning --out $holdout
```
