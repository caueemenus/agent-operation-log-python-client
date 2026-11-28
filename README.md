# AI 子窗口操作日志 V1 Python 客户端

这是用于调用 Agent 操作日志 V1 API 的 Python 标准库客户端，包含离线队列、自动化测试、客户端使用说明和完整引导提示词。管理员控制台、服务端源码、真实数据和密钥不在本仓库中。

v1.2.0 起，单条写入遇 HTTP 5xx 会使用原幂等键进入本地队列，等待显式补报；详见 [CHANGELOG](CHANGELOG.md) 和[客户端指南](docs/AGENT_CLIENT.md)。

- [客户端安装、配置、安全边界与调用说明](docs/AGENT_CLIENT.md)
- [完整客户端引导提示词](docs/CLIENT_ONBOARDING_PROMPT.md)

客户端测试使用 Python 标准库，可在 POSIX 环境从仓库根目录运行：

```bash
python -m unittest discover -s tests -p 'test_agent_client.py' -v
```
