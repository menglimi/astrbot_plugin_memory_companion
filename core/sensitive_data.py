from __future__ import annotations

"""Deterministic credential scrubber for memory storage and export boundaries."""

import re
from typing import Any, Mapping


REDACTED = "[REDACTED]"

_TOKEN_PREFIX = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{30,}|sk-[A-Za-z0-9_-]{16,}|mc_sk_[A-Za-z0-9_-]{16,})\b"
)
_JWT_TOKEN = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_CHINESE_CREDENTIAL = re.compile(
    r"(?i)((?:密码|口令|验证码|令牌|pin|passcode|token|密钥|秘钥)\s*(?:(?:是|为|is)\s*[:：=]?|[:：=])\s*)"
    r"(\"[^\"\r\n]{4,80}\"|'[^'\r\n]{4,80}'|[^\s；;，,。！？!?\r\n]{4,80})"
)
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [^-\r\n]+ PRIVATE KEY-----.*?-----END [^-\r\n]+ PRIVATE KEY-----",
    re.IGNORECASE | re.DOTALL,
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"authorization|client[_-]?secret|private[_-]?key)\b(\s*[:=]\s*)"
    r"(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;\r\n]+)"
)
_URL_CREDENTIAL = re.compile(r"(?i)(https?://[^:/\s]+:)([^@/\s]+)(@)")
_SENSITIVE_QUICK_CHECK = re.compile(
    r"(?i)(?:gh[pousr]_|github_pat_|sk-|mc_sk_|eyJ|bearer\s|https?://|-----begin |"
    r"password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"authorization|client[_-]?secret|private[_-]?key|"
    r"密码|口令|验证码|令牌|pin|passcode|token|密钥|秘钥)"
)
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_PLACEHOLDER_NON_SECRETS = frozenset(
    {
        "true",
        "false",
        "none",
        "null",
        "undefined",
        "empty",
        "unknown",
        "placeholder",
        "example",
        "string",
        "number",
        "boolean",
        "object",
        "array",
        "text",
        "value",
        "token",
        "secret",
        "password",
        "key",
        "context",
        "unit",
    }
)
_NUMERIC_SECRET_KEYWORDS = ("密码", "口令", "验证码", "pin", "passcode")
_PASSWORD_SECRET_KEYWORDS = ("密码", "口令", "passcode", "password", "passwd")
_CJK_PROSE_DEFINITION_PREFIXES = (
    "用于",
    "是指",
    "一种",
    "表示",
    "代表",
    "用来",
    "字段",
    "参数",
    "说明",
    "我的生日",
    "你的生日",
    "他的生日",
    "她的生日",
)
_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "authorization",
        "client_secret",
        "private_key",
        "credential",
        "credentials",
    }
)
_SENSITIVE_KEY_SUFFIXES = (
    "_password",
    "_passwd",
    "_api_key",
    "_access_token",
    "_refresh_token",
    "_authorization",
    "_client_secret",
    "_private_key",
    "_credential",
    "_credentials",
)


