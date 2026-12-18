"""Public Colab diagnostics. Upstream messages, identifiers, tokens and URLs are never echoed."""
from __future__ import annotations

import json
from typing import Any

import httpx

from .auth import ProviderError

# Only these known literals can be displayed; even a regex-valid token is still a secret.
_GROUPS = {
    "permission": {"DENYLISTED", "PERMISSION_DENIED", "ACCESS_DENIED", "UNAUTHENTICATED",
                   "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "INSUFFICIENT_PERMISSIONS", "INSUFFICIENT_SCOPE",
                   "FORBIDDEN", "TERMS_NOT_ACCEPTED", "TOS_NOT_ACCEPTED", "SERVICE_DISABLED",
                   "ACCESS_NOT_CONFIGURED", "accessNotConfigured", "insufficientPermissions", "authError"},
    "quota": {"RESOURCE_EXHAUSTED", "QUOTA_DENIED", "QUOTA_DENIED_REQUESTED_VARIANTS",
              "QUOTA_EXCEEDED", "RATE_LIMIT_EXCEEDED", "quotaExceeded", "rateLimitExceeded",
              "userRateLimitExceeded", "dailyLimitExceeded"},
    "concurrent": {"TOO_MANY_ASSIGNMENTS", "CONCURRENT_ASSIGNMENT_LIMIT",
                   "TOO_MANY_RUNTIMES", "CONCURRENT_LIMIT_EXCEEDED"},
    "hardware": {"GPU_UNAVAILABLE", "ACCELERATOR_UNAVAILABLE", "NO_CAPACITY", "OUT_OF_CAPACITY",
                 "INSUFFICIENT_CAPACITY", "REQUESTED_ACCELERATOR_UNAVAILABLE"},
    "format": {"INVALID_ARGUMENT", "INVALID_REQUEST", "BAD_REQUEST", "FAILED_PRECONDITION", "badRequest"},
    "temporary": {"CAPACITY", "UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED", "backendError"},
    "success": {"SUCCESS", "OK"},
}
_KIND = {value: name for name, values in _GROUPS.items() for value in values}
_HINT = {
    "permission": "账号或客户端未获授权；请核对登录账号、Colab 条款与授权范围。",
    "quota": "Google 拒绝本次配额申请；请检查账号配额或更换显卡。",
    "concurrent": "Google 拒绝并发实例申请，请在网页版核对正在运行的会话；不会自动释放其他实例。",
    "hardware": "所选算力当前不可用；可换卡或稍后重试。",
    "format": "Google 拒绝请求参数或前置条件。",
    "temporary": "Google 服务暂时无法完成请求；这不等于已确认无卡。",
}
# Generic human-readable messages may include PII. Classify, never return those strings.
_PHRASES = (
    ("insufficient authentication scopes", "permission"), ("insufficient permission", "permission"),
    ("terms of service", "permission"), ("concurrent", "concurrent"), ("too many assignments", "concurrent"),
    ("quota", "quota"), ("out of capacity", "hardware"), ("no available gpu", "hardware"),
    ("invalid argument", "format"),
)


def google_json(response: httpx.Response) -> Any:
    raw = response.text
    if raw.startswith(")]}'"):
        raw = raw.partition("\n")[2]
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        raise ProviderError("Google 返回了无法识别的响应。") from None


class GoogleError(ProviderError):
    def __init__(self, message: str, status: int, *, retryable: bool, ambiguous: bool = False,
                 unexplained_503: bool = False):
        super().__init__(message, status_code=status)
        self.retryable = retryable
        self.ambiguous = ambiguous
        self.unexplained_503 = unexplained_503


def checked_error(data: Any, status: int, *, check_outcome: bool) -> GoogleError | None:
    raw = data if isinstance(data, dict) else {}
    error = raw.get("error")
    nested = error if isinstance(error, dict) else {}
    outcome = raw.get("outcome", nested.get("outcome"))
    has_outcome = outcome is not None
    if status < 400 and not (check_outcome and (error or (has_outcome and outcome not in ("SUCCESS", "OK")))):
        return None
    codes = []
    kinds = []
    def field(label, val):
        if isinstance(val, str) and val in _KIND:
            text = f"{label}={val}"
            if text not in codes:
                codes.append(text)
            kinds.append(_KIND[val])
        elif val is not None and label in ("outcome", "reason"):
            label = f"{label}=未识别（已隐藏）"
            if label not in codes:
                codes.append(label)

    field("outcome", outcome)
    field("reason", raw.get("reason"))
    field("status", raw.get("status"))
    field("reason", nested.get("reason"))
    field("status", nested.get("status"))
    if isinstance(error, str) and error in _KIND:
        field("error", error)
    for key in ("errors", "details"):
        items = nested.get(key)
        if isinstance(items, list):
            for row in items[:8]:
                if isinstance(row, dict):
                    field("reason", row.get("reason"))
    for msg in (raw.get("message"), nested.get("message"), error):
        if isinstance(msg, str):
            for phrase, category in _PHRASES:
                if phrase in msg[:2048].casefold():
                    kinds.append(category)
                    break

    terminal = next((x for x in kinds if x not in ("success", "temporary")), None)
    # An unknown explicit outcome cannot authorize a retry or a successful connection.
    unknown_outcome = has_outcome and (not isinstance(outcome, str) or outcome not in _KIND)
    kind = terminal or ({401:"permission", 403:"permission", 412:"concurrent", 429:"quota",
                         400:"format", 502:"temporary", 503:"temporary", 504:"temporary"}.get(status))
    retryable = status in (502, 503, 504) and not terminal and not unknown_outcome
    hint = _HINT.get(kind, "Google 未确认请求；请核对账号与运行时状态。")
    labels = "，".join([f"HTTP {status}", *codes])
    return GoogleError(f"Google Colab：{hint}（{labels}）", status if status >= 400 else 409,
                       retryable=retryable, unexplained_503=status == 503 and retryable and not has_outcome)
