"""Structured failure types shared by the runtime and tools."""

from __future__ import annotations

from typing import Any


class MiniAgentError(Exception):
    """Base class for errors with a stable machine-readable type."""

    error_type = "internal_error"
    retryable = False


class ToolExecutionError(MiniAgentError):
    """Base class for failures raised by a tool handler."""

    error_type = "permanent_error"

    def __init__(self, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.details = details


class TransientToolError(ToolExecutionError):
    """A read-only operation failed in a way that may succeed when retried."""

    error_type = "transient_error"
    retryable = True


class PermanentToolError(ToolExecutionError):
    """The operation failed and retrying the same request is not promising."""

    error_type = "permanent_error"


class PermissionDeniedError(ToolExecutionError):
    error_type = "permission_denied"


class UncertainWriteError(ToolExecutionError):
    """A write may have reached durable storage; automatic retry is unsafe."""

    error_type = "uncertain_write"


class OutputBudgetExceeded(MiniAgentError):
    """A tool observation was too large for the model/orchestrator budget."""

    error_type = "output_budget_exceeded"


class DuplicateNoProgressError(MiniAgentError):
    """The model repeatedly requested the same tool and normalized arguments."""

    error_type = "duplicate_no_progress"

    def __init__(self, tool_name: str, args_sha256: str, count: int) -> None:
        super().__init__(
            f"重复调用达到阈值：{tool_name}（相同参数累计 {count} 次）"
        )
        self.tool_name = tool_name
        self.args_sha256 = args_sha256
        self.count = count


class RunTransitionError(MiniAgentError):
    error_type = "invalid_state_transition"


class ApprovalConflictError(MiniAgentError):
    error_type = "approval_conflict"


class StaleApprovalError(MiniAgentError):
    error_type = "stale_approval"


class ModelConfigurationError(MiniAgentError):
    error_type = "model_configuration_error"


class MCPUnavailableError(MiniAgentError):
    error_type = "mcp_unavailable"


SAFE_ERROR_MESSAGES = {
    "invalid_arguments": "工具参数不符合声明的 Schema",
    "unknown_tool": "没有注册该工具",
    "permission_denied": "当前策略不允许调用该工具",
    "timeout": "工具调用超时",
    "cancelled": "工具调用已取消",
    "transient_error": "临时失败，重试次数已用尽",
    "permanent_error": "工具执行失败",
    "uncertain_write": "写入结果不确定，已暂停并等待人工核查",
    "output_budget_exceeded": "工具结果超过允许的输出预算",
    "duplicate_no_progress": "相同工具与参数重复且没有进展",
    "max_turns_exceeded": "达到最大模型轮次",
    "deadline_exceeded": "任务超过总时限",
    "cancelled_by_user": "任务已由用户取消",
    "required_tool_failed": "必需工具失败，任务不能标记为成功",
    "model_configuration_error": "模型配置无效",
    "model_error": "模型调用失败",
    "internal_error": "运行时内部错误",
}
