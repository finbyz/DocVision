# Copyright (c) 2026, Finbyz and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate


def execute(filters=None):
	filters = frappe._dict(filters or {})
	rows = get_requests(filters)
	group_by = filters.get("group_by") or "Invoice"

	if group_by == "Invoice":
		columns, data = invoice_columns(), rows
	else:
		key = {"Supplier": "supplier", "Model": "ai_model"}.get(group_by, "invoice_bot_user")
		columns, data = group_columns(key), group_rows(rows, key)

	return columns, data, None, get_chart(rows), get_summary(rows)


def get_requests(filters):
	conditions = {
		"creation": ["between", [getdate(filters.from_date), add_days(getdate(filters.to_date), 1)]],
		"status": ["not in", ["Queued", "Processing"]],
	}
	for field in ("supplier", "invoice_bot_user", "status", "ai_model"):
		if filters.get(field):
			conditions[field] = filters.get(field)

	return frappe.get_list(
		"Invoice Bot Request",
		filters=conditions,
		fields=[
			"name", "creation", "status", "invoice_bot_user", "sender_name", "supplier",
			"supplier_name_read", "bill_no", "purchase_order", "purchase_receipt",
			"items_read", "items_matched", "accuracy", "processing_seconds",
			"ai_model", "total_tokens", "ai_cost",
		],
		order_by="creation desc",
		limit_page_length=0,
	)


def invoice_columns():
	return [
		{"label": _("Request"), "fieldname": "name", "fieldtype": "Link", "options": "Invoice Bot Request", "width": 140},
		{"label": _("Received On"), "fieldname": "creation", "fieldtype": "Datetime", "width": 150},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 110},
		{"label": _("Sent By"), "fieldname": "sender_name", "fieldtype": "Data", "width": 130},
		{"label": _("Supplier"), "fieldname": "supplier", "fieldtype": "Link", "options": "Supplier", "width": 180},
		{"label": _("Supplier Read"), "fieldname": "supplier_name_read", "fieldtype": "Data", "width": 160},
		{"label": _("Invoice No"), "fieldname": "bill_no", "fieldtype": "Data", "width": 120},
		{"label": _("Purchase Receipt"), "fieldname": "purchase_receipt", "fieldtype": "Link", "options": "Purchase Receipt", "width": 140},
		{"label": _("Items Read"), "fieldname": "items_read", "fieldtype": "Int", "width": 100},
		{"label": _("Items Matched"), "fieldname": "items_matched", "fieldtype": "Int", "width": 110},
		{"label": _("Accuracy %"), "fieldname": "accuracy", "fieldtype": "Percent", "width": 100},
		{"label": _("Seconds"), "fieldname": "processing_seconds", "fieldtype": "Float", "precision": 1, "width": 90},
		{"label": _("AI Model"), "fieldname": "ai_model", "fieldtype": "Data", "width": 190},
		{"label": _("Tokens"), "fieldname": "total_tokens", "fieldtype": "Int", "width": 90},
		{"label": _("AI Cost (USD)"), "fieldname": "ai_cost", "fieldtype": "Float", "precision": 4, "width": 110},
	]


def group_columns(key):
	first = {
		"supplier": {"label": _("Supplier"), "fieldname": "supplier", "fieldtype": "Link", "options": "Supplier", "width": 220},
		"ai_model": {"label": _("AI Model"), "fieldname": "ai_model", "fieldtype": "Data", "width": 220},
	}.get(key) or {"label": _("Sent By"), "fieldname": "invoice_bot_user", "fieldtype": "Link", "options": "Invoice Bot User", "width": 180}
	return [
		first,
		{"label": _("Invoices"), "fieldname": "invoices", "fieldtype": "Int", "width": 90},
		{"label": _("Receipts Created"), "fieldname": "receipts", "fieldtype": "Int", "width": 130},
		{"label": _("Failed"), "fieldname": "failed", "fieldtype": "Int", "width": 80},
		{"label": _("Items Read"), "fieldname": "items_read", "fieldtype": "Int", "width": 100},
		{"label": _("Items Matched"), "fieldname": "items_matched", "fieldtype": "Int", "width": 110},
		{"label": _("Accuracy %"), "fieldname": "accuracy", "fieldtype": "Percent", "width": 100},
		{"label": _("Tokens"), "fieldname": "total_tokens", "fieldtype": "Int", "width": 100},
		{"label": _("AI Cost (USD)"), "fieldname": "ai_cost", "fieldtype": "Float", "precision": 4, "width": 110},
		{"label": _("Cost per Invoice (USD)"), "fieldname": "cost_per_invoice", "fieldtype": "Float", "precision": 4, "width": 150},
	]


def group_rows(rows, key):
	groups = {}
	for row in rows:
		if row.status == "Duplicate" and not flt(row.ai_cost):
			continue
		name = row.get(key) or _("Not set")
		g = groups.setdefault(
			name,
			frappe._dict({key: name, "invoices": 0, "receipts": 0, "failed": 0, "items_read": 0, "items_matched": 0, "total_tokens": 0, "ai_cost": 0, "invoice_cost": 0}),
		)
		# Every AI call costs money, duplicates included.
		g.total_tokens += row.total_tokens or 0
		g.ai_cost += flt(row.ai_cost)
		if row.status == "Duplicate":
			continue
		g.invoices += 1
		g.invoice_cost += flt(row.ai_cost)
		g.receipts += 1 if row.purchase_receipt else 0
		g.failed += 1 if row.status == "Failed" else 0
		g.items_read += row.items_read or 0
		g.items_matched += row.items_matched or 0
	for g in groups.values():
		g.accuracy = round(100 * g.items_matched / g.items_read, 1) if g.items_read else 0
		g.cost_per_invoice = g.invoice_cost / g.invoices if g.invoices else 0
	return sorted(groups.values(), key=lambda g: -g.invoices)


def get_summary(rows):
	cost = sum(flt(r.ai_cost) for r in rows)
	tokens = sum(r.total_tokens or 0 for r in rows)
	rows = [r for r in rows if r.status != "Duplicate"]
	invoice_cost = sum(flt(r.ai_cost) for r in rows)
	read = sum(r.items_read or 0 for r in rows)
	matched = sum(r.items_matched or 0 for r in rows)
	receipts = sum(1 for r in rows if r.purchase_receipt)
	accuracy = round(100 * matched / read, 1) if read else 0
	return [
		{"label": _("Invoices Sent"), "value": len(rows), "datatype": "Int"},
		{"label": _("Purchase Receipts Created"), "value": receipts, "datatype": "Int", "indicator": "Green"},
		{"label": _("Items Read"), "value": read, "datatype": "Int"},
		{"label": _("Items Matched"), "value": matched, "datatype": "Int"},
		{"label": _("Item Accuracy"), "value": f"{accuracy}%", "datatype": "Data", "indicator": "Green" if accuracy >= 80 else "Orange"},
		{"label": _("Tokens Used"), "value": tokens, "datatype": "Int"},
		{"label": _("AI Cost (USD)"), "value": f"$ {cost:,.4f}", "datatype": "Data", "indicator": "Blue"},
		{"label": _("Cost per Invoice (USD)"), "value": f"$ {invoice_cost / len(rows):,.4f}" if rows else "$ 0", "datatype": "Data", "indicator": "Blue"},
	]


def get_chart(rows):
	by_status = {}
	for row in rows:
		by_status[row.status] = by_status.get(row.status, 0) + 1
	if not by_status:
		return None
	return {
		"data": {"labels": list(by_status), "datasets": [{"name": _("Invoices"), "values": list(by_status.values())}]},
		"type": "donut",
		"height": 220,
	}
