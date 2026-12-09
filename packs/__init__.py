"""域包（domain pack）。

按 TDD 4.1，一个 pack 只提供八样声明：状态、事件、apply、不变式、权限、
提案、工具、真值判据。**W1 只需要前三样**，其余在 W2 随 Gate 一起引入。

依赖方向是单向的：`packs → arbiter`。内核**永不** import 本包
（`tests/test_boundary.py` 会用 grep 强制这一条，对应 TDD 4.4 的结构测试）。
"""
