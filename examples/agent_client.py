"""标准库 AI 子窗口操作日志 V1 客户端。

只使用 Python 标准库；不会打印或记录 token。队列文件仅保存脱敏后的允许操作字段。
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any, Iterator


_ALLOWED_FIELDS = {
    "operation_type", "status", "error_category", "summary", "target",
    "started_at", "ended_at", "correlation_id", "parent_operation_id", "details",
}
_SECRET_KEY = re.compile(r"(?:token|secret|password|passwd|api[_-]?key|authorization|cookie|credential|enrollment|invite|bearer)", re.I)
_SECRET_VALUE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]+|(?:sk|pk|rk)[_-][A-Za-z0-9_-]{8,}|(?:swe|swi|swt)_[A-Za-z0-9_-]{8,}|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|\b\d{13,19}\b)",
    re.I,
)


class AgentClientError(RuntimeError):
    """客户端或 HTTP 错误；字符串中不包含认证材料。"""


class AgentHTTPError(AgentClientError):
    def __init__(self, status: int, detail: str = "") -> None:
        self.status = status
        self.detail = detail[:500]
        super().__init__(f"HTTP {status}: {self.detail or 'request failed'}")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail closed: never forward request headers to a redirect destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _SECRET_VALUE.sub("[REDACTED]", value)
    if isinstance(value, list):
        return [_redact(x) for x in value]
    if isinstance(value, dict):
        return {k: "[REDACTED]" if _SECRET_KEY.search(str(k)) else _redact(v) for k, v in value.items()}
    return value


def _operation(fields: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise ValueError("operation fields must be an object")
    unknown = set(fields) - _ALLOWED_FIELDS
    if unknown:
        raise ValueError(f"unsupported operation fields: {', '.join(sorted(unknown))}")
    clean = _redact(copy.deepcopy(fields))
    if not clean.get("operation_type") or not clean.get("status") or not clean.get("summary"):
        raise ValueError("operation_type, status and summary are required")
    if clean["status"] == "failed" and not clean.get("error_category"):
        raise ValueError("failed operations require error_category")
    if clean["status"] != "failed" and "error_category" in clean:
        raise ValueError("error_category is only allowed for failed operations")
    if "details" in clean and clean["details"] is not None and not isinstance(clean["details"], dict):
        raise ValueError("details must be an object")
    return clean


def _validated_base_url(value: str) -> str:
    base = value.strip().rstrip("/")
    if not base or any(char.isspace() for char in base):
        raise ValueError("AGENT_LOG_BASE_URL must be a valid HTTPS URL")
    try:
        parsed = urlsplit(base)
        host = parsed.hostname
        parsed.port  # Trigger validation for malformed ports.
    except ValueError:
        raise ValueError("AGENT_LOG_BASE_URL must be a valid HTTPS URL") from None
    if not host or parsed.username is not None or parsed.password is not None:
        raise ValueError("AGENT_LOG_BASE_URL must not contain URL credentials")
    if "?" in base or "#" in base or parsed.query or parsed.fragment:
        raise ValueError("AGENT_LOG_BASE_URL must not contain a query or fragment")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return base
    if scheme == "http" and host.lower() in {"localhost", "127.0.0.1", "::1"}:
        return base
    raise ValueError("AGENT_LOG_BASE_URL must use HTTPS except on localhost loopback")


class AgentClient:
    """直接调用 V1 Agent API，并提供一个安全的持久离线队列。"""

    def __init__(self, base_url: str | None = None, token: str | None = None,
                 queue_path: str | os.PathLike[str] | None = None, timeout: float = 15.0) -> None:
        raw_base_url = base_url if base_url is not None else os.environ.get("AGENT_LOG_BASE_URL", "")
        if not raw_base_url.strip():
            raise ValueError("AGENT_LOG_BASE_URL is required")
        self.base_url = _validated_base_url(raw_base_url)
        self.token = token if token is not None else os.environ.get("AGENT_LOG_TOKEN")
        self.timeout = timeout
        self.queue_path = Path(queue_path) if queue_path else None
        if self.queue_path:
            self.queue_path.parent.mkdir(parents=True, exist_ok=True)

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None, auth: bool = True,
                 uncertain_write: bool = False) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        hdrs = {"Accept": "application/json"}
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        if auth:
            if not self.token:
                raise ValueError("AGENT_LOG_TOKEN is required for this operation")
            hdrs["Authorization"] = f"Bearer {self.token}"
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.base_url + path, data=data, headers=hdrs, method=method)
        try:
            opener = urllib.request.build_opener(_NoRedirectHandler())
            with opener.open(req, timeout=self.timeout) as response:
                raw = response.read()
                try:
                    payload = json.loads(raw) if raw else None
                except (ValueError, UnicodeError):
                    if uncertain_write:
                        raise AgentClientError("successful write response was not valid JSON") from None
                    raise
                return response.status, payload
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
                detail = payload.get("detail", payload.get("title", "")) if isinstance(payload, dict) else ""
            except Exception:
                detail = ""
            raise AgentHTTPError(exc.code, _redact(str(detail))) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise AgentClientError(f"network request failed: {type(exc).__name__}") from None

    def enroll(self, enrollment_key: str, display_name: str, kind: str,
               external_ref: str | None = None) -> Any:
        body = {"enrollment_key": enrollment_key, "display_name": display_name, "kind": kind}
        if external_ref is not None:
            body["external_ref"] = external_ref
        return self._request("POST", "/v1/agent/registration/enroll", body, auth=False)[1]

    def claim(self, invite_code: str) -> Any:
        return self._request("POST", "/v1/agent/registration/claim", {"invite_code": invite_code}, auth=False)[1]

    def me(self) -> Any:
        return self._request("GET", "/v1/agent/me")[1]

    def heartbeat(self, status: str, current_task: str | None = None) -> Any:
        body: dict[str, Any] = {"status": status}
        if current_task is not None:
            body["current_task"] = _redact(current_task)
        return self._request("POST", "/v1/agent/heartbeat", body)[1]

    def write_operation(self, fields: dict[str, Any], idempotency_key: str,
                        queue_on_failure: bool = True) -> Any:
        item = self._queue_item(fields, idempotency_key)
        try:
            operation = {k: v for k, v in item[1].items() if k != "idempotency_key"}
            result = self._request("POST", "/v1/agent/operations", operation,
                                   {"Idempotency-Key": idempotency_key}, uncertain_write=True)[1]
            if result is None:
                raise AgentClientError("successful write response was empty or null")
            return result
        except AgentHTTPError as exc:
            # A 5xx can arrive after the server committed the write. Persist the
            # same idempotency key for a later explicit replay, never inline retry.
            if not 500 <= exc.status <= 599 or not queue_on_failure:
                raise
            self._enqueue_item(*item)
            return {"result": "queued", "idempotency_key": idempotency_key}
        except AgentClientError:
            if not queue_on_failure:
                raise
            self._enqueue_item(*item)
            return {"result": "queued", "idempotency_key": idempotency_key}

    def queue_operation(self, fields: dict[str, Any], idempotency_key: str) -> None:
        self._enqueue_item(*self._queue_item(fields, idempotency_key))

    def _queue_item(self, fields: dict[str, Any], key: str) -> tuple[str, dict[str, Any]]:
        if not isinstance(key, str) or not 1 <= len(key) <= 128:
            raise ValueError("idempotency_key must be 1..128 characters")
        if _SECRET_VALUE.search(key):
            raise ValueError("idempotency_key must not contain secrets")
        return key, {"idempotency_key": key, **_operation(fields)}

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        if not self.queue_path:
            raise ValueError("queue_path is required for offline queue operations")
        lock_path = Path(str(self.queue_path) + ".lock")
        lock_path.touch(mode=0o600, exist_ok=True)
        os.chmod(lock_path, 0o600)
        with lock_path.open("r+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _read_queue(self) -> list[dict[str, Any]]:
        if not self.queue_path or not self.queue_path.exists():
            return []
        try:
            obj = json.loads(self.queue_path.read_text(encoding="utf-8"))
            if not isinstance(obj, dict) or obj.get("version") != 1 or not isinstance(obj.get("items"), list):
                raise ValueError("invalid offline queue structure")
            items = obj["items"]
            if any(not isinstance(item, dict) or not isinstance(item.get("idempotency_key"), str) for item in items):
                raise ValueError("invalid offline queue item")
            return items
        except (OSError, ValueError) as exc:
            raise AgentClientError("offline queue is unreadable") from exc

    def _write_queue(self, items: list[dict[str, Any]]) -> None:
        assert self.queue_path is not None
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{self.queue_path.name}.", dir=self.queue_path.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump({"version": 1, "items": items}, out, ensure_ascii=False, separators=(",", ":"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, self.queue_path)
            os.chmod(self.queue_path, 0o600)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp)

    def _enqueue_item(self, key: str, item: dict[str, Any]) -> None:
        with self._locked():
            items = self._read_queue()
            for old in items:
                if old.get("idempotency_key") == key:
                    if old != item:
                        raise AgentClientError("queue idempotency conflict; item retained")
                    return
            items.append(item)
            self._write_queue(items)

    def flush_queue(self) -> dict[str, Any]:
        """按最多 100 项批量补报；accepted/replayed 移除，其余逐项保留。"""
        with self._locked():
            items = self._read_queue()
            summary = {"sent": 0, "accepted": 0, "replayed": 0, "conflict": 0, "invalid": 0, "retained": len(items)}
            while items:
                batch = items[:100]
                try:
                    result = self._request("POST", "/v1/agent/operations/batch", {"operations": batch})[1]
                except AgentHTTPError as exc:
                    summary["server_error" if 500 <= exc.status <= 599 else "http_error"] = exc.status
                    break
                except AgentClientError:
                    summary["offline"] = True
                    break
                statuses = {r.get("index"): r for r in result.get("results", [])}
                keep = []
                for idx, item in enumerate(batch):
                    row = statuses.get(idx, {})
                    state = row.get("result")
                    summary["sent"] += 1
                    if state in ("accepted", "replayed"):
                        summary[state] += 1
                    else:
                        summary[state if state in ("conflict", "invalid") else "invalid"] += 1
                        keep.append(item)
                items = keep + items[100:]
                summary["retained"] = len(items)
                self._write_queue(items)
                if keep:
                    # 保留冲突/无效项，避免重复提交同一批并明确反馈。
                    break
            return summary
