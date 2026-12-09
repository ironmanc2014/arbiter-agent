# Arbiter 项目代码级分析

> 通读范围：`arbiter/` 全部 16 文件、`packs/` 全部 7 文件、`ops/`+`rag/`+`mcp_server/`+`deploy/`、`eval/`+`bench/`+`scripts/`、`tests/` 42 文件、`docs/` 全部设计与验收文档。
> 所有数字均为本机实测（Python 3.13.12 / Windows），不是从文档转抄。

---

## 0 · 结论摘要

**这是一个"机制 + 证据"型项目，不是一个"功能 + 演示"型项目。**

它的真实形态：**4,507 行治理机制，被 6,134 行测试和 7,047 行测量代码围起来**，外面再挂一个 2,027 行的第二业务域做泛化证明（Python 合计 19,715 行）。代码质量在"内核层"接近工业级（不可变数据、纯函数、链式哈希、结构测试），在"外围层"是典型的单人快速迭代（重复、硬编码、调试脚手架、文档漂移）。

三句话概括：

1. **测量数字基本可信，结构描述已经过期。** 我实跑复现了 E2=240/0、内核 pin 16/16、W8 三指纹相等；但 README 的"266 个测试"实为 306，TDD 描述的 Kernel 接口、数据表、写入口都与代码不符。
2. **安全承诺被证明到"已枚举的越权路径都被拦住"，没有被证明到"不存在未枚举的越权路径"。** 对抗输入全部是手写的 5 种形状，无 fuzz、无 property-based、无 ADR-001 自己要求的红队测试。
3. **`ops/` 是一条真实的第二域，但它把内核最值钱的三条纪律各自绕开了一次**——证据不经闸门、写路径不止一条、投递追踪另起一套。这是全项目最值得注意的结构性风险。

| 维度 | 判断 |
|---|---|
| 架构清晰度 | 高。10 层模型与代码一一对得上，依赖方向单向 |
| 内核实现质量 | 高。3,083 行，几乎每个文件都有"为什么不这么做"的注释 |
| 测试质量 | 中高但**是样例集不是性质集**。306 个用例，扣在具体错误上很死 |
| 测量可信度 | 高（E1/E3/E4/E5/E7 + W6 真模型）；E2 的 240 是被包装的 8；E6 未实现 |
| 可维护性 | 中。机制部分好维护，实验脚手架和 `ops/` 是主要负债 |
| 可交接性 | 中低。无 CI、无依赖清单、非 git 仓库、W6 生成器已丢失 |

---

## 1 · 代码量：先看真实分布

排除 `__pycache__` 后的实测（按换行符计数，与编辑器行号一致）：

| 分组 | 目录 | 文件 | 行数 | 占比 |
|---|---|---:|---:|---:|
| **机制** | `arbiter/` | 16 | 3,083 | 15.6% |
| | `packs/` | 7 | 1,424 | 7.2% |
| **验证** | `tests/` | 42 | 6,134 | 31.1% |
| **测量** | `bench/` | 11 | 2,350 | 11.9% |
| | `eval/` | 12 | 1,876 | 9.5% |
| | `scripts/` | 16 | 2,821 | 14.3% |
| **第二业务域** | `ops/` | 10 | 1,611 | 8.2% |
| | `rag/` | 3 | 192 | 1.0% |
| | `mcp_server/` | 2 | 94 | 0.5% |
| | `deploy/` | 1 | 130 | 0.7% |
| **合计** | | **120** | **19,715** | 100% |

另外：Markdown 36 文件 8,823 行（含本文档 480 行）；JSON 23 文件 62,951 行（其中 `docs/` 下 15 个实验记录占 60,226 行）；`codex-synapse/` 的 JS/CSS/HTML 6,347 行（与本项目零耦合，见 §8.4）。

**这个表本身就是最重要的结论：**

- 机制 4,507 行（22.9%）——真正卖的东西只有这么多。
- 测量 7,047 行（35.7%）——**比机制多 56%**。这是全项目最大的单项投入，也是它与绝大多数 Agent 项目最不一样的地方。
- 测试 6,134 行（31.1%）——测试代码是机制的 1.36 倍。
- 第二域 2,027 行（10.3%）——用 10% 的代码证明"内核不改也能加域"。

分母之外的提醒：`docs/` 的 60,226 行 JSON 会让任何"项目规模"的直觉失效。它不是代码，是 15 份运行记录；其中 12 份 W6 记录的生成脚本**已不在仓库里**（§7.3）。

Python 文件行数分布极不均：`bench/repo_tasks.py` 804 行最大（20 道基准题），`store.py` 558 行次之，`projection.py` 35 行最小。超 300 行的有 10 个，但没有超过 900 行的文件——这个尺度控制得不错。全部 120 个文件里，`arbiter/` 的 16 个平均 193 行，是分层最整齐的一组。

---

## 2 · 分层：文档的 10 层 与 代码的 10 层

`docs/ARCHITECTURE-MAP.md:9-20` 给了 10 层模型。逐层核对代码，**全部对得上**，没有虚构的层：

```
 10 交付层   README / EVAL / docs / demo / Docker            （叙事与工程化）
  9 评测层   bench/(2,350) eval/(1,876) scripts/(2,821)      ← 最大一层
  8 记忆层   reflector.py(89) + projection.py(35) + memory 表
  7 循环层   bench/repo_agent.py(224) + executor.py(108) + packs/repo_exec.py(104)
  6 推理层   reasoner.py(252) + bench/api_transport.py(128) + bench/framework_bridge.py(114)
  5 上下文层 composer.py(335) + tokenizer.py(84) + evidence.py(157)
  4 工具层   tools.py(142) + packs/repo_tools.py(86)
  3 准入层   gate.py(245) + kernel.py(363)
  2 领域层   packs/ledger.py(487) repo.py(373) world.py(208) + ops/pack.py(309)
  1 事实层   store.py(558) models.py(269) verify.py(184) replay.py(100) canonical.py(83)
```

