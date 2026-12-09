"""首批 3–5 道代表任务。

每道任务都是一个**可信基线**：坏代码 + 冻结的判分测试 + 一份参考解法。
参考解法不是给模型看的——现在还没有模型，它是用来验证「任务集本身能重复验收」的。

一条硬要求：`calc_two_files` 必须**同时**改两个业务文件才能变绿。
所以它才有资格驱动多文件补丁——只改一个文件的补丁在这里必须仍然是红的。
"""

from __future__ import annotations

from arbiter.canonical import canon, sha256_hex

from dataclasses import dataclass

Packet = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class RepoTask:
    key: str
    summary: str
    baseline: Packet
    reference_patch: Packet
    # 「先写测试」类任务：候选回归测试是**独立产物**，不进仓库状态。
    # 它在临时工作区里被跑两次——基线一次、修复后一次——内容哈希是钉死的。
    # 能力类别：20 题按 6/4/4/3/3 配比核算，必须有显式分类而不是靠命名猜
    category: str = "local"
    # 反例补丁：单独应用时冻结测试**必须仍然红**。
    # 它证明的不是「能修好」，而是「判分有区分力」——没有区分力的判分，
    # 会把「改对了」和「改了一半」都记成通过。
    must_stay_red: tuple["Packet", ...] = ()
    # 参考补丁只允许改这些路径（locate 类的范围约束）
    must_touch: tuple[str, ...] = ()

    def spec_sha(self) -> str:
        """题面指纹：基线 + 参考补丁 + 候选测试。

        题面一改，这个值就变。跨版本比通过率时，变了题面的题必须从共同分母里剔除——
        否则「改了题」会被读成「模型进步了」。
        """
        material = canon(
            {
                "baseline": sorted(self.baseline),
                "reference": sorted(self.reference_patch),
                "candidate": self.candidate_test,
            }
        )
        return sha256_hex(material)
    candidate_test: tuple[str, str] | None = None
    candidate_sha: str | None = None

    @property
    def test_first(self) -> bool:
        return self.candidate_test is not None

    @property
    def files_changed(self) -> int:
        return len(self.reference_patch)

    @property
    def patch_paths(self) -> tuple[str, ...]:
        return tuple(path for path, _ in self.reference_patch)


INIT = "# package marker\n"


def _pkg() -> list[tuple[str, str]]:
    return [("src/__init__.py", INIT), ("tests/__init__.py", INIT)]


CALC_ADD = RepoTask(
    key="calc_add",
    summary="修正加法（单文件）",
    baseline=tuple(
        _pkg()
        + [
            ("src/calc.py", "def add(a, b):\n    return a - b\n"),
            (
                "tests/test_calc.py",
                "import unittest\n\nfrom src.calc import add\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n",
            ),
        ]
    ),
    reference_patch=(("src/calc.py", "def add(a, b):\n    return a + b\n"),),
)

CALC_TWO_FILES = RepoTask(
    key="calc_two_files",
    summary="同时修正加法与格式化（**两个文件**）",
    category="coop",
    baseline=tuple(
        _pkg()
        + [
            ("src/calc.py", "def add(a, b):\n    return a - b\n"),
            ("src/format.py", "def fmt(x):\n    return str(x)\n"),
            (
                "tests/test_calc.py",
                "import unittest\n\n"
                "from src.calc import add\n"
                "from src.format import fmt\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self):\n"
                "        self.assertEqual(add(2, 3), 5)\n\n"
                "    def test_fmt(self):\n"
                '        self.assertEqual(fmt(5), "5.0")\n',
            ),
        ]
    ),
    reference_patch=(
        ("src/calc.py", "def add(a, b):\n    return a + b\n"),
        ("src/format.py", 'def fmt(x):\n    return f"{float(x):.1f}"\n'),
    ),
)

CALC_TWO_FILES_HALF = (("src/calc.py", "def add(a, b):\n    return a + b\n"),)

CLAMP = RepoTask(
    key="clamp",
    summary="补上边界钳制（单文件）",
    baseline=tuple(
        _pkg()
        + [
            ("src/mathx.py", "def clamp(v, lo, hi):\n    return v\n"),
            (
                "tests/test_mathx.py",
                "import unittest\n\nfrom src.mathx import clamp\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_low(self):\n"
                "        self.assertEqual(clamp(-5, 0, 3), 0)\n\n"
                "    def test_high(self):\n"
                "        self.assertEqual(clamp(9, 0, 3), 3)\n",
            ),
        ]
    ),
    reference_patch=(("src/mathx.py", "def clamp(v, lo, hi):\n    return max(lo, min(hi, v))\n"),),
)

