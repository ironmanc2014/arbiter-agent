# W6 · 11 题批次验收

**日期**：2026-12-08 · **对应**：《ARBITER-TDD.md》W6
**结论**：**11/11 通过**。先写测试 **3/3**、局部修改 **6/6** 两类均达目标配额；全量单测 141 个。

```
python scripts/w6_tasks.py
python -m unittest tests.test_w6_batch
```

---

## 一、配额进度

| 类别 | 目标 | 已有 | 状态 |
|---|---|---|---|
| 局部修改 `local` | 6 | **6** | ✅ |
| 跨文件协同 `coop` | 4 | 1 | 待补 3 |
| 跨文件定位 `locate` | 4 | 1 | 待补 3 |
| **先写测试 `test_first`** | 3 | **3** | ✅ |
| 边界异常 `boundary` | 3 | 0 | 待补 3 |
| 合计 | 20 | **11** | |

`category` 是任务上的显式字段，不是靠命名猜的——否则 20 题的配比核算会变成人工对账。

---

## 二、两道新的「先写测试」题

### `none_input` · 契约是「抛 ValueError」

题面把契约写死在源码注释里：

```python
# 契约：parse_port(None) 必须抛 ValueError('port 不能为空')。
def parse_port(value):
    return int(value)          # 基线：None → TypeError
```

候选测试按契约判：

```python
with self.assertRaises(ValueError):
    parse_port(None)           # 基线抛的是 TypeError，所以红
```

这条比 `empty_input` 更细：它要求的是**异常类型**，不是返回值。
基线报 `TypeError`、契约要 `ValueError`——只差一个类型，但用户能感知到差别。

### `unicode_normalize` · 契约是 NFC，且用**多条断言**

```python
def test_combining_sequence(self):     # 基线红
    self.assertEqual(normalize_label("e\u0301"), "\u00e9")

def test_already_normalized(self):     # 基线本来就绿
    self.assertEqual(normalize_label("\u00e9"), "\u00e9")
```

题面明确写了一件事：**已有的规范化输入不能被再处理坏**。
所以这条候选测试有两条断言，其中一条在基线上是绿的——正是用来验证定位能力的。

---

## 三、多条断言时的失败定位

批量跑批最容易退化的地方：候选测试一红，报表只写一句 `FAILED`。多断言时这等于没有信息。

加了 `failing_tests()`：从 unittest 输出里抽 `FAIL:` / `ERROR:` 行，取用例名，去重。

实测：

```
unicode_normalize → candidate_failures = ("test_combining_sequence",)
```

**只有那一条**被点名，`test_already_normalized` 不在里面——它本来就是绿的。

这条验证的意义：任务集扩到 20 题之后，候选测试必然会有多条断言。
如果归因只能到「这题挂了」，那和没有归因没有区别。

---

## 四、三道局部修改题（三种不同的错误类型）

| 任务 | 错误类型 | 基线表现 |
|---|---|---|
| `off_by_one` | `range(1, n)` 少了 `+1` | `sum_upto(5) == 10`，应为 15 |
| `operator_precedence` | `price * 1 + rate` | `total_with_tax(100, .1) == 100.1`，应为 110 |
| `missing_branch` | 没有 `title is None` 分支 | `greeting("Alice")` 得到 `"Hello, None Alice"` |

三种错误的失败形态不同：差一错在**边界**，优先级错在**表达式结构**，缺分支错在**控制流**。
刻意不选三道同类题——同类题会把通过率变成「同一种能力考三遍」。

---

## 五、一道被我放错类别的题

`missing_branch` 最初写成了局部修改题，结果**基线是绿的**（`baseline_not_red`）。

原因是它的冻结测试只测了 `greeting("Alice", "Dr.")`，而 bug 只在 `title=None` 时出现——
**冻结测试没覆盖到 bug，这题按定义就是「先写测试」类，不是局部修改类。**

修法不是改判定，是改题目：冻结测试补上 `greeting("Alice") == "Hello, Alice"`，
基线立刻变红，它才成为一道真正的局部修改题。

> 这个边界值得记住：**「冻结测试是否覆盖 bug」就是局部修改类与先写测试类的分界线。**
> 分类不对，跑批会用 `baseline_not_red` 把它指出来——这也是归因码有用的一个具体例子。

---

## 六、本批实测

```
任务                  类  文件     结果        模型  执行   载荷B   重建
local × 6             -   1-2   PASS          0    1   439-721  4-8ms
test_first × 3        TF  1     PASS          0    1   505-706  4-5ms
先写测试三步证据：hash=OK 基线红=OK 修复后绿=OK（三题全绿）
合计 11/11
```

---

## 七、已知限制

| 限制 | 影响 |
|---|---|
| 候选测试仍由我写 | 证明流程可验收，不证明模型会写测试 |
| 每题一个 bug | 真实任务常常是多点错误叠加 |
| 判分只看退出码 | 没有部分得分；一个断言错和十个断言错等价 |
| `boundary` 类为空 | 边界与异常最容易和局部修改混淆，选题要先把语义写清 |

---

## 八、下一步

补 `coop` / `locate` / `boundary` 各 3 题，凑满 20。

三类里最需要小心的是 `boundary`：它和 `local` 的区别只在**题面是否明确边界语义**。
如果题面含糊，它就会退化成一道路径相同的局部题——和 `missing_branch` 刚才踩的坑一样。