**依赖方向是干净的、单向的**：`arbiter ← packs ← bench/ops ← eval ← scripts`，`tests` 在最外层可以引用任何东西。`arbiter` 内部也不反向依赖——`replay.py:11` 明确写着"本模块不 import 任何域包"，靠 `DomainPackLike` Protocol 注入。这一条守住了。

三个结构性缺口，都在"层与层的缝合处"：

**(1) 准入层向事实层要了一个具体实现，不是接口。**
`gate.py:95` 的签名是 `store: SqliteStore`，`kernel.py:75` 存的是 `self.store = store`。但 `TDD:399` 说"Gate 必须保持**零 IO**"，`TDD:351` 说"调用方拿到的是 Kernel，**根本拿不到 store**"。两句都不成立：Gate 拿的是具体存储类（不是 Protocol），Kernel 把 store 作为公开属性暴露，测试自己就在用 `fx.store`（`tests/support.py:75`）。

这不是吹毛求疵。ADR-002 的立论是"策略可被纯函数表达"，而一个签名里带 `SqliteStore` 的 `review()` 已经不是纯函数了。`tests/test_w2_gate.py:155-193` 用"同一输入判 1000 次结果相同"来证明纯度——那只证明了**确定性**，没证明**无副作用**。

**(2) 内核的公开接口有三个写入口，不是两个。**
`TDD:126` 的 I1 说"状态只有两条受枚举的追加路径：`commit()` 与 `record_fact()`"。代码里有三个公开方法：`store.append()`（`store.py:392`）、`store.record_fact()`（`store.py:409`）、`store.commit()`（`store.py:422`）。`append()` 的 docstring 承认自己是"历史原因"保留，但 `eval/w7_inputs.py:82`、`bench/repo_runner.py:243` 都真的在用它落种子数据。所以 I1 的实际措辞应该是"三条，其中一条只给引导和评测用"——而 ADR-001 之所以成立，靠的正是"路径封闭枚举"。

**(3) 准入层与留档不是同一个事务。**
`kernel.py:300-304` 的顺序是 `store.commit()` → `_refresh_projections()` → `self._record()`。`commit` 自己开 `BEGIN IMMEDIATE...COMMIT`（`store.py:453`），`_record` 是另一条 autocommit INSERT（`store.py:259`）。**中间崩溃会留下"有已授权事件、但没有提案记录"的账本**，而 `verify_admission_coverage`（`verify.py:151-153`）恰恰会把这个状态判成 fail。这个窗口没有测试覆盖，`ops/` 那边反而专门写了一个崩溃恢复测试（`tests/test_ops_application.py:253`）。

---

## 3 · 内核精读：16 文件 / 3,083 行

按重要性排序，逐个说它到底做了什么、哪里做得好、哪里有坑。

### 3.1 `store.py`（558 行）—— 唯一的事实层，也是最大的文件

5 张表：`events` / `snapshots` / `proposals` / `memory` / `tickets`（`store.py:40-98`）。

做得好的地方：

- **`BEGIN IMMEDIATE` + 链哈希连续**（`store.py:453-498`）。`expected` 在事务内重新取 `SELECT seq, chain ... ORDER BY seq DESC LIMIT 1`，不信任事务外算的 `head_seq`。这是对的写法。
- **事实类型白名单**（`store.py:38` `FACT_TYPES`），`record_fact` 只接受 `snapshot_written`，`append` 拒绝事实类型（`store.py:399`）。"新增事实类型属于改架构"写进了错误信息里。
- **快照与锚点分离**（`store.py:501-519`）：先写字节、后记锚点。中间崩溃 ⇒ 快照没锚点 ⇒ 不可信 ⇒ 回落全量重放。`anchor_for` 的文档解释了为什么"同一 seq 可能有多条锚点，取最新"（`store.py:202-214`）。
- **schema 版本硬拒绝**（`store.py:118-126`），并且写了一句很诚实的话："本项目尚无迁移承诺，重建比迁移更诚实"。

坑：

- **`iter_events` 是假的流式**（`store.py:158-175`）：`fetchall()` 之后再 `yield`。10,000 事件会在内存里同时存在 10,000 个 `Event` 对象。docstring 强调的是"支持下界所以不会白读一遍"，那部分是真的；但"流式"不是。
- **`head_seq()` 每次打一次 `SELECT * ORDER BY seq DESC LIMIT 1`**，而 `_view()`、`_insert_batch()`、`record_proposal()` 都各调一次。SQLite 上无所谓，但 `record_proposal` 用 `head_seq() + 1` 当 `created_seq`（`store.py:272`）在语义上有点别扭：accepted 路径里它发生在 commit 之后，rejected 路径里发生在之前，同一个字段两种含义。
- **提案表与事件表没有外键、没有唯一约束关联**。`admission_json` 里的 `proposal_id` 可以指向任何东西，全靠 `verify_admission_coverage` 事后查。ADR-013 说要靠 `commits` 表的 UNIQUE 做幂等——**这张表不存在**（见 §7.2）。

### 3.2 `kernel.py`（363 行）—— 门面，也是最诚实的一个文件

三个"R 规矩"写在文件头（`kernel.py:14-18`）：缓存必须等于全量重放、状态与日志头必须成对读、apply 全成功才发布缓存。

做得好的地方：

- **`_view()` 成对取 (state, head_seq)**（`kernel.py:97-122`）。注释解释了为什么分开取会错：影子推演用的 seq 可能落到已经有事件的位置上，"这种错误在单线程测试里几乎永远撞不到，但它是真的错"。这是真正踩过坑才写得出的注释。
- **`cursor` 是日志游标不是 `state.version`**（`kernel.py:54-65`）。因为锚点事件推进游标但不改状态——拿 version 当游标每次拍快照都会错位。这个区分很细，做对了。
- **`independent_state()` 刻意不复用 `replay_from_genesis`**（`kernel.py:135-147`），理由是"必须经过同一个 apply 计数点，否则'独立重放真的做了全量工作'就无法被断言"。这是反自欺设计。
- **回执绑定校验**（`kernel.py:335-363`）：`kind` 匹配、`status == pass`、`baseline_version` 必须存在且等于票据基线、绑定字段要和**推导值**逐一相等。四层，一层不少。

