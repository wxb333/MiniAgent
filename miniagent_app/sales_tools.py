"""Sales-domain tools. They use fixed templates, typed args, and a deterministic artifact path."""

from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field

from miniagent_runtime import (
    ToolCallContext,
    ToolDescriptor,
    ToolPolicy,
    ToolRegistry,
    UncertainWriteError,
)

from .analytics import SalesAnalytics
from miniagent_runtime.store import Store


class GetDataSchemaArgs(BaseModel):
    section: Literal["all", "orders", "refunds", "metrics"] = "all"


class MetricDefinitionArgs(BaseModel):
    metric: Literal["paid_amount", "refund_amount", "net_sales", "quantity"] | None = None


class RegionSummaryArgs(BaseModel):
    metric: Literal["paid_amount", "refund_amount", "net_sales"] = "paid_amount"
    region: str | None = Field(default=None, max_length=20, description="例如 华东；省略表示全部地区")
    sort_by: Literal["region", "value"] = "region"


class ProductRankArgs(BaseModel):
    metric: Literal["quantity", "net_sales"] = "quantity"
    limit: int = Field(default=3, ge=1, le=20)
    region: str | None = Field(default=None, max_length=20)


class ChartArgs(BaseModel):
    metric: Literal["paid_amount", "refund_amount", "net_sales"] = "net_sales"
    region: str | None = Field(default=None, max_length=20)


