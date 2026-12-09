"""接 DeepSeek 前的预检：只花**一次**模型调用，先把「接线」和「任务」分开。

跑批一题要好几轮调用，失败时分不清是凭据错了、模型名错了，还是判分链路有问题。
这个脚本只回答四个问题：

    1. 环境变量齐不齐
    2. 端点与凭据能不能通
    3. 指定的模型名认不认
    4. json_object 模式能不能用、用量的字段名对不对

用法：

    $env:ARBITER_API_KEY = "..."
    $env:ARBITER_MODEL   = "deepseek-flash"
    $env:ARBITER_BASE_URL= "https://api.deepseek.com"
    python scripts/preflight_api.py
    python scripts/preflight_api.py --task units_vs_legacy
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from arbiter.reasoner import ModelRequest  # noqa: E402
from bench.api_transport import OpenAIChatTransport, from_env  # noqa: E402

REQUIRED = ("ARBITER_API_KEY", "ARBITER_MODEL")
OPTIONAL = ("ARBITER_BASE_URL", "ARBITER_TIMEOUT_S")


def _redact(value: str, api_key: str) -> str:
    return value.replace(api_key, "[redacted]")


class DiagnosticTransport:
    def __init__(self, transport: OpenAIChatTransport) -> None:
        self.transport = transport
        self.responses: list[dict[str, Any]] = []

    def complete(self, request: ModelRequest) -> str:
        call = {"attempt": request.attempt, "prompt_sha": request.prompt_sha}
        self.responses.append(call)
        try:
            content = self.transport.complete(request)
        except Exception as exc:
            call["error"] = f"{type(exc).__name__}: {exc}"
            raise
        call["response"] = content
        return content

    def usage_summary(self) -> dict[str, int] | None:
        return self.transport.usage_summary()


def _diagnose_task(
    key: str,
    transport: OpenAIChatTransport,
    api_key: str,
    variant: str | None = None,
) -> int:
    from bench.repo_runner import run_task
    from bench.repo_tasks import TASKS
    from bench.repo_variants import apply_variant

    task = next((task for task in TASKS if task.key == key), None)
    if task is None:
        print(f"✗ 未知任务：{key}")
        return 2
    if variant:
        try:
            task = apply_variant(task, variant)
        except KeyError as exc:
            print(f"✗ {exc}")
            return 2
        print(f"· 使用变体：{variant}（spec_sha {task.spec_sha()[:12]}）")

    diagnostic = DiagnosticTransport(transport)
    # 测试执行器启动的子进程继承环境。客户端已持有凭据。
    del os.environ["ARBITER_API_KEY"]
    try:
        record = run_task(task, transport=diagnostic)
    finally:
        os.environ["ARBITER_API_KEY"] = api_key
    task_report = asdict(record)
    task_report["model_calls"] = len(diagnostic.responses)
    task_report["model_usage"] = diagnostic.usage_summary()
    output = {"task": task_report, "responses": diagnostic.responses}
    print(_redact(json.dumps(output, ensure_ascii=False, indent=2), api_key))
    return 0 if record.status == "passed" else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="预检 API 或诊断单道仓库任务")
    parser.add_argument("--task", help="运行指定任务，输出逐轮记录和模型响应原文")
    parser.add_argument(
        "--variant", help="任务变体（见 bench/repo_variants.py，例如 empty_input 的 no_contract）"
    )
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    title = f"Arbiter · 单题诊断 · {args.task}"
    if args.variant:
        title += f" · 变体 {args.variant}"
    print(title if args.task else "Arbiter · DeepSeek 预检")
    print("=" * 64)

    missing = [name for name in REQUIRED if not os.environ.get(name)]
    if missing:
        print(f"✗ 缺少环境变量：{', '.join(missing)}")
        print("  先按文档设置，再重跑本脚本。")
        return 2
    print(f"✓ ARBITER_MODEL    {os.environ['ARBITER_MODEL']}")
    api_key = os.environ["ARBITER_API_KEY"]
    print("✓ ARBITER_API_KEY  已配置")
    for name in OPTIONAL:
        if os.environ.get(name):
            print(f"· {name} = {os.environ[name]}")

    try:
        transport = from_env()
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 构造传输层失败：{_redact(str(exc), api_key)}")
        return 2

    if args.task:
        return _diagnose_task(args.task, transport, api_key, args.variant)
    if args.variant:
        print("✗ --variant 需要配合 --task 使用")
        return 2

    request = ModelRequest(
        prompt='请只输出 JSON：{"ok": true}', prompt_sha="sha256:v1:preflight", attempt=1
    )
    try:
        text = transport.complete(request)
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        print(f"✗ 调用失败（{name}）：{_redact(str(exc), api_key)[:300]}")
        if "authentication" in str(exc).lower():
            print("  → 凭据无效：确认 ARBITER_API_KEY 是 DeepSeek 平台的 key。")
        elif "model" in str(exc).lower():
            print("  → 模型名可能不对：确认 ARBITER_MODEL 的取值。")
        elif name == "TransportTimeout":
            print("  → 超时：可调大 ARBITER_TIMEOUT_S。")
        return 1

    print(f"✓ 收到响应：{_redact(text, api_key)[:120]}")
    try:
        response = json.loads(text)
    except json.JSONDecodeError as exc:
        print(f"✗ 响应不是合法 JSON：{exc}")
        return 1
    if not isinstance(response, dict) or response.get("ok") is not True:
        print('✗ 响应缺少预期字段 {"ok": true}')
        return 1
    print("✓ 响应 JSON 与预期一致")

    summary = transport.usage_summary()
    if summary is None:
        print("· 没有调用记录（异常）")
        return 1
    print(f"· 用量：calls={summary['calls']} calls_with_usage={summary['calls_with_usage']}")
    if summary["calls_with_usage"] == 0:
        print("  ⚠️ 端点没返回 usage：用量记 null。接真实评测前要确认这是预期行为。")
    else:
        print(f"  input={summary['input_tokens']} output={summary['output_tokens']}")

    print("\n预检通过。接下来按顺序跑：")
    print('  $env:ARBITER_TRANSPORT="api"; $env:ARBITER_ONLY="calc_add"')
    print("  python scripts/w6_tasks.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