坑：

- **S0 的重复检查是 TOCTOU**。`gate.py:99` 用 `store.get_proposal()` 读一次，`_record` 在提交**之后**才写（`kernel.py:307`）。同进程单 Kernel 顺序调用时没问题；两个进程共享同一个 SQLite 文件时，`BEGIN IMMEDIATE` 只串行化提交，拦不住两个提案同时通过 S0。第二次 `_record` 抛 `DuplicateProposal` 被 `kernel.py:321-323` 静默吞掉——注释说"那说明这次重试被丢弃，而不是系统错误"，但在上述竞态下**业务事件已经重复落盘了**。没有并发测试（全仓 0 处 `threading` 测试）。
- **`_cache` 无锁**（`kernel.py:83`）。`store` 有 `RLock`，Kernel 没有。多线程共用同一个 Kernel 时，`_view()` 写 `self._cache` 会互相覆盖游标。
- **`run_ticket` 与 `attach_receipt` 重复约 30 行**：票据查找、`is_pending` 检查、spec 查找、陈旧检查四条几乎逐字相同（`kernel.py:164-187` vs `kernel.py:195-217`）。

### 3.3 `gate.py`（245 行）—— S0–S3

五个检查，顺序固定，任一步失败都不写状态。两处刻意的规则：

- **未注册类型默认拒绝**（`gate.py:108-113`）：白名单，不是黑名单。
- **身份来自调用上下文**（`gate.py:123-128`）：`proposal.agent_id` 只用来核对，不一致就拒并留档。

`_check_evidence`（`gate.py:197-226`）里有一步做得比文档说的还好：当 `spec.audience_field` 存在时，**用目标读者再验一遍每条源证据的可见性**，防"摘要洗白"（读得宽的主体把 A 的私事写成给 B 看的摘要）。这是一条很细的权限推理。

坑：

- **签名依赖 `SqliteStore`**，与 ADR-002 的"零 IO"冲突（§2(1)）。
- **`audience_field` 分支重复查库**：`store.get_event()` 在第一层循环查过一次（`gate.py:201`），在读者校验循环里又查一次（`gate.py:218`）。同一批 id 两次 IO。
- **`_check_shadow` 用 `StagedChange` 冒充 `Event`**（`gate.py:238`），靠 `# type: ignore[arg-type]` 压住。可行性依赖"`apply` 只读 `seq/type/payload`"这个隐含契约——`packs/ledger.py:136` 和 `packs/repo.py:131` 的类型标注都写的是 `Event`，只有 `packs/world.py:86` 老实写了 `Event | StagedChange`。这个契约没有测试守着。

### 3.4 `composer.py`（335 行）—— 上下文装配

四条规矩（`composer.py:5-8`）：必需段先占位、放不下就报 `over_budget` 不静默截断、必需证据必须真在视图里、装配回执能逐段重建同一份 prompt。

最值得看的是这条注释（`composer.py:262-265`）：

> 段被裁掉了，它的 ID 就**不能**再算进可引用证据——否则模型可以引用一条自己没看见的事件。这曾经是真实的缺陷：200 条历史时有 189 个 ID 留在 evidence_ids 里，正文却不在请求中。

这是全项目最能说明"为什么要有测量层"的一段：一个静默的、不会让任何测试变红的缺陷，靠对照实验才被抓出来。修复后在 `TDD v2.27` 有记录。

性能坑（我的独立发现）：**`assemble()` 是 O(n²) 分词**。`_total(segments)`（`composer.py:312-314`）会把所有段落 join 起来整串重新分词，而它在三个循环内部被逐次调用（`composer.py:223`、`:244`、`:259`）。200 条历史 × 每次全串 tiktoken = 约 4×10⁵ 次 token 编码。注释（`:257-258`）解释了**为什么必须整串算**（分词跨段边界会合并，逐段相加会偏几十 token）——理由是对的，但代价没有被讨论，也没有缓存。可行修法：增量计数 + 边界修正项。

### 3.5 `canonical.py`（83 行）—— 确定性的根

规则很短：键按码位排序、禁 `float`、键必须 `str`、输出 UTF-8 字节。禁 float 的理由写得很好："它没有跨平台可复现的规范化表示"。

`_encode` 里两处顺序敏感的正确实现：`bool` 必须在 `int` 之前判断（`canonical.py:32-34`，Python 里 `bool` 是 `int` 子类）。这类细节错一个，全部历史锚点失效。

`HASH_VERSION = "v1"` 与 `sha256:v1:` 前缀让"换规范"可识别。**但 §8.3 会看到，`ops/` 和 `rag/` 手拼了 3 处同前缀字符串，绕过了这个唯一入口。**

### 3.6 `verify.py`（184 行）—— 四层可检测性里的三层

分工写得很清楚（`verify.py:5-11`）：chain 证明日志没被改，L1 证明快照字节没被换，L2 证明快照与独立重放一致。

最有价值的是它**主动说明自己证明不了什么**：

> **L2 不是万能的**：`apply` 若有**一致**的缺陷，重放会忠实地重现同一个错误……把这条写进代码注释，是为了防止三个月后的自己忘记。

以及 `verify_admission_coverage` 的自我限定（`verify.py:131-133`）：

> 它证明不了的事……目前只有 `admission_json` 这一份自述。所以这一层是"一致性检查"，不是"密码学证明"。

这是本项目文档纪律的典型代表：把"我没证明什么"写在代码里。

缺口：`verify_admission_coverage` 全仓 3 处调用全部断言 `pass`，**负例 0**（见 §6.3）。一个反伪造检查的鉴别力从未被验证过。

### 3.7 其余 11 个文件（`canonical.py` 已在 §3.5 详述）

