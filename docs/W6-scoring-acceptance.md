# W6 计分与归因验收

**日期**：2026-12-07 · **对应**：《ARBITER-TDD.md》W6
**结论**：计分漏洞已修，五道门禁式判定全部生效；归因码与计量落在同一条逐题记录上；新增一道「先定位、只改一处」的任务。

复现：

```
python scripts/w6_tasks.py
python scripts/w6_tasks.py   # 加 ARBITER_FAULT=export_mismatch 看退出码变 1
python -m unittest tests.test_w6_reporting
```

---

## 一、被修掉的计分漏洞

上一版脚本算出了一个完整的 `ok`：

```python
ok = baseline_rc != 0 and verdict.accepted and post_rc == 0 and export_ok and rebuild_ok
```

**但汇总和退出码只看 `verdict.accepted`。** 于是「闸门放行、导出校验失败」会被记成通过——
而这正是最值得报警的一类故障：状态已经提交了，投影却和事实对不上。

修法有两条，缺一不可：

1. 计分只认 `TaskRecord.status`，它由**全部五项**决定；
2. 把跑批逻辑从脚本抽进 `bench/repo_runner.py`——**计分必须可测**，留在脚本里就永远没人测。

---

## 二、五道判定

| 判定 | 含义 | 失败码 |
|---|---|---|
| 基线按**预期**变红 | 红在断言，不是红在导入 | `baseline_not_red` / `baseline_import_error` |
| 提案获准 | 参考补丁能进 PENDING | `proposal_rejected` |
| 提交后测试转绿 | 回执通过且真的绿了 | `executor_timeout` / `test_failed_after_patch` |
| 导出一致 | Git 工作区 == 事实层 | `gate_ok_export_mismatch` |
| 重建一致 | 删掉工作区重放，树哈希相同 | `rebuild_mismatch` |

「基线红」这一条加了个补充判断：`ModuleNotFoundError` / `ImportError` / `SyntaxError` 造成的红**不算**有效红灯。
否则一个连模块都导不进来的任务，会看起来「基线是红的、任务有效」。

判分脚本自己抛异常 → `grading_exception`；证据不足以归类 → `unknown`。

---

## 三、可控的失败样例

每种归因都有一个**已知原因**的样例，不靠真出问题再猜：

| 样例 | 注入方式 | 期望 |
|---|---|---|
| 闸门放行、导出不符 | `ARBITER_FAULT=export_mismatch` | `export / gate_ok_export_mismatch`，计为失败 |
| 执行器超时 | `ARBITER_FAULT=executor_timeout` | `execute / executor_timeout` |
| 判分脚本异常 | `ARBITER_FAULT=grading_exception` | `grading / grading_exception` |
| 基线导入错误 | 测试里构造坏任务 | `baseline / baseline_import_error` |

实测退出码：

```
正常跑批          5/5 通过            EXIT=0
ARBITER_FAULT=export_mismatch   4/5，calc_add：export/gate_ok_export_mismatch    EXIT=1
ARBITER_FAULT=executor_timeout  4/5，calc_add：execute/executor_timeout           EXIT=1
```

第一条是这次的核心回归：**它断言了 `gate_accepted == True` 而 `status == "failed"`**——
证明漏洞确实被堵住了，而不是靠闸门顺手挡掉。

---

## 四、归因与计量在同一条记录上

`TaskRecord` 同时装着：

| 字段 | 用途 |
|---|---|
| `status` / `failure_stage` / `error_code` / `diagnostics` | 归因 |
| `baseline_red` / `gate_accepted` / `export_ok` / `rebuild_ok` | 五道判定的逐项证据 |
| `model_calls` / `model_usage` / `executor_runs` | 计量 |
| `events` / `payload_bytes` / `duplicate_ratio` / `cold_rebuild_ms` | 成本 |

分开两套记录的话，迟早出现「报表说失败、归因说不知道」。

计量口径：

- **模型调用次数**取 `ReasoningOutcome.attempts`（一次提案里重试了几次）；
- **执行器运行次数**独立统计（`executor.runs`）；
- 参考补丁模式：`model_calls = 0`、`model_usage = null`——**没有模型参与就如实记 0，不估算**；
- 接真实 API 后，`model_usage` 累计各次尝试实际返回的输入 / 输出 token。

---

## 五、新增的一道任务

`contract_locate`：**先定位，只改一处。**

```
src/core.py   def scale(xs, factor): ...     ← 正确
src/api.py    def summarize(xs): return scale(xs)   ← 少传了一个参数
tests/test_api.py   summarize([1, 2]) == [2, 4]
```

要写出正确的 `api.py`，必须先读 `core.py` 的签名。它改的是一个文件，
考察的却是**跨文件定位**——和 `calc_two_files`（必须同时改两处）正好互补。

题集现在的能力轴：

| 任务 | 能力 |
|---|---|
| calc_add / clamp / mean | 局部修改 |
| **calc_two_files** | 跨文件协同（两处必须一起提交） |
| **contract_locate** | 跨文件定位（只改一处，但要先读懂另一处） |

跑批：**5/5 通过**，单题载荷 439–688 字节，冷重建 3–5 ms。

---

## 六、已知限制

| 限制 | 影响 |
|---|---|
| `model_usage` 恒为 null | 没有真实 API；接上后才有 token 数 |
| 归因只看失败阶段，不看原因链 | 「测试失败」不会进一步区分是逻辑错还是接口错 |
| 失败样例靠故障注入 | 注入点有限，覆盖不到真实的奇怪失败 |
| 5 题仍以「改一处 bug」为主 | 只有 2 题涉及跨文件；难度分层还没建立 |

---

## 七、下一步

1. **批量加题**：按能力轴扩到 20 题（局部修改 / 跨文件协同 / 跨文件定位 / 需要先写测试）。
2. **失败归因再细一层**：`test_failed_after_patch` 目前不区分「改错了」与「改对了但漏了别处」。
3. **接真实 API**：把 `model_calls` / `model_usage` 从占位变成实测。