class ExportReportArgs(BaseModel):
    metric: Literal["paid_amount", "refund_amount", "net_sales"] = "net_sales"
    region: str | None = Field(default=None, max_length=20)
    format: Literal["csv"] = "csv"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class SalesToolset:
    """Registers analysis tools into any ``ToolRegistry`` without changing the runtime."""

    def __init__(
        self,
        analytics: SalesAnalytics,
        *,
        store: Store | None = None,
        artifact_dir: str | Path | None = None,
        metric_definition_provider: Callable[[str | None], Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.analytics = analytics
        self.store = store
        self.artifact_dir = Path(artifact_dir) if artifact_dir is not None else None
        self.metric_definition_provider = metric_definition_provider

    def register(self, registry: ToolRegistry) -> None:
        read_safe = ToolPolicy(
            read_only=True,
            concurrency_safe=True,
            timeout_seconds=10.0,
            max_retries=2,
            backoff_base_seconds=0.05,
            required=True,
        )

        registry.register(
            ToolDescriptor(
                name="get_data_schema",
                description=(
                    "查看本地销售数据结构、字段含义、订单状态与指标口径。"
                    "在写 SQL 或不确定字段时先调用。"
                ),
                args_model=GetDataSchemaArgs,
                handler=self.get_data_schema,
                policy=read_safe,
            )
        )
        registry.register(
            ToolDescriptor(
                name="get_metric_definition",
                description=(
                    "获取已支付金额、退款金额、净销售额、销量等业务口径。"
                    "用户询问定义或口径不明时使用；通过受控本地 MCP 服务读取。"
                ),
                args_model=MetricDefinitionArgs,
                handler=self.get_metric_definition,
                policy=read_safe,
            )
        )
        registry.register(
            ToolDescriptor(
                name="region_summary",
                description=(
                    "按地区汇总已支付金额、退款金额和净销售额，金额精确到分。"
                    "可按地区筛选，并按地区名或所选指标排序；适用于地区统计与排名。"
                ),
                args_model=RegionSummaryArgs,
                handler=self.region_summary,
                policy=read_safe,
            )
        )
        registry.register(
            ToolDescriptor(
                name="product_rank",
                description=(
                    "按已支付订单商品销量或净销售额对商品排名，可筛选地区并限制返回名次。"
                ),
                args_model=ProductRankArgs,
                handler=self.product_rank,
                policy=read_safe,
            )
        )
        registry.register(
            ToolDescriptor(
                name="build_chart",
                description=(
                    "从地区汇总结果生成 Plotly 柱状图，支持已支付金额、退款金额、净销售额，"
                    "可选地区筛选。图表和表格共享同一结果。"
                ),
                args_model=ChartArgs,
                handler=self.build_chart,
                policy=read_safe,
            )
        )
        registry.register(
            ToolDescriptor(
                name="export_report",
                description=(
                    "将地区汇总结果导出为本地 CSV 报告。这是写操作，必须先得到人工审批；"
                    "只能生成运行时管理的确定路径文件，不能指定任意路径。"
                ),
                args_model=ExportReportArgs,
                handler=self.export_report,
                policy=ToolPolicy(
                    read_only=False,
                    concurrency_safe=False,
                    timeout_seconds=10.0,
                    max_retries=0,
                    required=True,
                    needs_approval=True,
                ),
            )
        )

    async def get_data_schema(self, args: GetDataSchemaArgs, ctx: ToolCallContext) -> dict[str, Any]:
        overview = self.analytics.dataset_overview()
        if args.section == "orders":
            overview["tables"] = {"orders": overview["tables"]["orders"]}
        elif args.section == "refunds":
            overview["tables"] = {"refunds": overview["tables"]["refunds"]}
        elif args.section == "metrics":
            overview["tables"] = {}
        overview["section"] = args.section
        return overview

    async def get_metric_definition(
        self, args: MetricDefinitionArgs, ctx: ToolCallContext
    ) -> dict[str, Any]:
        if self.metric_definition_provider is not None:
            return await self.metric_definition_provider(args.metric)
        return self.analytics.metric_definitions(args.metric)

    async def region_summary(
        self, args: RegionSummaryArgs, ctx: ToolCallContext
    ) -> dict[str, Any]:
        # Yield once so the scheduler's semaphore-bounded concurrency is real
        # for fast local queries and visible in the execution timeline.
        await asyncio.sleep(0)
        return self.analytics.region_summary(
            metric=args.metric, region=args.region, sort_by=args.sort_by
        )

    async def product_rank(
        self, args: ProductRankArgs, ctx: ToolCallContext
    ) -> dict[str, Any]:
        return self.analytics.product_rank(
            metric=args.metric, limit=args.limit, region=args.region
        )

    async def build_chart(self, args: ChartArgs, ctx: ToolCallContext) -> dict[str, Any]:
        return self.analytics.build_chart(metric=args.metric, region=args.region)

    async def export_report(
        self, args: ExportReportArgs, ctx: ToolCallContext
    ) -> dict[str, Any]:
        """Idempotent write: intent -> atomic replace -> verify -> mark written.

        Deterministic path is derived only from the trusted idempotency key. If an
        existing artifact cannot be verified, the call fails as uncertain and the
        runtime moves the run to needs_review; it is never retried.
        """
        if self.store is None or self.artifact_dir is None:
            raise UncertainWriteError("导出工具未配置持久化存储")
        content, meta = self.analytics.export_report(
            metric=args.metric, region=args.region
        )
        content_hash = meta["content_sha256"]
        size_bytes = len(content)
        key = ctx.idempotency_key
        if not key:
            raise UncertainWriteError("缺少可信幂等键，拒绝写入")
        relative_path = f"reports/report-{key}.csv"
        root = self.artifact_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
        target = (root / relative_path).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:  # pragma: no cover - path is internally generated
            raise UncertainWriteError("导出路径越界，拒绝写入") from exc
        target.parent.mkdir(parents=True, exist_ok=True)

        record, created = self.store.begin_artifact(
            idempotency_key=key,
            run_id=ctx.run_id,
            tool_call_id=ctx.tool_call_id,
            path=relative_path,
            content_sha256=content_hash,
            size_bytes=size_bytes,
        )
        if (
            record.content_sha256 != content_hash
            or record.size_bytes != size_bytes
            or record.path != relative_path
        ):
            self.store.set_artifact_status(key, "uncertain")
            raise UncertainWriteError("同一幂等键对应了不同内容，已暂停核查")

        if record.status == "uncertain":
            raise UncertainWriteError("此前写入结果不确定，禁止自动重试")

        if target.exists():
            # The file may be the result of a crash between atomic replace and
            # the DB "written" update. Adopt it only after byte-for-byte hash
            # verification; otherwise never overwrite.
            if (
                target.is_file()
                and target.stat().st_size == size_bytes
                and _file_sha256(target) == content_hash
            ):
                if record.status != "written":
                    self.store.set_artifact_status(key, "written")
                return self._artifact_result(
                    meta, relative_path, target.name, reused=True
                )
            self.store.set_artifact_status(key, "uncertain")
            raise UncertainWriteError("发现同路径但校验不一致的既有文件，已暂停核查")

        if record.status == "written":
            self.store.set_artifact_status(key, "uncertain")
            raise UncertainWriteError("记录显示已写入，但文件不存在；已暂停核查")
        if not created and record.status == "writing":
            # A previous attempt recorded an intent but no file can be found.
            self.store.set_artifact_status(key, "uncertain")
            raise UncertainWriteError("发现未完成的写入意图且文件缺失，已暂停核查")

        tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("xb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        except BaseException as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            if (
                target.exists()
                and target.is_file()
                and target.stat().st_size == size_bytes
                and _file_sha256(target) == content_hash
            ):
                self.store.set_artifact_status(key, "written")
                return self._artifact_result(meta, relative_path, target.name, reused=True)
            self.store.set_artifact_status(key, "uncertain")
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            raise UncertainWriteError("导出在写入阶段中断，结果不确定，已暂停核查") from exc

        # Verify the final file before acknowledging the write to the tool caller.
        if _file_sha256(target) != content_hash:
            self.store.set_artifact_status(key, "uncertain")
            raise UncertainWriteError("导出文件校验失败，已暂停核查")
        self.store.set_artifact_status(key, "written")
        return self._artifact_result(meta, relative_path, target.name, reused=False)

    @staticmethod
    def _artifact_result(
        meta: dict[str, Any], relative_path: str, filename: str, *, reused: bool
    ) -> dict[str, Any]:
        return {
            "kind": "artifact",
            "path": relative_path,
            "filename": filename,
            "size_bytes": meta["size_bytes"],
            "content_sha256": meta["content_sha256"],
            "metric": meta["metric"],
            "metric_label": meta["metric_label"],
            "filters": meta["filters"],
            "rows": meta["rows"],
            "row_count": meta["row_count"],
            "data_version": meta["data_version"],
            "reused": reused,
            "summary": (
                f"已生成 {meta['metric_label']} CSV 报告，共 {meta['row_count']} 行；"
                f"数据版本 {meta['data_version']}。"
            ),
        }