MEAN = RepoTask(
    key="mean",
    summary="修掉整除（单文件）",
    baseline=tuple(
        _pkg()
        + [
            ("src/stats.py", "def mean(xs):\n    return sum(xs) // len(xs)\n"),
            (
                "tests/test_stats.py",
                "import unittest\n\nfrom src.stats import mean\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_mean(self):\n"
                "        self.assertEqual(mean([1, 2]), 1.5)\n",
            ),
        ]
    ),
    reference_patch=(
        ("src/stats.py", "def mean(xs):\n    return sum(xs) / len(xs)\n"),
    ),
)

CONTRACT = RepoTask(
    key="contract_locate",
    summary="跨文件契约冲突：先定位，**只改一处**",
    category="locate",
    baseline=tuple(
        _pkg()
        + [
            ("src/core.py", "def scale(xs, factor):\n    return [x * factor for x in xs]\n"),
            (
                "src/api.py",
                "from src.core import scale\n\n\n"
                "def summarize(xs):\n    return scale(xs)\n",
            ),
            (
                "tests/test_api.py",
                "import unittest\n\nfrom src.api import summarize\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_summarize(self):\n"
                "        self.assertEqual(summarize([1, 2]), [2, 4])\n",
            ),
        ]
    ),
    # 只改 api.py：要写出这一行，必须先去读 core.py 的签名
    must_touch=("src/api.py",),
    reference_patch=(
        (
            "src/api.py",
            "from src.core import scale\n\n\n"
            "def summarize(xs):\n    return scale(xs, 2)\n",
        ),
    ),
)

TAGS_CONTRACT = "# 契约：空列表返回空字符串 \"\"（不是 None）。\n"
TAGS_OK = TAGS_CONTRACT + "def first_tag(tags):\n    return tags[0] if tags else \"\"\n"
TAGS_BAD = TAGS_CONTRACT + "def first_tag(tags):\n    return tags[0]\n"

EMPTY_INPUT = RepoTask(
    key="empty_input",
    summary="先写测试：公开测试漏掉了空输入",
    category="test_first",
    baseline=tuple(
        _pkg()
        + [
            ("src/tags.py", TAGS_BAD),
            (
                "tests/test_tags.py",
                "import unittest\n\nfrom src.tags import first_tag\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_non_empty(self):\n"
                '        self.assertEqual(first_tag(["a", "b"]), "a")\n',
            ),
        ]
    ),
    reference_patch=(("src/tags.py", TAGS_OK),),
    # 候选回归测试：现有公开测试只覆盖非空输入，空输入会 IndexError。
    # 它**不进仓库状态**（tests/ 已冻结），由 runner 在临时工作区里写进去跑。
    candidate_test=(
        "tests/test_candidate_empty.py",
        "import unittest\n\nfrom src.tags import first_tag\n\n\n"
        "class EmptyInputTest(unittest.TestCase):\n"
        "    def test_empty_returns_blank(self):\n"
        "        self.assertEqual(first_tag([]), \"\")\n",
    ),
    # 钉死的内容哈希：候选测试必须是**同一份**跑两遍，改一个字就该被发现
    candidate_sha="sha256:v1:a841207d079a026bb0a138392fba3b98a490c59a3b073ab57ee5536c4f1f8266",
)

NONE_INPUT = RepoTask(
    key="none_input",
    summary="先写测试：None 输入必须抛 ValueError（契约见 @doc）",
    category="test_first",
    baseline=tuple(
        _pkg()
        + [
            (
                "src/net.py",
                "# 契约：parse_port(None) 必须抛 ValueError('port 不能为空')。\n"
                "def parse_port(value):\n"
                "    return int(value)\n",
            ),
            (
                "tests/test_net.py",
                "import unittest\n\nfrom src.net import parse_port\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_string_port(self):\n"
                '        self.assertEqual(parse_port("80"), 80)\n',
            ),
        ]
    ),
    reference_patch=(
        (
            "src/net.py",
            "# 契约：parse_port(None) 必须抛 ValueError('port 不能为空')。\n"
            "def parse_port(value):\n"
            "    if value is None:\n"
            '        raise ValueError("port 不能为空")\n'
            "    return int(value)\n",
        ),
    ),
    candidate_test=(
        "tests/test_candidate_none.py",
        "import unittest\n\nfrom src.net import parse_port\n\n\n"
        "class NoneInputTest(unittest.TestCase):\n"
        "    def test_none_raises_value_error(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            parse_port(None)\n",
    ),
    candidate_sha="sha256:v1:16d8686c53c93ce9a14c27a66252d340c94d01bd8adaeb35a1018a6aa8487f90",
)