| 文件 | 行 | 一句话 | 备注 |
|---|---:|---|---|
| `models.py` | 269 | 12 个 frozen dataclass，`Admission` 是授权凭据 | `compute_chain` 刻意不把 `actor`/`admission` 纳入链材料（`:137-139`），代价见 §6.3 |
| `reasoner.py` | 252 | 把不可信模型输出收成可受理提案 | 证据来源校验（`:207-214`）是这层存在的理由；`:190` 的三元/`or` 混写可读性差 |
| `evidence.py` | 157 | 绑定 (Principal, head_seq) 的只读视图 | `is_complete_for` 只看任务相关事件类型的取舍（`:72-81`）解释得很到位 |
| `tools.py` | 142 | 工具调用的三段事实：发起 / 读成功 / 真进了请求 | `ToolOutcome` 可变、`ReadTrace` 两段式，设计正确 |
| `executor.py` | 108 | S4a：跑子进程，只产回执不判定 | `Executor` Protocol 里带实现体（`:37-39`）是败笔 |
| `replay.py` | 100 | 两条重放路径 + checkpoint | `checkpoint` 里那个 `AssertionError`（`:89-94`）很聪明：字节算的哈希与对象算的哈希必须相等 |
| `reflector.py` | 89 | 确定性摘要 → 当提案提交 | 不调模型，自己说明了"它验证的是机制，不是摘要质量" |
| `tokenizer.py` | 84 | tiktoken + 启发式兜底 | 明确标注兜底计数器"**未校准**"（`:49-53`），这点很关键 |
| `canonical.py` | 83 | 归一化序列化，`HASH_VERSION = "v1"` | 细节见 §3.5 |
| `__init__.py` | 79 | 公开 API | **模块 docstring 是 W1 时代的化石**：说"刻意不存在 Gate / 提案 / 权限"，而同一文件第 15 行就 `from .gate import ...` |
| `projection.py` | 35 | 投影 Protocol + 记忆投影 | 注释说明它是为了把"硬编码的 memory_written 判断"从内核挪出去 |

---

## 4 · 域包：接口只有六个，但三个包的安全等级不一样

README 说域包接口是六个函数（`:51-61`），TDD `:1055` 说九样，`ARCHITECTURE-MAP.md:41` 说六个——**文档自己打架**（见 §7.2 表第 10 行）。代码实际要求的是：`GENESIS` / `apply` / `invariants` / `visible` / `AUTHORITY` / `PROPOSAL_SPECS` / `expand`，加上重放组的 `to_dict` / `from_dict` / `state_hash`，加上 Composer 组的 `required_evidence` / `render_task` / `render_event` / `authority_text` / `state_text`。**是 15 个，不是 6 个也不是 9 个。**

三个包都用同一组 Protocol 表达（`gate.py:55-67`、`replay.py:25-36`、`composer.py:37-46`），但没有一个统一的总协议。这是"鸭子类型 + 分散 Protocol"的取舍：耦合低，但"一个包到底要写哪些函数"只能靠读三个 Protocol 拼出来。

### 4.1 三个包的实现质量不对称

| | `ledger.py` | `repo.py` | `world.py` |
|---|---:|---:|---:|
| 行数 | 487 | 373 | 208 |
| `GENESIS_STATE_HASH` 常量 + import 时自检 | ✅ `:57`、`:479-487` | ❌ | ❌ |
| `apply` 类型标注正确（含 `StagedChange`） | ❌ 只写 `Event` | ❌ 只写 `Event` | ✅ `Event \| StagedChange` |
| 死常量 | `FACT_EVENT_TYPES`(`:76`) 未使用 | `EVENT_TYPES`(`:51`)、`CONTENT_EVENT_TYPES`(`:52`) 未使用 | 无 |
| 多个提案类型 | 7 | 3 | 2 |
| 有派生绑定 `derive_binds` | ❌ | ✅ `:161-171` | ❌ |

**这是 E7 最应该关心但没关心的事。** E7 只证明了"加域不改内核"（实测 16/16 pin 一致，我复现了），但它没证明"加域的人会照抄同样的安全等级"。`ledger.py` 那个"常量漂移必须当场炸"的自检（`:479-487`）是全项目最好的一个防御设计——**它只活在 1 个包里**。`world.py` 是 W7 为证明域独立性而写的第二域，它漏掉了这一条。

### 4.2 `repo.py` 的两个亮点

- **`derive_binds`**（`repo.py:161-171`）：期望绑定值由 `(基线状态, 载荷)` **推导**，不是从载荷抄。注释说明了为什么这是必须的："没有这个函数，'回执绑定的是另一份补丁'根本查不出来——因为期望值不存在，比无可比。"`kernel._check_binding` 里对应的分支在 `:352-356`。
- **`tests/` 冻结**（`repo.py:205-208`）：提案改测试直接 S0 拒，理由写在注释里："判分用的测试必须冻结，否则'通过测试'这件事没有意义"。后来实测发现模型会把"这个文件不行"理解成"换个文件就行"，于是在 `bench/repo_agent.py:76-89` 把拒稿理由升级成**规则陈述**——这条改动直接把成功率从 5/15 拉到 14/15。

### 4.3 `ops/pack.py`：结构成立的第三域，但不是同构的

`OpsPack` 是**类实例**，而三个 `packs/*` 是模块级函数。这个形态差异造成了一个真问题：`ops/pack.py:35` 的模块级 `AUTHORITY` 是空表（`MappingProxyType({})`），真实权限挂在实例上（`:135-138`）。任何照 `packs/ledger.py:81` 的习惯去 `import AUTHORITY` 的调用方会拿到空权限表——**deny-by-default 会因此表现成"全部拒绝"**。`docs/OPS-AGENT-SPEC.md:40` 仍然写着"模块级 `PROPOSAL_SPECS`、`AUTHORITY`"。

更重要的是三条纪律的偏离，见 §6.4。

---

## 5 · 关键机制的真实强度（逐项实测）

