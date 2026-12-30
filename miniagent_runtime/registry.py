"""Tool registration, Pydantic schemas, and conservative execution policy."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel

Handler = Callable[[BaseModel, "ToolCallContext"], Awaitable[Any]]
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
RESERVED_TOOL_NAMES = {"analyze_batch"}


@dataclass(frozen=True)
class ToolPolicy:
    """Defaults are deliberately conservative.

    A write must explicitly disable concurrency and retries, and must ask for approval.
    A read-only tool is still serial unless it explicitly declares itself concurrency-safe.
    """

    read_only: bool = False
    concurrency_safe: bool = False
    timeout_seconds: float = 10.0
    max_retries: int = 0
    backoff_base_seconds: float = 0.05
    required: bool = True
    needs_approval: bool | None = None

    def __post_init__(self) -> None:
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须大于 0")
        if self.max_retries < 0:
            raise ValueError("max_retries 不能为负")
        if self.backoff_base_seconds < 0:
            raise ValueError("backoff_base_seconds 不能为负")
        if self.concurrency_safe and not self.read_only:
            raise ValueError("只有显式声明只读的工具才允许并发")
        if not self.read_only:
            if self.max_retries != 0:
                raise ValueError("写操作禁止自动重试")
            if self.needs_approval is False:
                raise ValueError("写操作必须经过审批")
        if self.needs_approval is None:
            object.__setattr__(self, "needs_approval", not self.read_only)


@dataclass(frozen=True)
class ToolCallContext:
    """Trusted per-call metadata supplied by the runtime, never by the model."""

    run_id: str
    tool_call_id: str
    attempt: int = 1
    idempotency_key: str = ""

    def for_attempt(self, attempt: int) -> "ToolCallContext":
        return ToolCallContext(
            run_id=self.run_id,
            tool_call_id=self.tool_call_id,
            attempt=attempt,
            idempotency_key=self.idempotency_key,
        )


@dataclass(frozen=True)
class ToolDescriptor:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler
    policy: ToolPolicy = field(default_factory=ToolPolicy)
    version: str = "1"

    def json_schema(self) -> dict[str, Any]:
        return self.args_model.model_json_schema()

    def validate(self, raw_arguments: str | dict[str, Any]) -> tuple[BaseModel | None, list[dict[str, Any]]]:
        """Return (validated_model, errors) without touching the handler."""
        from pydantic import ValidationError

        if isinstance(raw_arguments, str):
            try:
                payload = json.loads(raw_arguments) if raw_arguments.strip() else {}
            except json.JSONDecodeError as exc:
                return None, [{"type": "json_invalid", "loc": [], "msg": str(exc)}]
        else:
            payload = raw_arguments
        if not isinstance(payload, dict):
            return None, [{"type": "model_type", "loc": [], "msg": "参数必须是 JSON 对象"}]
        extras = sorted(set(payload) - set(self.args_model.model_fields))
        if extras:
            return None, [
                {
                    "type": "extra_forbidden",
                    "loc": [key],
                    "msg": "Extra inputs are not permitted",
                }
                for key in extras
            ]
        try:
            return self.args_model.model_validate(payload), []
        except ValidationError as exc:
            return None, [
                {
                    "type": err.get("type", "validation_error"),
                    "loc": list(err.get("loc", ())),
                    "msg": err.get("msg", "invalid value"),
                }
                for err in exc.errors(include_url=False, include_context=False, include_input=False)
            ]


def canonical_json(value: Any) -> str:
    """Canonical JSON used for deduplication and approval hashing."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_arguments(raw_arguments: str | dict[str, Any]) -> tuple[str, str]:
    """Return (canonical JSON, sha256) for tool arguments.

    Values that are not valid JSON remain strings so a rejected call can still be audited.
    """
    if isinstance(raw_arguments, str):
        try:
            value = json.loads(raw_arguments) if raw_arguments.strip() else {}
        except json.JSONDecodeError:
            value = raw_arguments
    else:
        value = raw_arguments
    text = canonical_json(value)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text, digest


class ToolRegistry:
    """A name-checked registry. Adding a tool never changes the scheduler or runtime."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDescriptor] = {}

    def register(self, descriptor: ToolDescriptor) -> ToolDescriptor:
        if not _NAME_RE.fullmatch(descriptor.name):
            raise ValueError(f"非法工具名：{descriptor.name!r}")
        if descriptor.name in RESERVED_TOOL_NAMES:
            raise ValueError(f"工具名 {descriptor.name!r} 为运行时保留")
        if descriptor.name in self._tools:
            raise ValueError(f"工具已注册：{descriptor.name}")
        if not isinstance(descriptor.args_model, type) or not issubclass(descriptor.args_model, BaseModel):
            raise TypeError("args_model 必须是 Pydantic BaseModel 子类")
        if not callable(descriptor.handler):
            raise TypeError("handler 必须可调用")
        self._tools[descriptor.name] = descriptor
        return descriptor

    def get(self, name: str) -> ToolDescriptor | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def list(self) -> list[ToolDescriptor]:
        return [self._tools[name] for name in self.names()]

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)

    def tool(
        self,
        *,
        name: str,
        description: str,
        args_model: type[BaseModel],
        policy: ToolPolicy | None = None,
        version: str = "1",
    ):
        """Decorator for registering an async handler ``(args, trusted_context)``."""
        def decorator(handler: Handler) -> Handler:
            self.register(
                ToolDescriptor(
                    name=name,
                    description=description,
                    args_model=args_model,
                    handler=handler,
                    policy=policy or ToolPolicy(),
                    version=version,
                )
            )
            return handler

        return decorator
