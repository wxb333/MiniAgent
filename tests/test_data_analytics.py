from __future__ import annotations

import csv
import io
import json
import shutil
from pathlib import Path

import pytest

from miniagent_app.analytics import SalesAnalytics, compute_data_version
from conftest import DATA_DIR


EXPECTED = {
    "paid_total_cents": 139480,
    "refund_total_cents": 14955,
    "net_total_cents": 124525,
    "regions": {
        "华东": {"paid": 83650, "refund": 8470, "net": 75180, "orders": 5},
        "华北": {"paid": 25890, "refund": 2490, "net": 23400, "orders": 2},
        "华南": {"paid": 29940, "refund": 3995, "net": 25945, "orders": 3},
    },
    "products": {
        "P001": {"quantity": 6, "paid": 35940, "refund": 4995, "net": 30945},
        "P002": {"quantity": 4, "paid": 79600, "refund": 8960, "net": 70640},
        "P003": {"quantity": 6, "paid": 23940, "refund": 1000, "net": 22940},
    },
}


@pytest.fixture()
def analytics() -> SalesAnalytics:
    return SalesAnalytics(DATA_DIR)


def _rows_by(rows, key):
    return {row[key]: row for row in rows}


def test_hand_checked_region_totals_and_net_ranking(analytics):
    """The expected numbers were written independently from the SQL, by hand."""
    paid = analytics.region_summary(metric="paid_amount")
    assert [row["region"] for row in paid["rows"]] == ["华东", "华北", "华南"]
    by_region = _rows_by(paid["rows"], "region")
    for region, exp in EXPECTED["regions"].items():
        row = by_region[region]
        assert row["paid_amount_cents"] == exp["paid"]
        assert row["refund_amount_cents"] == exp["refund"]
        assert row["net_sales_cents"] == exp["net"]
        assert row["order_count"] == exp["orders"]
        assert row["paid_amount"] == f"{exp['paid'] / 100:.2f}"
        assert row["refund_amount"] == f"{exp['refund'] / 100:.2f}"
        assert row["net_sales"] == f"{exp['net'] / 100:.2f}"
    assert sum(row["paid_amount_cents"] for row in paid["rows"]) == EXPECTED["paid_total_cents"]
    assert sum(row["refund_amount_cents"] for row in paid["rows"]) == EXPECTED["refund_total_cents"]
    assert sum(row["net_sales_cents"] for row in paid["rows"]) == EXPECTED["net_total_cents"]

    net = analytics.region_summary(metric="net_sales", sort_by="value")
    assert [row["region"] for row in net["rows"]] == ["华东", "华南", "华北"]
    assert [row["net_sales"] for row in net["rows"]] == ["751.80", "259.45", "234.00"]
    assert net["data_version"].startswith("sales-v1-")


def test_multi_refund_orders_are_aggregated_before_join(analytics):
    # O001 has two refunds and O005 has two refunds. A raw join would duplicate
    # the order's paid amount, but the hand-checked paid total stays at 1394.80.
    refunds = analytics.refunds
    o1 = [r for r in refunds if r["order_id"] == "O001"]
    o5 = [r for r in refunds if r["order_id"] == "O005"]
    assert len(o1) == 2 and sum(r["amount_cents"] for r in o1) == 1500
    assert len(o5) == 2 and sum(r["amount_cents"] for r in o5) == 4980
    paid = analytics.region_summary(metric="paid_amount")
    east = _rows_by(paid["rows"], "region")["华东"]
    assert east["paid_amount_cents"] == EXPECTED["regions"]["华东"]["paid"]
    assert east["refund_amount_cents"] == EXPECTED["regions"]["华东"]["refund"]
    assert east["net_sales_cents"] == EXPECTED["regions"]["华东"]["net"]
    # If O001's order were duplicated by its two refunds, East paid would be 11980 too high.
    assert east["paid_amount_cents"] != EXPECTED["regions"]["华东"]["paid"] + 11980


def test_same_product_same_amount_on_two_days_is_not_deduplicated(analytics):
    same = [
        o
        for o in analytics.orders
        if o["product_id"] == "P001" and o["amount_cents"] == 5990 and o["status"] == "paid"
    ]
    assert sorted(o["order_date"] for o in same) == ["2026-01-06", "2026-01-08"]
    product = _rows_by(analytics.product_rank(metric="quantity", limit=10)["rows"], "product_id")
    assert product["P001"]["quantity"] == EXPECTED["products"]["P001"]["quantity"]
    assert product["P001"]["paid_amount_cents"] == EXPECTED["products"]["P001"]["paid"]


def test_unpaid_cancelled_and_no_refund_cases(analytics):
    statuses = {o["order_id"]: o["status"] for o in analytics.orders}
    assert statuses["O007"] == "unpaid"
    assert statuses["O012"] == "cancelled"
    assert not [r for r in analytics.refunds if r["order_id"] in {"O007", "O012"}]
    # O006 and O008 are paid orders with no refund row.
    refunded_orders = {r["order_id"] for r in analytics.refunds}
    assert {"O006", "O008"}.isdisjoint(refunded_orders)
    assert _rows_by(analytics.region_summary(metric="paid_amount")["rows"], "region")["华北"][
        "order_count"
    ] == 2  # O007 (unpaid) is excluded; O012 (cancelled) is excluded too.


