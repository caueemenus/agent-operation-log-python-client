# Changelog

## v1.0.0 — 2026-11-28

- 首个稳定版：提供 Python 标准库客户端，支持子窗口登记/领取、身份查询、heartbeat、单条与批量操作上报，以及离线队列补报。
- 安全边界：远程 API 仅允许 HTTPS；HTTP 仅允许 localhost/loopback；拒绝 URL 凭据、query、fragment 和所有 HTTP 重定向，避免 Bearer token 被转发。
- 附客户端使用指南和完整引导提示词。
- 验收：客户端本地单测 10/10 通过，使用进程内 mock；未连接生产 API、未写入生产数据。
