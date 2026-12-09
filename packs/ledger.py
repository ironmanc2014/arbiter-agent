"""`pack_ledger` —— W2 的演练域（W6 起由 `pack_repo` 接替）。

**它不是你最终要交付的那个 pack。** 它的作用是让内核的准入链路在真实数据上跑起来。

W2 给这个 pack 补的是**声明**，不是新机制：

    PROPOSAL_SPECS  提案类型 → 产出哪些事件、要不要回执
    AUTHORITY       主体 → 允许提哪些类型
    expand          提案 → 待提交事件（**事件类型由 pack 决定，不由 Agent 决定**）
    invariants      什么状态是非法的
    visible         谁看得见哪条事件（感知域）

`expand` 是关键：Agent 只能选**提案类型**和**参数**，不能指定要写哪种事件。
否则「未注册类型默认拒绝」就是空话——它完全可以提一个合法类型，却在载荷里夹带别的。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from arbiter.canonical import state_hash as _state_hash
from arbiter.evidence import (
    EvidenceInsufficient,
    EvidenceRequirement,
    EvidenceResolved,
    EvidenceView,
    ResolvedTask,
)
from arbiter.gate import ProposalError, ProposalSpec
from arbiter.models import Event, Principal, StagedChange


class DomainError(ValueError):
    """事件在当前状态下非法。重放时遇到它，说明日志被篡改或 apply 有 bug。"""


@dataclass(frozen=True, slots=True)
class LedgerState:
    version: int = 0
    accounts: tuple[tuple[str, int], ...] = ()
    notes: tuple[str, ...] = ()

    def balance(self, account: str) -> int:
        for name, amount in self.accounts:
            if name == account:
                return amount
        raise DomainError(f"账户不存在：{account!r}")

    def has_account(self, account: str) -> bool:
        return any(name == account for name, _ in self.accounts)


# 硬编码的起点指纹。**不是**在 import 时算出来的 ——
# 那样等于「用 apply 证明 apply」，一旦规范化函数改坏，它会跟着一起错而无人察觉。
# 这里的做法是：常量写死 + import 时自检（见文件末尾）。
GENESIS_STATE_HASH = "sha256:v1:258da868eb4c261c1b8ebdab008daba018a4deb2242ce9662756d9639853e585"

GENESIS = LedgerState()

EVENT_TYPES = frozenset(
    {
        "account_opened",
        "deposited",
        "withdrawn",
        "annotated",
        "memory_written",
        "snapshot_written",
    }
)

# 会改变账户余额的事件类型。完整性判定只关心这些——
# 别的为主体写的私有记忆也占 seq，但它们与「余额构成」无关。
ACCOUNT_EVENT_TYPES = frozenset({"account_opened", "deposited", "withdrawn"})

FACT_EVENT_TYPES = frozenset({"snapshot_written"})

# ---------------------------------------------------------------- 权限（S1）
# 白名单。`auditor` 故意给空集：它存在的意义是**出回执**，不是提提案——
# 有身份不等于有权限，这一点必须能被一个用例直接证明。
AUTHORITY: dict[str, frozenset[str]] = {
    "ada": frozenset({"open_account", "deposit", "withdraw", "annotate", "attested_deposit"}),
    "boris": frozenset({"open_account", "deposit", "annotate"}),
    "auditor": frozenset(),
    # 反馈器读得比谁都宽：它能看见全部事件，所以它写摘要时必须逐条核对读者可见性。
    "reflector": frozenset({"record_memory"}),
}

# ---------------------------------------------------------------- 提案类型（S0/S1）
PROPOSAL_SPECS: dict[str, ProposalSpec] = {
    "open_account": ProposalSpec("open_account", ("account_opened",)),
    "deposit": ProposalSpec("deposit", ("deposited",)),
    "withdraw": ProposalSpec("withdraw", ("withdrawn",)),
    "annotate": ProposalSpec("annotate", ("annotated",)),
    # 需要外部见证的大额入账：初审通过后进 PENDING，等 auditor 的回执
    "attested_deposit": ProposalSpec(
        "attested_deposit",
        ("deposited",),
        receipt_kind="attestation",
        receipt_binds=("account", "amount", "attested_by"),
    ),
    # 记忆写入：读者由 audience 声明；闸门保证读者能看见全部源证据
    "record_memory": ProposalSpec(
        "record_memory",
        ("memory_written",),
        audience_field="audience",
        mirrors_evidence=True,
    ),
}


# ---------------------------------------------------------------- 哈希与序列化
def to_dict(state: LedgerState) -> dict[str, Any]:
    """进入哈希域的形态。与 `LedgerState` 的字段一一对应，别在这里加派生字段。"""
    return {
        "version": state.version,
        "accounts": [[name, amount] for name, amount in state.accounts],
        "notes": list(state.notes),
    }


def from_dict(raw: Mapping[str, Any]) -> LedgerState:
    """`to_dict` 的逆。反序列化属于域包，不属于内核（TDD 4.4 的结构边界）。"""
    return LedgerState(
        version=int(raw["version"]),
        accounts=tuple((str(name), int(amount)) for name, amount in raw["accounts"]),
        notes=tuple(str(text) for text in raw["notes"]),
    )


def state_hash(state: LedgerState) -> str:
    return _state_hash(to_dict(state))


# ---------------------------------------------------------------- 状态转移
def apply(state: LedgerState, event: Event) -> LedgerState:
    """纯函数状态转移。

    禁止在此处出现：datetime.now / time.time / random / os.environ / 文件 / 网络。
    违反时 `tests/test_purity.py` 会红。

    **`withdrawn` 故意允许把余额减成负数**：那是一条业务不变式（S3 拒绝），
    不是一条结构规则（apply 抛错）。把两者混在一起，影子推演就没法把
    「余额不足」和「账户不存在」区分开。
    """
    payload = event.payload
    event_type = event.type

    if event_type == "snapshot_written":
        # 事实事件只描述**日志自身**，不改变业务状态，连 version 都不推进。
        # 否则每次拍快照都会让状态指纹变一次，「快照 + 尾部」永远比「从 genesis」
        # 多走一格，两条路径永远对不上。
        return state

    if event_type == "account_opened":
        account = _require_str(payload, "account")
        if state.has_account(account):
            raise DomainError(f"账户已存在：{account!r}")
        accounts = tuple(sorted(state.accounts + ((account, 0),)))
        return LedgerState(version=event.seq, accounts=accounts, notes=state.notes)

    if event_type == "deposited":
        account = _require_str(payload, "account")
        amount = _require_int(payload, "amount")
        if not state.has_account(account):
            raise DomainError(f"账户不存在：{account!r}")
        if amount <= 0:
            raise DomainError(f"存款金额必须为正，得到 {amount}")
        accounts = tuple(
            (name, value + amount if name == account else value)
            for name, value in state.accounts
        )
        return LedgerState(version=event.seq, accounts=accounts, notes=state.notes)

    if event_type == "withdrawn":
        account = _require_str(payload, "account")
        amount = _require_int(payload, "amount")
        if not state.has_account(account):
            raise DomainError(f"账户不存在：{account!r}")
        if amount <= 0:
            raise DomainError(f"取款金额必须为正，得到 {amount}")
        # 注意：这里**不**检查余额。余额非负是 S3 的不变式，不是 apply 的职责。
        accounts = tuple(
            (name, value - amount if name == account else value)
            for name, value in state.accounts
        )
        return LedgerState(version=event.seq, accounts=accounts, notes=state.notes)

    if event_type == "memory_written":
        # 记忆是**读模型**，不是账本状态的一部分。
        # 恒等映射：它不推进 version，也不进入 state_hash——
        # 于是 W1 记录的账本指纹原样保留，记忆重放单独验。
        return state

    if event_type == "annotated":
        text = _require_str(payload, "text")
        return LedgerState(
            version=event.seq, accounts=state.accounts, notes=state.notes + (text,)
        )

    raise DomainError(f"未知事件类型：{event_type!r}")


# ---------------------------------------------------------------- 不变式（S3）
def invariants(state: LedgerState) -> list[str]:
    """任何**合法**状态都必须满足的谓词。返回违反项，空列表表示健康。"""
    violations: list[str] = []
    for name, amount in state.accounts:
        if amount < 0:
            violations.append(f"账户 {name!r} 余额为负：{amount}")
        if not name or len(name) > 64:
            violations.append(f"账户名长度非法（{len(name)}）：{name!r}")
    return violations


# ---------------------------------------------------------------- 感知域（S2）
def visible(event: Event, principal: Principal) -> bool:
    """谁能看见哪条事件。

    W2 的规则很简单：自己造成的事件，以及系统产生的事件。
    W5 补了一条：`reflector` 读得比谁都宽——正因为如此，它写的摘要必须逐条核对读者可见性，
    否则它就成了把 A 的私事洗成给 B 看的摘要的通道。这道检查在 Gate 的 S2 里。
    """
    if principal.id == "reflector":
        return True
    return event.actor == principal.id or event.actor == "system"


# ---------------------------------------------------------------- 提案展开（S3 之前）
def expand(
    proposal_type: str, payload: Mapping[str, Any], base_seq: int
) -> tuple[StagedChange, ...]:
    """提案 → 待提交事件。**事件类型由本函数决定，Agent 只能给参数。**"""
    spec = PROPOSAL_SPECS[proposal_type]

    if proposal_type == "open_account":
        account = _str_field(payload, "account")
        return (_stage(base_seq, spec.produces[0], {"account": account}),)

    if proposal_type == "deposit":
        account = _str_field(payload, "account")
        amount = _positive_int_field(payload, "amount")
        return (_stage(base_seq, spec.produces[0], {"account": account, "amount": amount}),)

    if proposal_type == "withdraw":
        account = _str_field(payload, "account")
        amount = _positive_int_field(payload, "amount")
        return (_stage(base_seq, spec.produces[0], {"account": account, "amount": amount}),)

    if proposal_type == "annotate":
        text = _str_field(payload, "text")
        return (_stage(base_seq, spec.produces[0], {"text": text}),)

    if proposal_type == "attested_deposit":
        account = _str_field(payload, "account")
        amount = _positive_int_field(payload, "amount")
        attested_by = _str_field(payload, "attested_by")
        return (
            _stage(
                base_seq,
                spec.produces[0],
                {"account": account, "amount": amount, "attested_by": attested_by},
            ),
        )

    if proposal_type == "record_memory":
        summary = _str_field(payload, "summary")
        audience = _str_field(payload, "audience")
        subject = _str_field(payload, "subject")
        replaces = payload.get("replaces", [])
        if not isinstance(replaces, list) or any(not isinstance(x, str) for x in replaces):
            raise ProposalError("replaces 必须是字符串数组")
        return (
            _stage(
                base_seq,
                spec.produces[0],
                {
                    "memory_id": f"mem_{base_seq + 1:08d}",
                    "subject": subject,
                    "audience": audience,
                    "summary": summary,
                    "replaces": list(replaces),
                    "evidence": [],  # 由闸门用 proposal.evidence 覆盖（mirrors_evidence）
                },
            ),
        )

    raise ProposalError(f"没有为 {proposal_type!r} 定义展开规则")


def _stage(base_seq: int, event_type: str, payload: Mapping[str, Any]) -> StagedChange:
    return StagedChange(seq=base_seq + 1, type=event_type, payload=dict(payload))


# ---------------------------------------------------------------- 字段校验
def _str_field(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise ProposalError(f"字段 {key!r} 必须是非空 str")
    return value


def _positive_int_field(payload: Mapping[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProposalError(f"字段 {key!r} 必须是 int")
    if value <= 0:
        raise ProposalError(f"字段 {key!r} 必须为正，得到 {value}")
    return value


def _require_str(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise DomainError(f"字段 {key!r} 必须是 str，得到 {type(value).__name__}")
    return value


def _require_int(payload: Mapping[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(f"字段 {key!r} 必须是 int，得到 {type(value).__name__}")
    return value


# ---------------------------------------------------------------- 便利
def total_balance(state: LedgerState) -> int:
    return sum(amount for _, amount in state.accounts)


def run(events: Sequence[Event], start: LedgerState = GENESIS) -> LedgerState:
    """给一段事件，出终态。不经过存储层，黄金向量用。"""
    state = start
    for event in events:
        state = apply(state, event)
    return state


# ---------------------------------------------------------------- 任务与必需证据（W3）
#
# 这一节回答一个问题：**这次任务必须引用哪些历史事实？**
# 判断权在领域包，因为它只有它知道「余额构成」和「第一笔存款」分别意味着什么。
#
# 但它只能从 `view` 里判断，而 view 已经按感知域过滤过——
# 于是「看不见的事实」不会以 ID 的形式泄露出来，只会变成「证据不足」。

TASK_KINDS = frozenset(
    {"open_account", "top_up", "explain_balance", "recall_note", "withdraw_account"}
)


def resolve_task(kind: str, **params: Any) -> ResolvedTask:
    """请求方给 (类型, 参数)，这里归一化成领域包能处理的东西。"""
    if kind not in TASK_KINDS:
        raise ProposalError(f"未知任务类型：{kind!r}")
    return ResolvedTask(kind=kind, params=dict(params))


def required_evidence(task: ResolvedTask, view: EvidenceView) -> EvidenceRequirement:
    """必需证据：由任务 + 当前可见事实共同决定。

    三种结果，语义必须分清：

        EvidenceResolved(∅)      —— 任务确实不需要历史证据（如开户）
        EvidenceResolved({...})  —— 解析成功，这些事件必须原样带上
        EvidenceInsufficient     —— 解析不出来，**装配必须停下**

    第三种不是错误，是一个诚实的回答。用不完整的历史凑出「余额构成」，
    会得到一个看起来很像真的、但是错的答案——那比拒绝危险得多。
    """
    account = task.params.get("account")
    if not isinstance(account, str) or not account:
        return EvidenceInsufficient("任务参数缺少 account")

    if task.kind == "open_account":
        return EvidenceResolved(frozenset(), "开户不需要引用任何历史事件")

    opened = _find_account_opened(view, account)

    if task.kind == "top_up":
        deposits = _deposits_of(view, account)
        if not deposits:
            return EvidenceInsufficient(f"账户 {account!r} 没有可见的存款记录")
        return EvidenceResolved(frozenset({deposits[0].event_id}), "补第一笔存款需要定位到最早那笔")

    if task.kind == "explain_balance":
        if opened is None:
            return EvidenceInsufficient(f"账户 {account!r} 的开户事件不可见，无法界定「全部历史」")
        gap = view.hidden_gap(since_seq=opened.seq, event_types=ACCOUNT_EVENT_TYPES)
        if gap is not None:
            start, end, count = gap
            return EvidenceInsufficient(
                f"seq {start}–{end} 有 {count} 条不可见事件夹在账户历史中，"
                "「余额构成」无法在不完整的历史上成立",
                missing=tuple(str(seq) for seq in range(start, min(end, start + 2) + 1)),
            )
        deposits = _deposits_of(view, account)
        if not deposits:
            return EvidenceInsufficient(f"账户 {account!r} 没有可见的存款记录")
        return EvidenceResolved(
            frozenset(event.event_id for event in deposits), f"逐笔列出 {len(deposits)} 笔存款"
        )

    if task.kind == "recall_note":
        nth = task.params.get("nth", 1)
        if not isinstance(nth, int) or nth < 1:
            return EvidenceInsufficient("参数 nth 必须是正整数")
        notes = view.of_type("annotated")
        if len(notes) < nth:
            return EvidenceInsufficient(f"只可见 {len(notes)} 条备注，不够第 {nth} 条")
        return EvidenceResolved(frozenset({notes[nth - 1].event_id}), f"定位第 {nth} 条备注")

    if task.kind == "withdraw_account":
        deposits = _deposits_of(view, account)
        if not deposits:
            return EvidenceInsufficient(f"账户 {account!r} 没有可见的存款记录，无法核对余额来源")
        return EvidenceResolved(frozenset({deposits[-1].event_id}), "取款需要最近一笔入账作为余额依据")

    return EvidenceInsufficient(f"没有为任务 {task.kind!r} 定义证据规则")


def _find_account_opened(view: EvidenceView, account: str) -> Event | None:
    for event in view.of_type("account_opened"):
        if event.payload.get("account") == account:
            return event
    return None


def _deposits_of(view: EvidenceView, account: str) -> tuple[Event, ...]:
    return tuple(
        event for event in view.of_type("deposited") if event.payload.get("account") == account
    )


# ---------------------------------------------------------------- 渲染（Composer 调用）
_RENDER = {
    "account_opened": lambda payload: f"开户 {payload.get('account')}",
    "deposited": lambda payload: f"存入 +{payload.get('amount')} → {payload.get('account')}",
    "withdrawn": lambda payload: f"取出 -{payload.get('amount')} → {payload.get('account')}",
    "annotated": lambda payload: f"备注：{payload.get('text')}",
}


def render_event(event: Event) -> str:
    body = _RENDER.get(event.type, lambda payload: str(dict(payload)))(event.payload)
    return f"[{event.event_id}] {body}"


_TASK_TEXT = {
    "open_account": "为 {account} 开一个账户。",
    "top_up": "把 {account} 的第一笔存款补到 {target}，告诉我需要追加多少。",
    "explain_balance": "说明 {account} 当前余额是怎么构成的，逐笔列出所有存款。",
    "recall_note": "第 {nth} 条备注写的是什么？",
    "withdraw_account": "从 {account} 取款 {amount}。",
}


def render_task(task: ResolvedTask) -> str:
    template = _TASK_TEXT.get(task.kind, "{account}")
    try:
        return template.format(**task.params)
    except (KeyError, IndexError):
        return f"{task.kind} {dict(task.params)}"


def authority_text(principal: Principal) -> str:
    allowed = sorted(AUTHORITY.get(principal.id, frozenset()))
    if not allowed:
        return f"主体 {principal.id}；没有任何提案权限。"
    return f"主体 {principal.id}；允许的提案类型：" + "、".join(allowed)


def state_text(state: LedgerState) -> str:
    balances = "，".join(f"{name}={amount}" for name, amount in state.accounts) or "（无账户）"
    return f"当前余额：{balances}；备注 {len(state.notes)} 条。"


# ---- 起点自检：常量漂移必须当场炸，不能等到三个月后 ----
_ACTUAL_GENESIS_HASH = _state_hash(to_dict(GENESIS))
if _ACTUAL_GENESIS_HASH != GENESIS_STATE_HASH:
    raise RuntimeError(
        "GENESIS_STATE_HASH 与当前规范化规则不符：\n"
        f"  常量：{GENESIS_STATE_HASH}\n"
        f"  实算：{_ACTUAL_GENESIS_HASH}\n"
        "要么是规范化规则被改了（应递增 HASH_VERSION 并重新发布锚点），"
        "要么是 GENESIS 被改了（那是改架构）。"
    )