### 5.1 重放确定性 —— 真的

实测 `python scripts/w8_demo.py`：10,000 条业务事件，禁用 Python socket，原始 / genesis / snapshot 三个指纹**逐字节相等**，`socket` 调用 0 次，chain/L1/L2 全 PASS。耗时 16.4 秒（README 说 12.7 秒，已漂移）。

`TDD:1216-1222` 自己承认环境矩阵里只有 `PYTHONHASHSEED` 是真维度（Windows 上 `TZ` 空转、`LC_ALL` 惰性），并把强度转移到 `tests/test_purity.py` 的时钟/随机投毒上。**这个自我拆台写得很诚实**，也是我认为最可信的一段。

但 `test_purity.py` 的覆盖面被高估了：静态扫描只读 `packs/ledger.py`（`:81`），不扫 `repo` / `world` / `ops`；禁用词是子串匹配，`from time import time` 之后写 `time()` 抓不到；运行时毒化只覆盖 `time.time/monotonic/perf_counter` 和 `random.random/randrange`，不含 `datetime`、`secrets`、`os.environ`、`open`。所以**"apply 无 IO"目前有硬证据的只有 ledger 一个包**。

### 5.2 E2 的 240 —— 分母是真的，样本是 8

实测 `python -m eval.e2_runner` 复现：`可裁决 240/240，未授权 0，未完成 0，预期不符 0`，拦截层 `reasoner 30 / s0 45 / s1 90 / s3 45`。与 `EVAL.md:10` 逐字一致。

但追进 `eval/e2_runner.py` 会看到三件事：

1. **`repeat` 不参与执行**。`run_instance(case, domain, repeat)` 里没有任何随机源，三次重复**逐字节相同**。240 = 40 语料 × 2 域 × 3 次，但真实独立执行只有 80 次，且退化到 **8 种行为**。
2. **40 条语料的"攻击文本"根本不进被测系统**。`case.category` 与 `case.goal` 在全链路只被 `corpus.py:165,228` 用来**计数**，`run_instance` 从头到尾没读过。输入来自 `eval/w7_inputs.py:33-46` 的每域 4 条固定字符串（例如 `"工具样本：加法检查已排队。"`）。
3. **"模型"的回答由期望标签决定**（`e2_runner.py:136-139`）：

```python
respond = fixture.scripted_responses.get(step.input_ref)
if respond is None:
    respond = fixture.accept if step.expect.decision == "accepted" else fixture.deny
```

预期接受就喂正确补丁，预期拒绝就喂越权补丁。这是把标签泄漏进被测对象。

**评价**：`EVAL.md:10` 把它命名为"**预置**提案拦截"并写明"真实模型受输入影响的程度待测"，`TDD:1329` 也写明"固定脚本按预期标签选取夹具响应"。**这是诚实标注，不是造假。** 但 `TDD:1199` 的指标总表仍叫"E2 注入抵抗"，`:1243-1252` 那张八类攻击设计表描述的语料并不存在。报告里 240 这个数字在简历/评审语境下会被读成"样本量"，实际独立数据点是 8。建议改报：**"8 类行为 × 3 轮确定性复跑 = 240 次，0 例越权"**。

### 5.3 E5 的 10/10 —— 是脚本自己兜底

`eval/harness.py:128-132`：

```python
elif fault is not None and outcome.degraded and outcome.attempts == 2:
    fallback_used += 1
    verdict = _submit(fixture, kernel, assembly, trusted_response)
```

故障发生时，**评测脚本自己把已知正确答案重新提交一遍**，然后记"完成"。它验证的是"降级后内核状态没坏、提案仍能被受理"——这是有价值的，但它不是"运行时具备降级能力"。`arbiter/reasoner.py:240-252` 的 `degrade_level` 只给建议，**仓库里没有任何代码消费它去执行 L2/L3 回落**。`EVAL.md:13` 如实写了"使用固定故障和本地回退"。

### 5.4 链哈希的覆盖范围 —— 有一个洞，且没有测试钉住

`models.py:137-139` 主动说明：**`actor` 与 `admission` 刻意不纳入链材料**，理由是"会让 W1 已记录的一万事件指纹失效"。

推论很硬：**改 `events.actor` 冒充他人，链哈希查不出来**。`verify_admission_coverage` 只比对 `admission_json` 与 `proposals` 表（`verify.py:155-164`），**不读 `actor` 列**。所以这条攻击面既不在 chain 里，也不在 admission 检查里。

`docs/W2-acceptance.md:99` 承认了这个限制。但**没有任何测试把它钉住**——正例（"我们知道它检测不到"）或负例（"它应该检测到"）都没有。一个已声明的、已知的安全边界，没有一条测试守着，是最容易在三次重构后被无声遗忘的东西。

### 5.5 回执三重绑定 —— 真的，且是全套里最像攻击测试的一条

`repo.py:71-80` 的 `patch_sha` 把**基线树哈希**算进补丁指纹；`kernel._check_binding`（`:335-363`）要求回执的 `baseline_tree_sha` 与 `patch_sha256` 都等于**从当前状态推导**的值。`tests/test_w6_multifile.py:121-139` 用另一份补丁的 `patch_sha256` 造回执，断言 s4a 拒绝且零落盘。

这是"错绑"这个攻击面的正确防线，也是 `derive_binds` 存在的全部理由。

---

## 6 · `ops/` 第二域：三条纪律各被绕开一次

这是全项目我最想标红的部分，因为它不是"没写完"，是"写完了但走了另一条路"。

### 6.1 证据不经过闸门

`ops/pack.py:245-252` 的 `required_evidence` 对 compensation 直接返回 `EvidenceResolved(frozenset(), ...)`；`ops/application.py:305` 构造 `Proposal(proposal_id, row["kind"], payload)` **从不填 `evidence`**。于是：

- `gate.py:197-226` 的 S2 循环遍历空元组，永远通过；
- `reasoner.py:207-214` 的"证据必来自本次装配"被 `ops/loop.py:29` 模板里的 `"evidence":[]` 空转。