def test_product_rank_quantity_tie_break_and_net_sales_rank(analytics):
    quantity = analytics.product_rank(metric="quantity", limit=10)
    assert [(r["product_id"], r["quantity"]) for r in quantity["rows"]] == [
        ("P001", 6),
        ("P003", 6),
        ("P002", 4),
    ]
    by_product = _rows_by(quantity["rows"], "product_id")
    for pid, exp in EXPECTED["products"].items():
        assert by_product[pid]["paid_amount_cents"] == exp["paid"]
        assert by_product[pid]["refund_amount_cents"] == exp["refund"]
        assert by_product[pid]["net_sales_cents"] == exp["net"]
    net = analytics.product_rank(metric="net_sales", limit=2)
    assert [r["product_id"] for r in net["rows"]] == ["P002", "P001"]
    assert [r["net_sales"] for r in net["rows"]] == ["706.40", "309.45"]


def test_region_filter_and_empty_result_are_explicit(analytics):
    east = analytics.region_summary(metric="net_sales", region="华东", sort_by="value")
    assert east["row_count"] == 1
    assert east["rows"][0]["net_sales"] == "751.80"
    empty = analytics.region_summary(metric="net_sales", region="西南")
    assert empty["row_count"] == 0 and empty["rows"] == []
    assert empty["filters"]["region"] == "西南"
    empty_products = analytics.product_rank(metric="quantity", region="西南")
    assert empty_products["row_count"] == 0 and empty_products["rows"] == []
    empty_chart = analytics.build_chart(metric="net_sales", region="西南")
    assert empty_chart["row_count"] == 0 and empty_chart["rows"] == []
    content, meta = analytics.export_report(metric="net_sales", region="西南")
    assert meta["row_count"] == 0
    rows = list(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
    assert len(rows) == 1  # header only, no fabricated zero row


def test_chart_and_table_are_generated_from_the_same_rows(analytics):
    chart = analytics.build_chart(metric="net_sales")
    table = analytics.region_summary(metric="net_sales", sort_by="value")
    assert chart["rows"] == table["rows"]
    fig = chart["figure"]
    assert fig["data"][0]["type"] == "bar"
    assert fig["data"][0]["x"] == ["华东", "华南", "华北"]
    assert fig["data"][0]["y"] == [751.8, 259.45, 234.0]
    assert fig["layout"]["yaxis"]["title"]["text"] == "元"
    filtered = analytics.build_chart(metric="paid_amount", region="华东")
    assert filtered["rows"][0]["paid_amount_cents"] == EXPECTED["regions"]["华东"]["paid"]


def test_csv_export_is_deterministic_and_uses_exact_values(analytics):
    first, meta1 = analytics.export_report(metric="net_sales", region="华东")
    second, meta2 = analytics.export_report(metric="net_sales", region="华东")
    assert first == second
    assert meta1 == meta2
    assert first.startswith("\ufeff".encode("utf-8"))
    text = first.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["地区", "已支付金额(元)", "退款金额(元)", "净销售额(元)", "已支付订单数"]
    assert rows[1] == ["华东", "836.50", "84.70", "751.80", "5"]
    all_bytes, _ = analytics.export_report(metric="net_sales")
    all_rows = list(csv.reader(io.StringIO(all_bytes.decode("utf-8-sig"))))
    assert [r[0] for r in all_rows[1:]] == ["华东", "华南", "华北"]


def test_invalid_metric_or_sort_is_rejected(analytics):
    with pytest.raises(ValueError, match="地区指标"):
        analytics.region_summary(metric="profit")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="sort_by"):
        analytics.region_summary(sort_by="totally_free_sql")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="商品排名"):
        analytics.product_rank(metric="paid_amount")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="limit"):
        analytics.product_rank(limit=21)
    with pytest.raises(ValueError, match="未知指标"):
        analytics.metric_definitions("profit")


def test_data_version_changes_when_source_rows_change(tmp_path):
    copied = tmp_path / "data"
    copied.mkdir()
    shutil.copy(DATA_DIR / "orders.json", copied / "orders.json")
    shutil.copy(DATA_DIR / "refunds.json", copied / "refunds.json")
    before = compute_data_version(copied)
    assert before.startswith("sales-v1-")
    orders = json.loads((copied / "orders.json").read_text(encoding="utf-8"))
    orders[0]["amount_cents"] += 1
    (copied / "orders.json").write_text(json.dumps(orders, ensure_ascii=False), encoding="utf-8")
    after = compute_data_version(copied)
    assert after != before
    assert after.startswith("sales-v1-")


def test_dataset_overview_and_metric_definition_are_consistent(analytics):
    overview = analytics.dataset_overview()
    assert overview["row_counts"] == {"orders": 12, "refunds": 9}
    assert overview["order_status_counts"] == {"paid": 10, "unpaid": 1, "cancelled": 1}
    assert overview["paid_order_count"] == 10
    definition = analytics.metric_definitions("net_sales")
    assert definition["metrics"]["net_sales"]["label"] == "净销售额"
    assert "已支付金额减去退款金额" in definition["metrics"]["net_sales"]["definition"]
    all_definitions = analytics.metric_definitions()
    assert "汇总" in all_definitions["metrics"]["refund_amount"]["definition"]
