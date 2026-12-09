# M4 容器独立复验

2026-12-09 在 Windows 上用 Docker Desktop 的 Linux/amd64 引擎独立复跑。Docker CLI 和 Engine 都是 29.1.3，Compose 为 2.40.3-desktop.1。

```powershell
docker version --format 'client={{.Client.Version}} engine={{.Server.Version}} os={{.Server.Os}} arch={{.Server.Arch}}'
docker compose version --short
python -X utf8 deploy/verify_ops.py --port 18084 --sessions 20
```

测试临时项目将端口绑定到 `127.0.0.1`，在待审和入账后各执行一次 `docker compose up --force-recreate --no-build`。同一 SQLite 卷保留 SSE 会话追踪、待审票据与已入账事件。脚本确认重复提交返回原票据，重新读取入账事件后成功冲正。21 个会话合计产生 42 条业务事件。脚本退出码为 `0`，结束后确认测试项目容器、卷、网络和镜像标签均已清除。[复跑脚本](../deploy/verify_ops.py)

| 镜像 | 本次构建记录 |
|---|---|
| Python 基础镜像 | `python:3.13.12-slim-bookworm@sha256:a58daefb915e1e03ad48f3ca4df8832065412c5c35cacb9d39f4229184de12b6` |
| 应用镜像标签 | `arbiter-ops-check-2295ae027b2b-ops:latest` |
| 应用镜像 manifest | `sha256:a1a3f75bad3ead30bfd701bdfcfd38a18d4db9fc19daaf9c3b800ba6ba7c025d` |
| 应用镜像 manifest list | `sha256:2e28d7b2fe95eec063b0fa44ab0f317a230f087a545e64ddc610857839dbd7c2` |

脚本输出

```json
{
  "runtime": "compose",
  "restart_smoke": "passed",
  "measured_full_sessions": 20,
  "full_session_client_median_ms": 51.029,
  "full_session_client_max_ms": 88.389,
  "measured_chat_requests_including_smoke": 21,
  "chat_service_median_ms": 5.285,
  "chat_service_max_ms": 7.255,
  "external_tokens_per_session": 0
}
```

整会话延迟是客户端观测的四次 HTTP 往返，样本为重建流程之外的 20 次会话。`/chat` 延迟取服务端追踪，包含重建冒烟会话。容器验收使用脚本化模型响应。[M4 验收定义](OPS-AGENT-SPEC.md#7-实现顺序与验收)

Docker Desktop 启动前处于关闭状态。验收资源清理后，普通停止请求超时，随后用 Docker CLI 的 `stop --force` 恢复至关闭状态。