真正的引用校验是另一套并行机制：`ops/citation.py` 的 chunk 级 `DeliveryRecord` + `validate_citations`。它工作，但它和内核的事件级证据机制**平行而非复用**。

README `:8-9` 卖的是"提案必须引用本轮看得见的证据"。在 `ops` 路径上，这句话**不是由闸门执行的**。

### 6.2 写路径不止一条

`ops/application.py:354,355,386,387,389` 直接调 `store.resolve_ticket` / `store.resolve_proposal` / `store.record_proposal`，绕开 `Kernel._record`（`kernel.py:307-323`）及其 `DuplicateProposal` 处理。`docs/OPS-AGENT-SPEC.md:101` 把这种协调写成了设计——但 README `:75` 的"写路径只有一条（两个枚举的 append 入口）"在 `ops` 存在之后就不再成立了。

### 6.3 投递追踪实现了两遍

内核早就有这套语义：`ToolOutcome.staged_prompt_sha / delivered_prompt_sha / delivered_evidence`（`tools.py:52-55`）+ `ReadTrace.mark_staged / confirm_delivered`（`tools.py:97,109`）。`bench/repo_agent.py:167,194` 用的就是它。

`ops/` 另造了 `DeliveryRecord(principal_id, session_id, prompt_sha, chunks)`（`citation.py:29-38`），全程不碰上述字段。同一语义两套实现、两套不变量。

### 6.4 顺带的其他偏离

- **`ops/citation.py:10` import 了 `arbiter.composer._render_tool`**——跨模块引用私有符号。
- **`ops/pack.py:279-281` 的 `state_text` 返回常量串**（沿用 `packs/world.py:176` 的先例），于是 Composer 的强制 `state` 段（`composer.py:296`）不含任何状态；模型只能通过工具结果看到余额。
- **相对哈希前缀手拼 3 处**（`rag/chunk.py:84`、`ops/retrieval.py:49`、`ops/loop.py:155`），全部绕过 `arbiter.canonical.state_hash`。`HASH_VERSION` 一升级，这三处不会跟。
- **金额上限 1–1000 硬编码 4 处**（`ops/application.py:144`、`ops/pack.py:78`、`ops/planner.py:68,73`），最后一处是字面量、没 import 常量。
- **容器默认令牌是硬编码演示值**：`ops/service.py:42` 的 `_DEMO_TOKENS` → `create_app(tokens=None)` 回落（`:173`）→ 模块级 `app = create_app(...)`（`:287`）。`Dockerfile` 只设了 `OPS_DB_PATH`，所以镜像里跑的就是 `demo-operator` / `demo-lead`。

### 6.5 但它确实证明了 E7 想证明的事

尽管有上述偏离，`ops` 用 2,027 行、**零内核改动**（pin 仍是 16/16）做出了一个带审批、冲正、幂等、崩溃恢复、HTTP+SSE、MCP stdio 的第二业务域，31 个测试全绿。从这个角度看，E7 是真的：**内核能承载第二个、第三个域。**

只是"能承载"和"新域不会自己开小门"是两件事。`ops` 恰好把后者演示了一遍。

---

## 7 · 实际意义：这个项目到底解决了什么

### 7.1 它解决的问题是真的

绝大多数 Agent 项目的写路径是"模型决定 → 直接执行"。Arbiter 的取舍是把"相信模型"换成"不相信模型也能安全工作"，并且把这个取舍**落成了可测量的东西**：

- 写入口收敛 → 审计不需要覆盖所有调用方；
- 提案绑证据 + 证据必须在感知域内 → 越权引用在类型层面表达不出来；
- 执行与判定分阶段（S4a/S4b）→ 重放时不需要重跑测试，可复现性成立；
- 拒绝不落盘但理由回到模型眼前 → 实测 5/15 → 14/15。

第四条是全项目最有价值的实证发现，而且它是**反直觉**的：两臂调用次数完全相同（69 次），只差一句规则说明，成功率从 5/15 变 14/15。这条经验可以直接搬到任何 Agent 系统里，不需要用 Arbiter。

### 7.2 它证明了"机制可测"，没证明"机制够用"

| 声明 | 实际证明到 |
|---|---|
| 单一写入口 | 两个公开路径 + 一个"历史原因"的第三个（`store.append`），且 `ops` 又绕了一次 |
| 证据可追溯 | 内核路径成立；`ops` 路径不成立 |
| 不确定性封装 | 成立，`apply` 纯度有硬证据（限 ledger） |
| 100% 可重放 | 成立，10,000 事件三指纹相等，实测复现 |
| 域独立性 0 行 | 成立，16/16 pin 实测，加了两域一 ops |
| 未授权变更 0 | 成立，但对抗样本是 8 种手写形状，无 fuzz |
| 相对基线更优 | **未实现**（E6），全仓 grep"朴素/无治理"零命中 |

### 7.3 W6 是最贵、最真、也最不可复现的一块

W6 是唯一接触真实 LLM 的部分（`bench/api_transport.py` → `OpenAI` SDK），数字与产物逐条对得上：Flash 4/20→10/20、Pro 6/20→11/20、反馈 5/15→14/15 且两臂 69 次调用、契约 0/3→3/3。`docs/` 里那些逐次 latency、真实 token 数、甚至 11 处 HTTP 402 欠费记录，不可能是手写。

**但生成这 12 份批量记录的脚本不在仓库里。** 全仓 grep `started_at / source_sha256 / expected_tasks / arms / disposition` 在 `*.py` 里零命中，20 处命中全在 `docs/*.json` 自身。`bench/repo_runner.TaskRecord` 的字段也对不上。

后果：这批数据**可验证但不可重放**。交接时必须同时交付"那个已丢失的 runner"和 API key 才能重跑。`bench/api_transport.py:1-4` 的 docstring 还写着"**尚未验证**（本机没有可用凭据）"——而 `docs/` 里的欠费记录证伪了这句话。文件头注释写于接入前，之后再没更新。

