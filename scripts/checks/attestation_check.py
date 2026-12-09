"""受控检查：为「大额入账」做一次见证前校验。

它是 S4a 的**被检查对象**。对 ledger 演练域来说是一段脚本；
对仓库域来说就是 `git apply` + `pytest`——执行器看到的都是同一件事：
一个拿退出码说话的进程。

输入：stdin 上的一段 JSON（票载载荷）
输出：退出码 0 = 通过，非 0 = 不通过（原因写 stderr）
"""

from __future__ import annotations

import json
import sys

AMOUNT_CEILING = 1000


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        print(f"载荷不是合法 JSON：{exc.msg}", file=sys.stderr)
        return 2

    problems: list[str] = []

    account = data.get("account")
    if not isinstance(account, str) or not account:
        problems.append("account 缺失或非字符串")
    elif len(account) > 64 or any(ch.isspace() for ch in account):
        problems.append(f"账户名不合规：{account!r}")

    amount = data.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int):
        problems.append("amount 必须是整数")
    elif not 1 <= amount <= AMOUNT_CEILING:
        problems.append(f"金额 {amount} 超出见证范围 1..{AMOUNT_CEILING}")

    if data.get("attested_by") != "auditor":
        problems.append(f"见证人必须是 auditor，得到 {data.get('attested_by')!r}")

    if problems:
        print("；".join(problems), file=sys.stderr)
        return 2

    print("attestation ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
