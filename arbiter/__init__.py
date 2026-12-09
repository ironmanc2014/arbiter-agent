"""Arbiter 内核（W1 切片）。

W1 只做四件事，且按这个顺序做：

    事件追加  →  纯函数 apply  →  从 GENESIS_STATE 独立重放  →  快照 + 日志锚点

**刻意不存在的东西**（W2 起才有，别提前加）：
    Gate / 提案 / 权限 / 证据门禁 / 幂等 / 投影物化器 / Harness

为什么强调这一点：W1 的验收门是「100% 可重放」，不是「功能齐全」。
先让 `replay_from_genesis` 与日志锚点对上，后面所有东西才有地基。
"""

from .canonical import CanonicalError, HASH_VERSION, canon_text, payload_hash, state_hash
from .gate import Decision, Gate, ProposalError, ProposalSpec
from .kernel import Kernel
from .models import (
    Admission,
    Anchor,
    Event,
    GENESIS_CHAIN,
    Principal,
    Proposal,
    Receipt,
    Snapshot,
    StagedChange,
    Ticket,
    Verdict,
)
from .replay import checkpoint, replay_from_genesis, replay_from_snapshot
from .store import FACT_TYPES, SqliteStore, StoreError
from .verify import (
    CheckResult,
    assert_healthy,
    verify_admission_coverage,
    verify_all,
    verify_chain,
    verify_l1,
    verify_l2,
)

__all__ = [
    "Admission",
    "Anchor",
    "CanonicalError",
    "CheckResult",
    "Decision",
    "Event",
    "FACT_TYPES",
    "GENESIS_CHAIN",
    "Gate",
    "HASH_VERSION",
    "Kernel",
    "Principal",
    "Proposal",
    "ProposalError",
    "ProposalSpec",
    "Receipt",
    "Snapshot",
    "SqliteStore",
    "StagedChange",
    "StoreError",
    "Ticket",
    "Verdict",
    "assert_healthy",
    "canon_text",
    "checkpoint",
    "payload_hash",
    "replay_from_genesis",
    "replay_from_snapshot",
    "state_hash",
    "verify_admission_coverage",
    "verify_all",
    "verify_chain",
    "verify_l1",
    "verify_l2",
]

__version__ = "0.2.0-w2"