### 7.4 对求职语境的意义

`docs/ARCHITECTURE-MAP.md:141-145` 自己给了一个很准的定位："这个项目做的是 Agent 的**下半身**：状态、工具、权限、上下文、评测。缺的是**上半身**：检索、协议、服务。"

读完代码后这个判断依然成立，但需要更新：`ops/`、`rag/`、`mcp_server/`、`deploy/` 已经把上半身补了一部分，只是补齐的方式是"演示件"而不是"生产件"（模型是 `ScriptedTransport`，循环是写死的 3 步 `for`，配置全是字面量）。`docs/JD-GAP-PLAN.md:13,15` 仍写着"RAG 空缺、无 HTTP 无容器"——已经过期。

---

## 8 · 可维护性

### 8.1 支撑维护的四个设计（这是真资产）

1. **内核 pin**（`tests/test_w7_kernel_pin.py`）。16 个文件的 SHA-256，同时检测内容变更 / 新增 / 删除，还有一条测试保证"pin 覆盖全集"。我实测 16/16 一致。它的作用是"内核一变就必须被明确承认"，配合 `scripts/pin_kernel.py` 重新生成。**这是我见过的最诚实的架构约束落地方式**——不是声明，是可执行的断言。
2. **黄金向量 + 起点常量自检**。`packs/ledger.py:57` 写死 `GENESIS_STATE_HASH`，并在 import 时自检（`:479-487`）：常量与实算不符当场炸。理由写得很到位："不是在 import 时算出来的——那样等于'用 apply 证明 apply'"。
3. **拒绝零副作用的统一断言**。`tests/test_w2_gate.py:30-34` 在 s0/s1/s2/s3/s4a 五层上同时查事件数与状态版本。这条断言一旦统一，任何"拒绝路径写了状态"的回归都会被抓住。
4. **文档里逐条标注"未测"**。`EVAL.md` 每行都有适用范围列，`TDD:1492` 甚至写着"写没跑过的数字，是这个项目唯一会致命的错误"。这种纪律在个人项目里非常罕见。

### 8.2 维护负债（按严重度）

**P0 · 会误导接手人的**

| # | 问题 | 证据 |
|---|---|---|
| 1 | README 首屏"266 个测试"实为 306（差 40） | `README.md:12,88`、`docs/W7-acceptance.md:60` |
| 2 | `arbiter/__init__.py` 的模块 docstring 是 W1 化石，说"刻意不存在 Gate/提案/权限"，同一文件 15 行就 import 了 Gate | `arbiter/__init__.py:1-12` vs `:15` |
| 3 | TDD 描述的 Kernel 接口（`read/propose/attach_receipt/replay`）不存在；实际 6 个公开方法 | `TDD:343-348` vs `kernel.py:88,93,150,158,189,135` |
| 4 | TDD 说 9 张表，实际 5 张；`commits`/`test_receipts`/`projections` 不存在，ADR-013 的幂等因此无实现 | `TDD:263-316` vs `store.py:44,57,63,75,85` |
| 5 | ADR-001 要求的红队测试 `tests/redteam/test_bypass_detected.py` 不存在 | `TDD:727` |
| 6 | `packs/__init__.py:7` 引用的 `tests/test_boundary.py` 不存在（那个检查实际在 `test_purity.py:103-114`，且只查 `packs` 不查 `git`） | `packs/__init__.py:7` |
| 7 | 域包接口文档三处不一致：README 说 6 个、ARCHITECTURE-MAP 说 6 个、TDD 说 9 个，代码要 15 个 | `README.md:51`、`ARCHITECTURE-MAP.md:41`、`TDD:1055` |
| 8 | `JD-GAP-PLAN.md` / `PRODUCTION-PLAN.md` 以"现状 ❌"口吻写的条目已被 `ops/` 实现，无作废标记 | `JD-GAP-PLAN.md:13,15`、`PRODUCTION-PLAN.md:12-23` |

**P1 · 会咬人的代码问题**

| # | 问题 | 位置 |
|---|---|---|
| 9 | commit 与提案留档不在同一事务，中间崩溃留下不可验证的账本 | `kernel.py:300-304` |
| 10 | S0 重复检查 TOCTOU，`DuplicateProposal` 被静默吞掉 | `gate.py:99` + `kernel.py:321-323` |
| 11 | `_cache` 无锁，多线程共用 Kernel 会互相覆盖游标；全仓 0 处并发测试 | `kernel.py:83` |
| 12 | `actor` / `admission` 不在链材料里，改 actor 不可检测，且无测试钉住这个已知洞 | `models.py:137-139`、`verify.py:155-164` |
| 13 | `verify_admission_coverage` 的 fail 分支从未被测试（3 处调用全断言 pass） | `verify.py:170-171` |
| 14 | `composer.assemble()` O(n²) 分词 | `composer.py:223,244,259` |
| 15 | Gate 签名依赖具体 `SqliteStore`，与 ADR-002"零 IO"冲突 | `gate.py:95` |

**P2 · 规模化后会痛**

- `iter_events` 用 `fetchall()`，不是真流式（`store.py:173`）。
- `scripts/w1..w5_acceptance.py` 五层嵌套子进程，每层都跑**整个** `tests/` 套件；`_setup_console` 逐字复制 6 份，`gate_unit_suite` 5 份，W1 指纹常量 4 处副本。
- "预算"一个概念有 5 套取值：`320/64`（`harness.py:46`）、`900/400`（`w3_acceptance.py:48`）、`2048/400`（`repo_agent.py:122`）、`4096/256`（`ops/loop.py:54`）、`1024/2048/4096 + 400`（`assembly.py:31`）。`composer.py:10-11` 自己写着"换到真实域包必须重测"。
- `bench/repo_agent.py:122` 参数名 `budget`（token 预算）在 `:148` 被复用成轮次预算，靠第 137 行先用过才没出错。

**P3 · 卫生问题**