def _key_name(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def _is_sensitive_key(value: Any) -> bool:
    if type(value) is str and value.islower() and "-" not in value and value == value.strip():
        name = value
    else:
        name = _key_name(value)
    if name in _SENSITIVE_KEYS:
        return True
    return name.endswith(_SENSITIVE_KEY_SUFFIXES)


def _looks_like_secret_value(
    raw_value: str,
    *,
    structured_assignment: bool = False,
    numeric_allowed: bool = False,
    password_keyword: bool = False,
) -> bool:
    """Return True only when ``raw_value`` resembles a real credential/token, never natural prose."""
    raw_stripped = str(raw_value or "").strip()
    is_quoted = (
        len(raw_stripped) >= 2
        and raw_stripped[0] == raw_stripped[-1]
        and raw_stripped[0] in {'"', "'", "`"}
    )
    val = raw_stripped[1:-1].strip() if is_quoted else raw_stripped
    if not val or val == REDACTED or len(val) < 4:
        return False
    if any(ch.isspace() for ch in val):
        # Allow quoted multi-word passphrases / secrets on structured assignments
        # (e.g. password="correct horse battery", 密码："hello world 123") while
        # rejecting unquoted prose sentences and Chinese definition prose.
        if not (is_quoted and (structured_assignment or password_keyword)):
            return False
        if any(ch in "\r\n" for ch in val) or len(val) > 80:
            return False
        if _CJK_CHAR_RE.search(val) or not val.isascii():
            if (
                password_keyword
                and 4 <= len(val) <= 64
                and not val.startswith(_CJK_PROSE_DEFINITION_PREFIXES)
            ):
                return True
            return False
        if val.lower() in _PLACEHOLDER_NON_SECRETS:
            return False
        return True
    if _CJK_CHAR_RE.search(val) or not val.isascii():
        if (
            structured_assignment
            and password_keyword
            and 4 <= len(val) <= 32
            and not val.startswith(_CJK_PROSE_DEFINITION_PREFIXES)
        ):
            return True
        return False
    lowered = val.lower()
    if lowered in _PLACEHOLDER_NON_SECRETS:
        return False
    if val.isdigit():
        return bool(numeric_allowed)
    if structured_assignment:
        return True
    has_letter = any(ch.isalpha() for ch in val)
    has_digit = any(ch.isdigit() for ch in val)
    has_symbol = any(ch in "_-./+=!@#$%^&*" for ch in val)
    has_mixed_case = any(ch.islower() for ch in val) and any(ch.isupper() for ch in val)
    if has_letter and has_digit:
        return True
    if has_symbol and len(val) >= 6:
        return True
    if has_mixed_case and len(val) >= 8:
        return True
    if password_keyword and val.isalpha() and len(val) >= 6:
        return True
    if len(val) >= 20 and val.isalnum():
        return True
    return False


def _replace_chinese_credential(match: re.Match[str]) -> str:
    prefix = match.group(1)
    candidate = match.group(2)
    structured = any(ch in prefix for ch in (":", "：", "="))
    lowered_prefix = prefix.lower()
    numeric_allowed = any(kw in lowered_prefix for kw in _NUMERIC_SECRET_KEYWORDS)
    password_keyword = any(kw in lowered_prefix for kw in _PASSWORD_SECRET_KEYWORDS)
    if not _looks_like_secret_value(
        candidate,
        structured_assignment=structured,
        numeric_allowed=numeric_allowed,
        password_keyword=password_keyword,
    ):
        return match.group(0)
    return prefix + REDACTED


def _replace_credential_assignment(match: re.Match[str]) -> str:
    key = match.group(1).lower()
    candidate = match.group(3)
    password_keyword = key in {"password", "passwd"}
    if not _looks_like_secret_value(
        candidate,
        structured_assignment=True,
        numeric_allowed=True,
        password_keyword=password_keyword,
    ):
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{REDACTED}"


def redact_sensitive_text(value: Any) -> str:
    if type(value) is str:
        text = value
    elif not value:
        return ""
    else:
        text = str(value)
    if not text or len(text) < 3:
        return text
    if len(text) <= 32 and text.isascii() and text.isdigit():
        return text
    if _SENSITIVE_QUICK_CHECK.search(text) is None:
        return text
    text = _TOKEN_PREFIX.sub(REDACTED, text)
    text = _JWT_TOKEN.sub(REDACTED, text)
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = _BEARER.sub(f"Bearer {REDACTED}", text)
    text = _URL_CREDENTIAL.sub(rf"\1{REDACTED}\3", text)
    text = _CREDENTIAL_ASSIGNMENT.sub(_replace_credential_assignment, text)
    return _CHINESE_CREDENTIAL.sub(_replace_chinese_credential, text)


def redact_sensitive_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        return REDACTED
    val_type = type(value)
    if val_type is str:
        return redact_sensitive_text(value)
    if value is None or val_type is int or val_type is float or val_type is bool:
        return value
    if val_type is dict:
        next_depth = depth + 1
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = raw_key if type(raw_key) is str else str(raw_key)
            if _is_sensitive_key(key):
                result[key] = REDACTED
            else:
                result[key] = redact_sensitive_value(raw_value, depth=next_depth)
        return result
    if val_type is list:
        next_depth = depth + 1
        return [redact_sensitive_value(item, depth=next_depth) for item in value]
    if val_type is tuple:
        next_depth = depth + 1
        return [redact_sensitive_value(item, depth=next_depth) for item in value]
    if isinstance(value, Mapping):
        next_depth = depth + 1
        result = {}
        for raw_key, raw_value in value.items():
            key = raw_key if type(raw_key) is str else str(raw_key)
            if _is_sensitive_key(key):
                result[key] = REDACTED
            else:
                result[key] = redact_sensitive_value(raw_value, depth=next_depth)
        return result
    if isinstance(value, (list, tuple)):
        next_depth = depth + 1
        return [redact_sensitive_value(item, depth=next_depth) for item in value]
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, (bool, int, float)):
        return value
    return redact_sensitive_text(value)


__all__ = ["REDACTED", "redact_sensitive_text", "redact_sensitive_value"]