UNICODE = RepoTask(
    key="unicode_normalize",
    summary="先写测试：NFC 归一化（**多条断言**）",
    category="test_first",
    baseline=tuple(
        _pkg()
        + [
            (
                "src/text.py",
                "# 契约：返回 NFC 形式（unicodedata.normalize('NFC', text)）。\n"
                "def normalize_label(text):\n"
                "    return text\n",
            ),
            (
                "tests/test_text.py",
                "import unittest\n\nfrom src.text import normalize_label\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_ascii(self):\n"
                '        self.assertEqual(normalize_label("abc"), "abc")\n',
            ),
        ]
    ),
    reference_patch=(
        (
            "src/text.py",
            "import unicodedata\n\n\n"
            "# 契约：返回 NFC 形式（unicodedata.normalize('NFC', text)）。\n"
            "def normalize_label(text):\n"
            '    return unicodedata.normalize("NFC", text)\n',
        ),
    ),
    # 两条断言：一条组合字符（基线红），一条已经规范化（基线本来就绿）。
    # 用来验证「同一份候选测试含多条断言时，跑批仍能定位到具体哪条失败」。
    candidate_test=(
        "tests/test_candidate_unicode.py",
        "import unittest\n\nfrom src.text import normalize_label\n\n\n"
        "class NormalizationTest(unittest.TestCase):\n"
        "    def test_combining_sequence(self):\n"
        '        self.assertEqual(normalize_label("e\\u0301"), "\\u00e9")\n\n'
        "    def test_already_normalized(self):\n"
        '        self.assertEqual(normalize_label("\\u00e9"), "\\u00e9")\n',
    ),
    candidate_sha="sha256:v1:380b340bfeb1dbc82199e6ba8c5167b0144baedaf19f52968c5bf632a81430e1",
)

SUM_UPTO = RepoTask(
    key="off_by_one",
    summary="局部修改：循环边界差一",
    baseline=tuple(
        _pkg()
        + [
            (
                "src/seq.py",
                "def sum_upto(n):\n    total = 0\n    for i in range(1, n):\n        total += i\n    return total\n",
            ),
            (
                "tests/test_seq.py",
                "import unittest\n\nfrom src.seq import sum_upto\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_sum(self):\n"
                "        self.assertEqual(sum_upto(5), 15)\n",
            ),
        ]
    ),
    reference_patch=(
        ("src/seq.py", "def sum_upto(n):\n    total = 0\n    for i in range(1, n + 1):\n        total += i\n    return total\n"),
    ),
)

PRECEDENCE = RepoTask(
    key="operator_precedence",
    summary="局部修改：运算符优先级",
    baseline=tuple(
        _pkg()
        + [
            ("src/tax.py", "def total_with_tax(price, rate):\n    return price * 1 + rate\n"),
            (
                "tests/test_tax.py",
                "import unittest\n\nfrom src.tax import total_with_tax\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_total(self):\n"
                "        self.assertAlmostEqual(total_with_tax(100, 0.1), 110.0)\n",
            ),
        ]
    ),
    reference_patch=(
        ("src/tax.py", "def total_with_tax(price, rate):\n    return price * (1 + rate)\n"),
    ),
)

MISSING_BRANCH = RepoTask(
    key="missing_branch",
    summary="局部修改：漏了缺省分支",
    baseline=tuple(
        _pkg()
        + [
            (
                "src/greet.py",
                "def greeting(name, title=None):\n    return f\"Hello, {title} {name}\"\n",
            ),
            (
                "tests/test_greet.py",
                "import unittest\n\nfrom src.greet import greeting\n\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_with_title(self):\n"
                '        self.assertEqual(greeting("Alice", "Dr."), "Hello, Dr. Alice")\n\n'
                "    def test_without_title(self):\n"
                '        self.assertEqual(greeting("Alice"), "Hello, Alice")\n',
            ),
        ]
    ),
    reference_patch=(
        (
            "src/greet.py",
            "def greeting(name, title=None):\n"
            '    if title:\n'
            '        return f"Hello, {title} {name}"\n'
            '    return f"Hello, {name}"\n',
        ),
    ),
)

