# 工作流、模型与人工审批

规范复核由研究员检索条款，再将原文和来源交给复核员。选择配置好的聊天模型时，两位角色分别由 LangChain 的 `create_agent` 驱动。研究员可以调用 `search_runbook`，复核员依据工具实际返回的条款回答。离线演示使用同样的交接流程，按原问题检索并返回规范原文。

补偿流程接受已经通过草稿校验的 `draft_id`。提交角色通过 `StructuredTool` 进入运营应用申请票据，审批节点调用 LangGraph `interrupt`。主管核对玩家、金额、事由和引用后提交决定。服务按登录身份检查审批权限和申请人隔离，由 Arbiter 检查票据基线并写入事件。

## HTTP 协议

所有请求使用登录令牌。流程 ID 接受 1～96 位字母、数字、下划线和连字符。

| 操作 | 方法与路径 | 请求示例 |
| --- | --- | --- |
| 复核规范 | `POST /workflows` | `{"workflow_id":"review_01","kind":"review","instruction":"补偿的单笔上限是多少？"}` |
| 提交补偿 | `POST /workflows` | `{"workflow_id":"grant_01","kind":"compensation","instruction":"draft_实际ID"}` |
| 查看角色轨迹和结果 | `GET /workflows/grant_01` | 申请人或有审批权限的主管 |
| 作出人工决定 | `POST /workflows/grant_01/resume` | `{"decision":"approve","reason":"已核对活动记录"}` |

复核请求可指定由 `GET /models` 列出的 `model` 别名。返回的 `history` 按完成顺序列出角色。`pending` 时，`result.request` 含待审业务参数，`result.ticket_id` 对应账本票据。审批后使用 `result.event_ids` 核对已提交事件，`result.resolution` 反映真实记录的审批人和决定。主管也可以发送 `deny`。

重复提交相同流程 ID 和相同输入返回原进度，改换该流程的业务输入返回 HTTP 409。审批重试须使用同一账号、决定和事由。主管可以查看补偿申请，只读规范复核的结果仅对申请人可见。

## 扩展角色

在受信任的宿主代码中使用 `Team` 注册领域角色、可调用工具、允许交接的目的角色以及总步数预算。每次处理只拿到本角色的工具集合和本次交接的数据副本。处理器可调用 LangChain agent 或普通 Python 函数。工具工厂从服务端传入的主体绑定权限。

```python
from workflows.graph import WorkflowDefinition, WorkflowService
from workflows.team import Handoff, Role, Team

def lookup(data, tools):
    passages = tools["lookup_article"](data["instruction"])
    return Handoff("editor", {"passages": passages})

def edit(data, tools):
    return Handoff(None, {"report": tools["render_report"](data["passages"])})

team = Team([
    Role("researcher", lookup, ("lookup_article",), ("editor",)),
    Role("editor", edit, ("render_report",)),
], entry="researcher", max_steps=2)

# application、retriever 和 issue_tools 由宿主提供。
# issue_tools(principal) 返回已绑定该用户的 lookup_article 和 render_report。
service = WorkflowService(
    "workflows.sqlite3", application, retriever,
    workflows={"article_review": WorkflowDefinition(team, issue_tools)},
)
try:
    result = service.start(principal, "report_01", "article_review", "值班交接")
finally:
    service.close()
```

在 HTTP 层开放新增团队时，将其名称加入 `ops.service.WorkflowBody.kind`，并在运行时构造服务时传入团队定义。角色方法返回的交接数据会写入检查点，使用可序列化的数据；外部写操作采用相同业务幂等键重试。增加流程种类后应测试越权读取、故障重试和预期终态。

## 持久化与 LangSmith

LangGraph 的 SQLite 检查点保存角色位置、交接数据和人工中断。对默认 Docker 账本 `/data/ops.sqlite3`，检查点位于 `/data/ops.sqlite3.workflows.sqlite3`。备份时停止写入并连同两个数据库及各自的 WAL 文件保存，恢复时使用同一批备份。运营账本保存真实票据和审批事实。服务重启后，通过原流程 ID 读取或继续。

服务端设置 `LANGSMITH_TRACING=true`、`LANGSMITH_API_KEY` 和 `LANGSMITH_PROJECT` 后重启，可在该项目查看图节点、工具和模型调用。追踪记录可能包含问题、规范片段和审批工作流参数。默认配置在本地保留图状态。

```powershell
python -m pip install -r requirements.txt
python -X utf8 -m unittest tests.test_workflows_team tests.test_workflows_graph
python -X utf8 -m workflows.evaluation
```

最后一个命令使用 LangSmith SDK 对 10 道留出题运行 BM25 规范复核，用前五条来源覆盖的金标准片段比例作为每题得分并取均值。使用 `--limit 2` 可做快速检查。显式使用 `--upload` 时，SDK 在配置的 LangSmith 工作区创建或复用 `arbiter-ops-runbook-holdout-v1` 数据集并上传实验结果。该评测衡量检索覆盖情况，答案是否正确需要独立评估。

## Docker 混合检索

默认镜像在 Node 24 构建阶段编译 Vue 工作台，Python 镜像提供静态资源和 BM25 检索。需要 BGE 混合检索时，可选构建参数会为镜像安装 ONNX Runtime 和分词器。

```powershell
docker build -f deploy/Dockerfile --build-arg INSTALL_HYBRID=true -t arbiter-ops:hybrid .
$model = (Resolve-Path $env:OPS_BGE_MODEL_DIR).Path
docker run --rm -p 127.0.0.1:8080:8080 -v arbiter-ops-data:/data --mount "type=bind,source=$model,target=/models/bge,readonly" -e OPS_RETRIEVAL_BACKEND=hybrid -e OPS_BGE_MODEL_DIR=/models/bge -e OPS_VECTOR_DB=/data/vectors.sqlite3 arbiter-ops:hybrid
```

模型目录应包含项目固定版本的 `onnx/model_quantized.onnx` 和 `tokenizer.json`，启动时校验内容指纹。模型权重由挂载目录提供。[模型准备与向量库维护](prompt-rag.md)
