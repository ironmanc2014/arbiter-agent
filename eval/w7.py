"""运行两个领域的 W7 共用评测夹具。"""

from __future__ import annotations

import json

from arbiter.tokenizer import default_counter

from .harness import run_fixture
from .w7_fixtures import FIXTURES


def main() -> int:
    counter = default_counter()
    domains = {name: run_fixture(fixture, counter) for name, fixture in FIXTURES.items()}
    report = {"scope": "scripted_fixtures", "domains": domains}
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return int(not all(check["passed"] for domain in domains.values() for check in domain.values()))


if __name__ == "__main__":
    raise SystemExit(main())

