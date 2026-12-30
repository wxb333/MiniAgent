"""Single source of truth for business metric definitions."""

from __future__ import annotations

METRIC_LABELS: dict[str, str] = {
    "paid_amount": "已支付金额",
    "refund_amount": "退款金额",
    "net_sales": "净销售额",
    "quantity": "已支付订单商品销量",
}

METRIC_DEFINITIONS: dict[str, dict[str, str]] = {
    "paid_amount": {
        "label": "已支付金额",
        "definition": "状态为 paid 的订单 amount_cents 之和；unpaid 与 cancelled 订单不计入。",
        "unit": "元",
        "formula": "SUM(amount_cents) WHERE status = 'paid'",
        "caveat": "退款不冲减已支付金额；退款在 refund_amount / net_sales 中单独体现。",
    },
    "refund_amount": {
        "label": "退款金额",
        "definition": "先按 order_id 汇总 refunds.amount_cents，再关联状态为 paid 的订单；unpaid 或 cancelled 订单的退款不计入。",
        "unit": "元",
        "formula": "SUM(refunds_by_order.refund_cents) JOIN paid orders",
        "caveat": "同一订单多笔退款先聚合再关联，避免订单金额被重复计算。",
    },
    "net_sales": {
        "label": "净销售额",
        "definition": "已支付金额减去退款金额；先聚合每个订单的全部退款，再与每个已支付订单关联一次。",
        "unit": "元",
        "formula": "paid_amount - refund_amount",
        "caveat": "不是退款后的实收流水，也不是利润；未扣商品成本、税费与履约成本。",
    },
    "quantity": {
        "label": "已支付订单商品销量",
        "definition": "状态为 paid 的订单的 quantity 之和；退款不改变销量口径。",
        "unit": "件",
        "formula": "SUM(quantity) WHERE status = 'paid'",
        "caveat": "这里的销量不是净退货件数，也不等同于 GMV。",
    },
}

REGIONS = ("华东", "华北", "华南")

TABLE_DOCUMENTATION: dict[str, dict[str, str]] = {
    "orders": {
        "order_id": "订单主键",
        "order_date": "下单日期（ISO 格式）",
        "region": "销售地区：华东 / 华北 / 华南",
        "product_id": "商品编号",
        "product_name": "商品名称",
        "quantity": "购买件数",
        "unit_price_cents": "单件价格，整数分",
        "amount_cents": "订单金额，整数分",
        "status": "paid / unpaid / cancelled；只有 paid 计入已支付金额",
    },
    "refunds": {
        "refund_id": "退款流水主键（同一订单可有多笔）",
        "order_id": "关联订单号",
        "refund_date": "退款日期（ISO 格式）",
        "amount_cents": "本笔退款金额，整数分",
        "reason": "合成数据中的退款原因",
    },
}
