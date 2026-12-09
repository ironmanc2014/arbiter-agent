"""子进程探测：生成 → 追加 → 两次独立重放 → 记快照 → L2 校验，结果写 JSON 文件。

为什么用文件而不是 stdout：控制台编码（cp936 / UTF-8）会把结果弄坏，
而这里要比较的正是**字节级一致**的哈希。文件是唯一可靠的通道。

参数：
    argv[1]  结果 JSON 的写出路径
    argv[2]  事件条数（默认 1000）
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def main() -> int:
    out_path = Path(sys.argv[1])
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 1_000

    try:
        from arbiter import SqliteStore, checkpoint, replay_from_genesis, verify_l2
        from bench.workload import make_events
        from packs import ledger

        with tempfile.TemporaryDirectory(prefix="arbiter-probe-") as tmp:
            store = SqliteStore(Path(tmp) / "probe.db")
            for event_type, payload in make_events(seed=42, count=count):
                store.append(event_type, payload)

            first = replay_from_genesis(store, ledger)
            second = replay_from_genesis(store, ledger)
            business_events = store.event_count()  # checkpoint 之前数，别把锚点算进去
            checkpoint(store, ledger, first)
            l2 = verify_l2(store, ledger)
            head = store.head()

            payload = {
                "ok": True,
                "count": business_events,
                "hash_genesis_1": ledger.state_hash(first),
                "hash_genesis_2": ledger.state_hash(second),
                "chain_head": head.chain if head else "",
                "l2": l2.status,
            }
            store.close()
    except BaseException:  # noqa: BLE001 - 子进程要把任何异常都带回去
        payload = {"ok": False, "error": traceback.format_exc()}

    out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
