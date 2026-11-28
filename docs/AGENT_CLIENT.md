# AI 子窗口操作日志 V1 Python 客户端

`examples/agent_client.py` 是不依赖第三方包的标准库客户端，直接使用 HTTP Bearer 调用 OpenAPI V1 的 Agent 接口。它只新增客户端示例、测试和本说明，不改变 Agent 服务、迁移或现有示例。

## 安全边界

- API 地址从环境变量 `AGENT_LOG_BASE_URL` 读取；Bearer token 从 `AGENT_LOG_TOKEN` 读取。token 不写入源码、输出、请求日志或离线队列。也可以在程序内传入 token，但生产代码应优先由受控环境注入。
- 客户端会在创建时拒绝非 HTTPS 的远程地址；仅允许 `localhost`、`127.0.0.1` 和 `[::1]` 使用 HTTP 作本地开发。地址不得包含 URL 用户名/密码、query 或 fragment。
- 客户端拒绝跟随所有 HTTP 重定向；3xx 会作为 HTTP 错误返回，避免 Bearer token 被转发到重定向目标。
- `enroll()` 和 `claim()` 的 enrollment key/invite code 只作为本次内存请求参数使用，客户端不自动保存；调用方不得把它们打印或写日志。
- 操作只允许 OpenAPI `OperationFields` 的字段：`operation_type`、`status`、`error_category`、`summary`、`target`、时间字段、关联 UUID 和 `details`。未知字段会被拒绝。
- 客户端在入队前会对常见 Bearer/JWT/密钥前缀、疑似卡号及名字包含 `token`、`password`、`secret`、`api_key`、`cookie` 等的 details 字段尽量脱敏。脱敏不是安全许可：严禁写入提示词、对话正文、密码、API key、验证码、卡号、enrollment key 或 token。
- 网络异常、HTTP 5xx，以及单条写入收到空/null 或无法解析的 2xx 响应时可自动入队；这些响应无法确认服务端是否已提交，因此只持久化等待后续显式补报，不在当前调用中自动重试。HTTP 4xx 不自动入队并继续抛给调用方。服务端仍是最终校验和脱敏方，部署前必须补齐逐 `operation_type` 的 details 白名单（当前 OpenAPI 明确列为缺口）。

## 启动与直接调用

```bash
export AGENT_LOG_BASE_URL='https://api.example.invalid'
export AGENT_LOG_TOKEN='swt_...'       # 仅环境注入，不要 echo 或记录
python - <<'PY'
import sys
sys.path.insert(0, 'examples')
from agent_client import AgentClient

client = AgentClient(queue_path='/var/lib/agent-log/outbox.json')
print(client.me())                         # 只打印非秘密业务结果
client.heartbeat('working', '处理文档索引')
client.write_operation(
    {'operation_type': 'search', 'status': 'succeeded',
     'summary': '查询项目文档', 'target': 'docs.example.invalid'},
    'stable-operation-key-001',
)
PY
```

注册和邀请领取与 OpenAPI 一致：`enroll(enrollment_key, display_name, kind, external_ref=None)` 调用 `POST /v1/agent/registration/enroll`，`claim(invite_code)` 调用 `POST /v1/agent/registration/claim`。服务端返回的 `access_token` 只在内存结果中交给调用方；客户端不替调用方持久化 token。pending 子窗口在服务端批准前不能心跳或写日志。

`me()`、`heartbeat(status, current_task=None)` 分别调用 `/v1/agent/me`、`/v1/agent/heartbeat`。单条 `write_operation(fields, idempotency_key)` 调用 `/v1/agent/operations`，请求体仅包含操作字段，幂等键只通过 `Idempotency-Key` header 发送；成功响应是服务端的 `accepted` 或 `replayed`。网络失败、5xx，或无法确认结果的空/null/格式错误 2xx，且 `queue_on_failure=True` 时返回本地结果 `{"result":"queued"}`，然后把同一键和同一字段持久化；不自动在当前调用中重发。4xx（包括验证、认证、冲突）直接报错，`queue_on_failure=False` 时失败继续抛给调用方。

## 离线队列

指定 `queue_path` 后可显式调用 `queue_operation(fields, idempotency_key)`。队列文件为 JSON，内容只有版本号和脱敏操作项，不包含 token、enrollment key 或 invite code。相同幂等键和相同字段不会重复入队；相同键但字段不同会报错并保留原项，不能通过改内容复用键。

队列写入使用同目录临时文件、`fsync`、`os.replace` 原子替换，并将队列及 POSIX 锁文件设为 `0600`。同一窗口内并发访问由 `fcntl.flock(LOCK_EX)` 保护；这是 POSIX 实现，Windows 不在本版本支持范围。队列所在磁盘仍需由部署方保护、备份和设置合理配额。

```python
result = client.flush_queue()
# {'sent': 3, 'accepted': 1, 'replayed': 0,
#  'conflict': 1, 'invalid': 1, 'retained': 2}
```

`flush_queue()` 使用 `/v1/agent/operations/batch`，每批最多 100 项。`accepted` 和 `replayed` 逐项移除；`conflict` 与 `invalid` 逐项保留，并在返回值中明确计数，方便人工修复但不得复用冲突键。网络/超时错误返回 `offline`；HTTP 5xx 返回 `server_error`，4xx 返回 `http_error`；两类 HTTP 错误都会原样保留全部未确认项，等待调用方显式重试。请求级认证错误不会假装成功。服务端按数组顺序独立处理，因此允许部分成功。

## 测试

从仓库根目录执行：

```bash
python -m unittest discover -s tests -p 'test_agent_client.py' -v
# 或
python tests/test_agent_client.py -v
```

测试使用进程内 `ThreadingHTTPServer`，不依赖网络成功或真实 token，覆盖离线→上线批量补报、部分成功、冲突/无效保留、秘密不入队列、同键幂等、单条请求体不携带幂等键及基本 POSIX 加锁/权限，并验证 5xx 后显式重放使用同一幂等键与 payload、4xx 不入队。v1.2.0 公开客户端专属测试为 14/14；这些测试不连接生产 API。

## 上线前缺口与边界

1. 当前 OpenAPI 对 `details` 只规定对象边界和 8 KiB 上限，未提供逐 `operation_type` 白名单；服务端部署前必须完成并执行白名单，不能把本客户端的尽力脱敏当成白名单。
2. token 生命周期、轮换、撤销、pending 审批和服务端权限由 Agent 服务负责；客户端不会自动刷新或保存凭证。
3. 客户端不实现 TLS 证书策略、代理、重试退避、加密队列或跨进程分布式锁。生产环境应使用 HTTPS、受控文件系统、磁盘加密/备份策略、队列配额和外层监控；必要时在上层实现退避。
4. 队列项在 HTTP 请求发出但响应丢失时可能再次发送，这是设计上的幂等重放；服务端必须正确执行同窗口同键规则。过期清理后服务端不保证永久找回旧幂等键，调用方应及时补报并永不复用键。
5. 本客户端不输出请求日志；若宿主应用启用网络库/反向代理日志，必须另行确认其不会记录 `Authorization`、请求体中的敏感值或 enrollment/invite 参数。
