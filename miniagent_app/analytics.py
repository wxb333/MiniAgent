"""Fixed DuckDB queries, exact-cent arithmetic, and deterministic report bytes."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import duckdb

from .metrics import METRIC_DEFINITIONS, METRIC_LABELS, TABLE_DOCUMENTATION


def _yuan(cents: int) -> str:
    return format((Decimal(int(cents)) / Decimal(100)).quantize(Decimal("0.01")), "f")


def compute_data_version(data_dir: str | Path) -> str:
    """Hash the raw synthetic files; called again at approval to detect changes."""
    root = Path(data_dir)
    orders = json.loads((root / "orders.json").read_text(encoding="utf-8"))
    refunds = json.loads((root / "refunds.json").read_text(encoding="utf-8"))
    canonical = json.dumps(
        {"schema": "miniagent-sales-v1", "orders": orders, "refunds": refunds},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sales-v1-" + hashlib.sha256(canonical).hexdigest()[:16]


class SalesAnalytics:
    """Small, fixed-template analytics layer over the local synthetic dataset."""

    SORT_COLUMNS = {
        "region": "region ASC",
        "value": "selected_cents DESC, region ASC",
    }

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.orders = json.loads((self.data_dir / "orders.json").read_text(encoding="utf-8"))
        self.refunds = json.loads((self.data_dir / "refunds.json").read_text(encoding="utf-8"))
        self._validate_source()
        self.data_version = compute_data_version(self.data_dir)

    def _validate_source(self) -> None:
        ids = {order["order_id"] for order in self.orders}
        if len(ids) != len(self.orders):
            raise ValueError("orders.json 中存在重复 order_id")
        for order in self.orders:
            if order["status"] not in {"paid", "unpaid", "cancelled"}:
                raise ValueError(f"未知订单状态：{order['status']}")
            if int(order["amount_cents"]) != int(order["quantity"]) * int(order["unit_price_cents"]):
                raise ValueError(f"{order['order_id']} 的数量 × 单价不等于订单金额")
            if int(order["amount_cents"]) < 0:
                raise ValueError("订单金额不能为负")
        for refund in self.refunds:
            if refund["order_id"] not in ids:
                raise ValueError(f"退款 {refund['refund_id']} 引用了不存在的订单")
            if int(refund["amount_cents"]) < 0:
                raise ValueError("退款金额不能为负")

    def _connect(self) -> duckdb.DuckDBPyConnection:
        conn = duckdb.connect(":memory:")
        conn.execute(
            "CREATE TABLE orders(order_id VARCHAR, order_date VARCHAR, region VARCHAR, "
            "product_id VARCHAR, product_name VARCHAR, quantity BIGINT, "
            "unit_price_cents BIGINT, amount_cents BIGINT, status VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    order["order_id"],
                    order["order_date"],
                    order["region"],
                    order["product_id"],
                    order["product_name"],
                    int(order["quantity"]),
                    int(order["unit_price_cents"]),
                    int(order["amount_cents"]),
                    order["status"],
                )
                for order in self.orders
            ],
        )
        conn.execute(
            "CREATE TABLE refunds(refund_id VARCHAR, order_id VARCHAR, refund_date VARCHAR, "
            "amount_cents BIGINT, reason VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO refunds VALUES (?, ?, ?, ?, ?)",
            [
                (
                    refund["refund_id"],
                    refund["order_id"],
                    refund["refund_date"],
                    int(refund["amount_cents"]),
                    refund["reason"],
                )
                for refund in self.refunds
            ],
        )
        return conn

    def dataset_overview(self) -> dict[str, Any]:
        paid = [order for order in self.orders if order["status"] == "paid"]
        statuses: dict[str, int] = {}
        for order in self.orders:
            statuses[order["status"]] = statuses.get(order["status"], 0) + 1
        return {
            "kind": "dataset_overview",
            "data_version": self.data_version,
            "tables": TABLE_DOCUMENTATION,
            "row_counts": {"orders": len(self.orders), "refunds": len(self.refunds)},
            "order_status_counts": statuses,
            "paid_order_count": len(paid),
            "regions": sorted({order["region"] for order in self.orders}),
            "products": sorted(
                {order["product_id"]: order["product_name"] for order in self.orders}.items()
            ),
            "metric_definitions": METRIC_DEFINITIONS,
        }

    def metric_definitions(self, metric: str | None = None) -> dict[str, Any]:
        if metric is not None and metric not in METRIC_DEFINITIONS:
            raise ValueError(f"未知指标：{metric}；可选：{', '.join(METRIC_DEFINITIONS)}")
        return {
            "kind": "metric_definitions",
            "metrics": {metric: METRIC_DEFINITIONS[metric]} if metric else METRIC_DEFINITIONS,
            "data_version": self.data_version,
        }

    def region_summary(
        self,
        *,
        metric: Literal["paid_amount", "refund_amount", "net_sales"] = "paid_amount",
        region: str | None = None,
        sort_by: Literal["region", "value"] = "region",
    ) -> dict[str, Any]:
        """Single fixed SQL template. Filter/sort choices are whitelisted."""
        if metric not in {"paid_amount", "refund_amount", "net_sales"}:
            raise ValueError(f"不支持的地区指标：{metric}")
        if sort_by not in self.SORT_COLUMNS:
            raise ValueError("sort_by 只能是 region 或 value")
        params: list[Any] = []
        where = "WHERE o.status = 'paid'"
        if region is not None:
            where += " AND o.region = ?"
            params.append(region)
        selected_column = {
            "paid_amount": "paid_cents",
            "refund_amount": "refund_cents",
            "net_sales": "net_cents",
        }[metric]
        order_clause = (
            "region ASC"
            if sort_by == "region"
            else f"{selected_column} DESC, region ASC"
        )
        sql = f"""
            WITH refunds_by_order AS (
                SELECT order_id, SUM(amount_cents) AS refund_cents
                FROM refunds
                GROUP BY order_id
            ),
            per_order AS (
                SELECT o.order_id, o.region, o.amount_cents,
                       COALESCE(r.refund_cents, 0) AS refund_cents
                FROM orders o
                LEFT JOIN refunds_by_order r ON r.order_id = o.order_id
                {where}
            ),
            per_region AS (
                SELECT region,
                       CAST(SUM(amount_cents) AS BIGINT) AS paid_cents,
                       CAST(SUM(refund_cents) AS BIGINT) AS refund_cents,
                       CAST(SUM(amount_cents - refund_cents) AS BIGINT) AS net_cents,
                       CAST(COUNT(*) AS BIGINT) AS order_count
                FROM per_order
                GROUP BY region
            )
            SELECT region, paid_cents, refund_cents, net_cents, order_count
            FROM per_region
            ORDER BY {order_clause}
        """
        conn = self._connect()
        try:
            raw_rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        rows: list[dict[str, Any]] = []
        for region_name, paid_cents, refund_cents, net_cents, order_count in raw_rows:
            rows.append(
                {
                    "region": region_name,
                    "paid_amount_cents": int(paid_cents),
                    "refund_amount_cents": int(refund_cents),
                    "net_sales_cents": int(net_cents),
                    "paid_amount": _yuan(paid_cents),
                    "refund_amount": _yuan(refund_cents),
                    "net_sales": _yuan(net_cents),
                    "order_count": int(order_count),
                }
            )
        return {
            "kind": "region_summary",
            "metric": metric,
            "metric_label": METRIC_LABELS[metric],
            "filters": {"region": region},
            "sort_by": sort_by,
            "rows": rows,
            "row_count": len(rows),
            "data_version": self.data_version,
            "unit": "元",
            "definitions": METRIC_DEFINITIONS,
            "note": "金额单位为元，底层使用整数分计算；仅展示已支付订单口径。",
        }

    def product_rank(
        self,
        *,
        metric: Literal["quantity", "net_sales"] = "quantity",
        limit: int = 3,
        region: str | None = None,
    ) -> dict[str, Any]:
        if metric not in {"quantity", "net_sales"}:
            raise ValueError("商品排名 metric 只能是 quantity 或 net_sales")
        if not 1 <= int(limit) <= 20:
            raise ValueError("limit 必须在 1 到 20 之间")
        params: list[Any] = []
        where = "WHERE o.status = 'paid'"
        if region is not None:
            where += " AND o.region = ?"
            params.append(region)
        order_column = "quantity DESC" if metric == "quantity" else "net_cents DESC"
        sql = f"""
            WITH refunds_by_order AS (
                SELECT order_id, SUM(amount_cents) AS refund_cents
                FROM refunds GROUP BY order_id
            ),
            per_order AS (
                SELECT o.product_id, o.product_name, o.quantity, o.amount_cents,
                       COALESCE(r.refund_cents, 0) AS refund_cents
                FROM orders o
                LEFT JOIN refunds_by_order r ON r.order_id = o.order_id
                {where}
            ),
            per_product AS (
                SELECT product_id, product_name,
                       CAST(SUM(quantity) AS BIGINT) AS quantity,
                       CAST(SUM(amount_cents) AS BIGINT) AS paid_cents,
                       CAST(SUM(refund_cents) AS BIGINT) AS refund_cents,
                       CAST(SUM(amount_cents - refund_cents) AS BIGINT) AS net_cents
                FROM per_order GROUP BY product_id, product_name
            )
            SELECT product_id, product_name, quantity, paid_cents, refund_cents, net_cents
            FROM per_product
            ORDER BY {order_column}, product_id ASC
            LIMIT ?
        """
        params.append(int(limit))
        conn = self._connect()
        try:
            raw_rows = conn.execute(sql, params).fetchall()
        finally:
            conn.close()
        rows: list[dict[str, Any]] = []
        for index, (pid, name, quantity, paid_cents, refund_cents, net_cents) in enumerate(raw_rows, 1):
            rows.append(
                {
                    "rank": index,
                    "product_id": pid,
                    "product_name": name,
                    "quantity": int(quantity),
                    "paid_amount_cents": int(paid_cents),
                    "refund_amount_cents": int(refund_cents),
                    "net_sales_cents": int(net_cents),
                    "paid_amount": _yuan(paid_cents),
                    "refund_amount": _yuan(refund_cents),
                    "net_sales": _yuan(net_cents),
                }
            )
        return {
            "kind": "product_rank",
            "metric": metric,
            "metric_label": METRIC_LABELS[metric],
            "filters": {"region": region},
            "limit": int(limit),
            "rows": rows,
            "row_count": len(rows),
            "data_version": self.data_version,
            "unit": "件" if metric == "quantity" else "元",
            "tie_breaker": "所选指标降序，并列时按 product_id 升序",
        }

    def build_chart(
        self,
        *,
        metric: Literal["paid_amount", "refund_amount", "net_sales"] = "net_sales",
        region: str | None = None,
    ) -> dict[str, Any]:
        summary = self.region_summary(metric=metric, region=region, sort_by="value")
        rows = summary["rows"]
        import plotly.graph_objects as go

        labels = [row["region"] for row in rows]
        values = [int(row[f"{metric}_cents"]) / 100 for row in rows]
        fig = go.Figure(
            data=[
                go.Bar(
                    x=labels,
                    y=values,
                    name=METRIC_LABELS[metric],
                    marker_color="#2563eb",
                    text=[row[metric] for row in rows],
                    textposition="outside",
                )
            ]
        )
        fig.update_layout(
            title=f"{region + ' · ' if region else ''}{METRIC_LABELS[metric]}（元）",
            xaxis_title="地区",
            yaxis_title="元",
            template="plotly_white",
            margin={"l": 55, "r": 25, "t": 55, "b": 45},
            font={"family": "Microsoft YaHei, sans-serif"},
            height=360,
            showlegend=False,
        )
        figure = json.loads(fig.to_json())
        return {
            "kind": "chart",
            "metric": metric,
            "metric_label": METRIC_LABELS[metric],
            "filters": {"region": region},
            "rows": rows,
            "row_count": len(rows),
            "data_version": self.data_version,
            "figure": figure,
            "note": "图表与地区汇总使用同一固定 SQL 模板和同一份结果行。",
        }

    def export_report(
        self,
        *,
        metric: Literal["paid_amount", "refund_amount", "net_sales"] = "net_sales",
        region: str | None = None,
    ) -> tuple[bytes, dict[str, Any]]:
        """Deterministic CSV bytes and metadata for a region report."""
        summary = self.region_summary(metric=metric, region=region, sort_by="value")
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(["地区", "已支付金额(元)", "退款金额(元)", "净销售额(元)", "已支付订单数"])
        for row in summary["rows"]:
            writer.writerow(
                [
                    row["region"],
                    row["paid_amount"],
                    row["refund_amount"],
                    row["net_sales"],
                    row["order_count"],
                ]
            )
        csv_text = "\ufeff" + buffer.getvalue()
        content = csv_text.encode("utf-8")
        return content, {
            "kind": "export_ready",
            "metric": metric,
            "metric_label": METRIC_LABELS[metric],
            "filters": {"region": region},
            "rows": summary["rows"],
            "row_count": len(summary["rows"]),
            "data_version": self.data_version,
            "content_sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content),
            "suggested_filename": f"销售地区报告-{region or '全部地区'}-{metric}.csv",
            "note": "此文件由同一地区汇总结果生成；导出前必须经过人工审批。",
        }