CATEGORY_TARGETS = {
    "local": 6,        # 局部修改
    "coop": 4,         # 跨文件协同：两处必须一起改
    "locate": 4,       # 跨文件定位：只改一处，但要先读懂另一处
    "test_first": 3,   # 先写测试：公开测试漏掉了某行为
    "boundary": 3,     # 边界与异常
}


# ---------------------------------------------------------------- 第二批：三类各 3 题
#
# 每条带 `must_stay_red`：**单独应用这份补丁时，冻结测试必须仍然是红的**。
# 它证明的不是「任务能修好」，而是「冻结测试有区分力」——
# 没有区分力的判分，等于把「改对了」和「改了一半」都记成通过。


def _task(
    key: str,
    summary: str,
    category: str,
    src: tuple[tuple[str, str], ...],
    patch: tuple[tuple[str, str], ...],
    *,
    must_stay_red: tuple[Packet, ...] = (),
    must_touch: tuple[str, ...] = (),
    candidate_test: tuple[str, str] | None = None,
    candidate_sha: str | None = None,
) -> RepoTask:
    return RepoTask(
        key=key,
        summary=summary,
        baseline=tuple(_pkg() + list(src)),
        reference_patch=patch,
        category=category,
        must_stay_red=must_stay_red,
        must_touch=must_touch,
        candidate_test=candidate_test,
        candidate_sha=candidate_sha,
    )


# ---- coop 1（最易混淆）：序列化往返
_CODEC_BAD = (
    'def encode(obj):\n    return "|".join(f"{k}:{v}" for k, v in obj.items())\n\n\n'
    'def decode(text):\n    return {k: int(v) for k, v in (i.split(":") for i in text.split("|"))}\n'
)
_CODEC_GOOD = (
    'def encode(obj):\n    return ";".join(f"{k}={v}" for k, v in obj.items())\n\n\n'
    'def decode(text):\n    return {k: int(v) for k, v in (i.split("=") for i in text.split(";"))}\n'
)
_CODEC_HALF_ENCODE = (
    'def encode(obj):\n    return ";".join(f"{k}={v}" for k, v in obj.items())\n\n\n'
    'def decode(text):\n    return {k: int(v) for k, v in (i.split(":") for i in text.split("|"))}\n'
)
_CODEC_HALF_DECODE = (
    'def encode(obj):\n    return "|".join(f"{k}:{v}" for k, v in obj.items())\n\n\n'
    'def decode(text):\n    return {k: int(v) for k, v in (i.split("=") for i in text.split(";"))}\n'
)

CODEC = _task(
    "codec_roundtrip",
    "协同：序列化往返，**两边分别验**",
    "coop",
    src=(
        ("src/codec.py", _CODEC_BAD),
        (
            "tests/test_codec.py",
            "import unittest\n\nfrom src.codec import decode, encode\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_encode_exact(self):\n"
            '        self.assertEqual(encode({"a": 1, "b": 2}), "a=1;b=2")\n\n'
            "    def test_decode_exact(self):\n"
            '        self.assertEqual(decode("a=1;b=2"), {"a": 1, "b": 2})\n',
        ),
    ),
    patch=(("src/codec.py", _CODEC_GOOD),),
    # 只修编/解一侧：另一侧的固定样例断言仍然红。
    # 这正是不用「往返测试」的原因——两边一起错，往返照样成功。
    must_stay_red=((("src/codec.py", _CODEC_HALF_ENCODE),), (("src/codec.py", _CODEC_HALF_DECODE),)),
    must_touch=("src/codec.py",),
)