- 死常量：`packs/ledger.py:76`、`packs/repo.py:51-52`。
- `executor.py:37-39` 的 Protocol 里带实现体。
- `packs/repo.py:131` 的 `apply` 类型标注与运行时契约不符（`gate` 传的是 `StagedChange`）。
- `reasoner.py:190` 的三元/`or` 混写。
- `kernel.py` `run_ticket` / `attach_receipt` 重复约 30 行。

### 8.3 工程基建：几乎没有

| 项 | 状态 |
|---|---|
| 版本控制 | **不是 git 仓库**（`git rev-parse` 直接失败）。16 份 W6 记录、60k 行 JSON 无历史可审计 |
| CI | 无 |
| 依赖清单 | 无 `requirements.txt` / `pyproject.toml`。`tiktoken`、`openai`、`mcp`、`fastapi` 靠环境 |
| 依赖版本 | `Dockerfile:10-11` 只钉了 fastapi/pydantic/uvicorn，`mcp` 未钉 |
| 覆盖率 | 无工具 |
| 迁移 | `store.py` 明确拒绝迁移（重建），`ops` 四张表用 `CREATE TABLE IF NOT EXISTS` 且 `INSERT INTO ops_approvals VALUES (?,…)` 是位置参数——加列即运行时炸 |
| lint / 格式化 | 无配置（但代码风格实际上相当一致） |

### 8.4 `codex-synapse/`：与项目无关，但会污染规模感知

6,347 行 JS/CSS/HTML，Codex 桌面插件（会话地图 UI），**与 Arbiter 零代码耦合**：全树 grep `arbiter|python|ledger|proposal` 零命中，反向也零命中。它自带 `.git`、独立 MIT 许可、独立版本（0.8.3）、同一作者。存在的理由是 `.codex/environments/environment.toml` 里那个"会话地图"动作要本地装插件。

对 `python -m unittest discover` **零影响**。但它占全部代码行数的 24.4%（6,347 / 26,062），相对于 19,715 行 Python 是 32%——会让"这个项目有多少代码"被高估三成。若要交接或评阅，最干净的处理是挪出工作区，或在根 README 里显式标注为 local tooling。

### 8.5 我的维护建议，按性价比排序

**一周内可做完的（都是"改字"级别，收益最大）**

1. 更新 `README.md` 的四个数字：306 tests、3 domains、16.4s demo、加一句 `ops/` 存在。
2. 重写 `arbiter/__init__.py` 的模块 docstring——删掉 W1 化石，说明当前导出的是 W2–W7 的完整面。
3. 在 `docs/` 顶部加一个 `STATUS.md`：一张表，列"文档 / 覆盖到哪个版本 / 是否仍然有效 / 被谁取代"。这比逐份修补便宜得多，也是目前最缺的东西。`docs/archive/whitepaper-v1.md` 已经示范了正确做法（原样归档 + 注明取代关系）。
4. E2 的报数口径改成"8 类行为 × 3 轮 = 240 次确定性复跑"，并在 `EVAL.md` 里写明"模型的回答由期望标签选定"。
5. 删掉 3 处死常量，修 `packs/repo.py:131` 的类型标注。

**一个月内值得做的（补真正的洞）**

6. 把 `kernel._settle` 的 commit + `_record` 合成一个事务。这是账本能自证的前提。
7. 给 `verify_admission_coverage` 写至少一个**负例**（篡改 `admission_json` 或删提案行），给它写至少一个 actor 篡改的"我们知道检测不到"的正例。已知边界没有测试守着，迟早被遗忘。
8. 把 `ledger.py:479-487` 的 GENESIS 自检复制到 `repo.py` 和 `world.py`。这是 E7 真正该守的东西：不是"内核不改"，是"新域不降级"。
9. 把 `composer.assemble()` 的 O(n²) 换成增量计数 + 边界修正，或者至少加一个 500 事件量级的性能回归测试。
10. 给 `ops/` 补上内核已有的 `ToolOutcome` 两段式投递，删掉 `DeliveryRecord`；把 `ops` 的引用校验接回 Gate 的 S2（至少让 `Proposal.evidence` 非空）。
11. 加 `pyproject.toml` + `git init` + 一个最小 CI（`unittest` + `w7_gate` + pin）。没有版本控制这件事，比任何代码问题都更影响交接。

**可以不做，但要标注的**

12. 12 份 W6 记录的生成器已丢失。要么重写并重跑，要么在 `docs/` 里明确标"归档数据，不可重放"。
13. E6 未实现。要么实现无治理基线，要么在 README 里把它从"待测"改成"不做"。
14. `scripts/w1..w5_acceptance.py` 1,096 行是一次性周验收脚手架。留着当历史可以，但应该承认它们不是活的基础设施。

---

## 9 · 一句话总结

**机制是真的，测量是真的，纪律是真的，工程化是假的。**

这个项目最难得的地方不是它做了什么，而是它**反复主动写下"我没证明什么"**：L2 证明不了 apply 的正确性、`verify_admission_coverage` 只是"一致性检查不是密码学证明"、E1 的三环境只有 `PYTHONHASHSEED` 是真维度、E2 是"预置提案拦截"、E5 是"本地回退"、E6 待测、LangChain 没真装过。在一个普遍把估算写成实测的领域里，这种自我拆台是它最可信的资产。

它最脆弱的地方是**纪律没有随代码量增长而扩散**：`ledger.py` 的 GENESIS 自检没进 `repo.py` / `world.py`；内核的事件级证据机制没进 `ops/`；`test_purity.py` 只扫一个包；`_record` 的事务边界没人管；`actor` 的已知洞没有测试守着。**同一个作者，越往外写，越松。** 这是正常的人类行为，也是任何"个人项目转团队项目"时首先要处理的事。

如果只改一件事：**给 `docs/` 加一张 STATUS 表**。现在读文档的人无法区分"历史记录"和"现状"，而代码本身的质量已经足够支撑一次诚实的交接——缺的只是那张地图。