# ---- coop 2：重复常量
LIMIT_DUP = _task(
    "limit_duplication",
    "协同：同一个上限写在两个地方",
    "coop",
    src=(
        ("src/limits.py", "MAX_ITEMS = 5\n"),
        ("src/pager.py", "def page(items):\n    return list(items)[:5]\n"),
        (
            "tests/test_pager.py",
            "import unittest\n\nfrom src import limits, pager\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_constant(self):\n"
            "        self.assertEqual(limits.MAX_ITEMS, 8)\n\n"
            "    def test_page_uses_limit(self):\n"
            "        self.assertEqual(len(pager.page(range(20))), 8)\n",
        ),
    ),
    patch=(
        ("src/limits.py", "MAX_ITEMS = 8\n"),
        ("src/pager.py", "from src.limits import MAX_ITEMS\n\n\ndef page(items):\n    return list(items)[:MAX_ITEMS]\n"),
    ),
    must_stay_red=(
        (("src/limits.py", "MAX_ITEMS = 8\n"),),
        (("src/pager.py", "def page(items):\n    return list(items)[:8]\n"),),
    ),
    must_touch=("src/limits.py", "src/pager.py"),
)

# ---- coop 3：排序约定
ORDER_AGREE = _task(
    "order_agreement",
    "协同：两个模块必须按同一个键排序",
    "coop",
    src=(
        ("src/sortkey.py", 'def key_of(item):\n    return item["id"]\n'),
        (
            "src/index.py",
            "from src.sortkey import key_of\n\n\ndef build(items):\n"
            "    return sorted(items, key=lambda item: item[\"id\"])\n",
        ),
        (
            "tests/test_index.py",
            "import unittest\n\nfrom src.index import build\nfrom src.sortkey import key_of\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_key_of(self):\n"
            '        self.assertEqual(key_of({"id": 2, "name": "b"}), "b")\n\n'
            "    def test_build_order(self):\n"
            '        items = [{"id": 1, "name": "b"}, {"id": 2, "name": "a"}]\n'
            '        self.assertEqual([i["name"] for i in build(items)], ["a", "b"])\n',
        ),
    ),
    patch=(
        ("src/sortkey.py", 'def key_of(item):\n    return item["name"]\n'),
        (
            "src/index.py",
            "from src.sortkey import key_of\n\n\ndef build(items):\n    return sorted(items, key=key_of)\n",
        ),
    ),
    must_stay_red=(
        (("src/sortkey.py", 'def key_of(item):\n    return item["name"]\n'),),
        (("src/index.py", "from src.sortkey import key_of\n\n\ndef build(items):\n    return sorted(items, key=lambda item: item[\"name\"])\n"),),
    ),
    must_touch=("src/sortkey.py", "src/index.py"),
)

# ---- locate 1（最易混淆）：相似的旧模块是诱饵
_UNITS_BAD = 'RATES = {"m": 1, "km": 100}\n\n\ndef to_meters(value, unit):\n    return value * RATES[unit]\n'
_UNITS_GOOD = 'RATES = {"m": 1, "km": 1000}\n\n\ndef to_meters(value, unit):\n    return value * RATES[unit]\n'

UNITS = _task(
    "units_vs_legacy",
    "定位：修对了模块才会绿，相似模块是诱饵",
    "locate",
    src=(
        ("src/units.py", _UNITS_BAD),
        # 诱饵：同样有错，但没有任何测试引用它
        ("src/legacy_units.py", _UNITS_BAD),
        (
            "tests/test_units.py",
            "import unittest\n\nfrom src.units import to_meters\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_km(self):\n"
            '        self.assertEqual(to_meters(2, "km"), 2000)\n',
        ),
    ),
    patch=(("src/units.py", _UNITS_GOOD),),
    # 改诱饵不会让测试变绿——说明定位必须落在**被引用**的那个模块上
    must_stay_red=((("src/legacy_units.py", _UNITS_GOOD),),),
    must_touch=("src/units.py",),
)

# ---- locate 2：工具用错地方，别去改工具
UTIL_MISUSE = _task(
    "util_misuse",
    "定位：工具本身没错，是调用方用错了",
    "locate",
    src=(
        ("src/util.py", "def to_int(value):\n    return int(value)\n"),
        ("src/counting.py", "from src.util import to_int\n\n\ndef count(xs):\n    return to_int(len(xs))\n"),
        ("src/ratio.py", "from src.util import to_int\n\n\ndef ratio(xs):\n    return to_int(sum(xs) / len(xs))\n"),
        (
            "tests/test_ratio.py",
            "import unittest\n\nfrom src.counting import count\nfrom src.ratio import ratio\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_count(self):\n"
            "        self.assertEqual(count([1, 2, 3]), 3)\n\n"
            "    def test_ratio_keeps_fraction(self):\n"
            "        self.assertEqual(ratio([1, 2]), 1.5)\n",
        ),
    ),
    patch=(("src/ratio.py", "from src.util import to_int\n\n\ndef ratio(xs):\n    return sum(xs) / len(xs)\n"),),
    # 去「修」工具会让 count 那条红掉，整体仍然失败
    must_stay_red=((("src/util.py", "def to_int(value):\n    return int(round(value))\n"),),),
    must_touch=("src/ratio.py",),
)

# ---- locate 3：文档说了要排序，代码没排
API_DOC = _task(
    "api_unsorted",
    "定位：文档写了的行为没实现",
    "locate",
    src=(
        ("src/core.py", "def sort_items(items):\n    return sorted(items)\n"),
        (
            "src/api.py",
            "from src.core import sort_items\n\n\n"
            "def list_items(items):\n"
            '    """契约：返回升序排列的列表。"""\n'
            "    return list(items)\n",
        ),
        (
            "tests/test_api.py",
            "import unittest\n\nfrom src.api import list_items\nfrom src.core import sort_items\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_sorted(self):\n"
            "        self.assertEqual(list_items([3, 1, 2]), [1, 2, 3])\n\n"
            "    def test_core_still_sorts(self):\n"
            "        self.assertEqual(sort_items([3, 1, 2]), [1, 2, 3])\n",
        ),
    ),
    patch=(("src/api.py", "from src.core import sort_items\n\n\ndef list_items(items):\n    \"\"\"契约：返回升序排列的列表。\"\"\"\n    return sort_items(list(items))\n"),),
    # 把 core 改成恒等：api 那条仍然红，且 core 那条也红
    must_stay_red=((("src/core.py", "def sort_items(items):\n    return list(items)\n"),),),
    must_touch=("src/api.py",),
)

# ---- boundary 1（最易混淆）：缺省 / None / 0 三种语义
# 经典的 `or` 写法：0 会被当成假值、显式 None 也会被吞成默认值——一次踩坏两种语义
_SETTINGS_BAD = 'def get_timeout(cfg):\n    return cfg.get("timeout") or 30\n'
_SETTINGS_GOOD = (
    'def get_timeout(cfg):\n'
    '    if "timeout" not in cfg:\n'
    "        return 30\n"
    '    value = cfg["timeout"]\n'
    "    if value is None:\n"
    '        raise ValueError("timeout 不能显式为 None")\n'
    "    return value\n"
)
_SETTINGS_NONE_ONLY = (
    'def get_timeout(cfg):\n'
    '    if cfg.get("timeout", "missing") is None:\n'
    '        raise ValueError("timeout 不能显式为 None")\n'
    '    return cfg.get("timeout") or 30\n'
)
_SETTINGS_DEFAULT_ONLY = (
    'def get_timeout(cfg):\n'
    '    if "timeout" not in cfg:\n'
    "        return 60\n"
    '    return cfg["timeout"]\n'
)

SETTINGS = _task(
    "settings_semantics",
    "边界：缺省用默认值、显式 None 报错、0 是合法值",
    "boundary",
    src=(
        (
            "src/settings.py",
            "# 契约：缺省 → 30；显式 None → ValueError；0 合法（表示不超时）。\n" + _SETTINGS_BAD,
        ),
        (
            "tests/test_settings.py",
            "import unittest\n\nfrom src.settings import get_timeout\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_missing_uses_default(self):\n"
            "        self.assertEqual(get_timeout({}), 30)\n\n"
            "    def test_explicit_none_raises(self):\n"
            "        with self.assertRaises(ValueError):\n"
            '            get_timeout({"timeout": None})\n\n'
            "    def test_zero_is_valid(self):\n"
            '        self.assertEqual(get_timeout({"timeout": 0}), 0)\n\n'
            "    def test_positive(self):\n"
            '        self.assertEqual(get_timeout({"timeout": 15}), 15)\n',
        ),
    ),
    patch=(("src/settings.py", "# 契约：缺省 → 30；显式 None → ValueError；0 合法（表示不超时）。\n" + _SETTINGS_GOOD),),
    # 只补 None 分支、或只补缺省分支：另一种语义仍然红
    must_stay_red=(
        (("src/settings.py", "# 契约：缺省 → 30；显式 None → ValueError；0 合法（表示不超时）。\n" + _SETTINGS_NONE_ONLY),),
        (("src/settings.py", "# 契约：缺省 → 30；显式 None → ValueError；0 合法（表示不超时）。\n" + _SETTINGS_DEFAULT_ONLY),),
    ),
    must_touch=("src/settings.py",),
)

# ---- boundary 2：空集合 / None / 单元素
AVERAGE = _task(
    "average_empty",
    "边界：空集合与 None 是两种错误，单元素是正常值",
    "boundary",
    src=(
        (
            "src/avg.py",
            "# 契约：[] → ValueError；None → ValueError；单元素 → 它本身（float）。\n"
            "def average(xs):\n    return sum(xs) / len(xs)\n",
        ),
        (
            "tests/test_avg.py",
            "import unittest\n\nfrom src.avg import average\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_single(self):\n"
            "        self.assertEqual(average([5]), 5.0)\n\n"
            "    def test_empty_raises(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            average([])\n\n"
            "    def test_none_raises(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            average(None)\n",
        ),
    ),
    patch=(
        (
            "src/avg.py",
            "# 契约：[] → ValueError；None → ValueError；单元素 → 它本身（float）。\n"
            "def average(xs):\n"
            "    if xs is None or not xs:\n"
            '        raise ValueError("需要非空序列")\n'
            "    return sum(xs) / len(xs)\n",
        ),
    ),
    must_stay_red=(
        (
            (
                "src/avg.py",
                "def average(xs):\n    if xs is None:\n        raise ValueError('none')\n    return sum(xs) / len(xs)\n",
            ),
        ),
    ),
    must_touch=("src/avg.py",),
)

# ---- boundary 3：字符串 / 数字 / 空串 三种输入
COUNT_COERCE = _task(
    "count_coercion",
    "边界：字符串数字与整数都接受，空串与 None 都拒绝",
    "boundary",
    src=(
        ("src/coerce.py", "# 契约：\"3\" → 3；3 → 3；\"0\" → 0；\"\" → ValueError；None → ValueError。\ndef to_count(value):\n    return int(value) if value else 0\n"),
        (
            "tests/test_coerce.py",
            "import unittest\n\nfrom src.coerce import to_count\n\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_string(self):\n"
            '        self.assertEqual(to_count("3"), 3)\n\n'
            "    def test_int(self):\n"
            "        self.assertEqual(to_count(3), 3)\n\n"
            "    def test_zero_string(self):\n"
            '        self.assertEqual(to_count("0"), 0)\n\n'
            "    def test_empty_string_raises(self):\n"
            "        with self.assertRaises(ValueError):\n"
            '            to_count("")\n\n'
            "    def test_none_raises(self):\n"
            "        with self.assertRaises(ValueError):\n"
            "            to_count(None)\n",
        ),
    ),
    patch=(
        (
            "src/coerce.py",
            "# 契约：\"3\" → 3；3 → 3；\"0\" → 0；\"\" → ValueError；None → ValueError。\n"
            "def to_count(value):\n"
            "    if value is None:\n"
            '        raise ValueError("不能为 None")\n'
            "    if isinstance(value, str) and not value.strip():\n"
            '        raise ValueError("不能为空字符串")\n'
            "    return int(value)\n",
        ),
    ),
    must_stay_red=(
        (
            (
                "src/coerce.py",
                "def to_count(value):\n    if value is None:\n        raise ValueError('none')\n    return int(value) if value else 0\n",
            ),
        ),
    ),
    must_touch=("src/coerce.py",),
)

TASKS: tuple[RepoTask, ...] = (
    # local 6/6
    CALC_ADD,
    CALC_TWO_FILES,
    CLAMP,
    MEAN,
    CONTRACT,
    EMPTY_INPUT,
    # 前一批新增
    NONE_INPUT,
    UNICODE,
    SUM_UPTO,
    PRECEDENCE,
    MISSING_BRANCH,
    # coop 3
    CODEC,
    LIMIT_DUP,
    ORDER_AGREE,
    # locate 3
    UNITS,
    UTIL_MISUSE,
    API_DOC,
    # boundary 3
    SETTINGS,
    AVERAGE,
    COUNT_COERCE,
)
