"""Build the Purchase Receipt from matched invoice lines."""

from collections import OrderedDict

import frappe
from frappe import _
from frappe.utils import flt, nowdate


def find_existing_receipt(supplier, bill_no):
	"""A non-cancelled Purchase Receipt already booked for this supplier invoice."""
	if not (supplier and bill_no):
		return None
	meta = frappe.get_meta("Purchase Receipt")
	for field in ("bill_no", "supplier_delivery_note"):
		if not meta.has_field(field):
			continue
		existing = frappe.db.get_value(
			"Purchase Receipt", {"supplier": supplier, field: bill_no, "docstatus": ["<", 2]}, "name"
		)
		if existing:
			return existing
	return None


def create_purchase_receipt(settings, supplier, lines, header):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

	matched = [line for line in lines if line.get("matched")]
	if not matched:
		frappe.throw(_("No matched lines"))

	po_lines = OrderedDict()
	for line in matched:
		if line.get("purchase_order_item"):
			po_lines.setdefault(line["purchase_order"], []).append(line["purchase_order_item"])

	pr = None
	for purchase_order, children in po_lines.items():
		pr = make_purchase_receipt(purchase_order, target_doc=pr, args={"filtered_children": children})

	if pr is None:
		pr = frappe.new_doc("Purchase Receipt")
		pr.supplier = supplier
		pr.company = settings.company

	by_po_item = {line["purchase_order_item"]: line for line in matched if line.get("purchase_order_item")}
	for row in pr.items:
		line = by_po_item.get(row.purchase_order_item)
		if not line:
			continue
		qty = flt(line.get("qty")) or flt(row.qty)
		row.qty = qty
		row.received_qty = qty
		row.rejected_qty = 0
		row.stock_qty = qty * flt(row.conversion_factor or 1)

	for line in matched:
		if line.get("purchase_order_item"):
			continue
		pr.append(
			"items",
			{
				"item_code": line["item_code"],
				"qty": flt(line.get("qty")) or 1,
				"rate": flt(line.get("rate")),
				"warehouse": settings.set_warehouse,
			},
		)

	pr.posting_date = nowdate()
	pr.set_posting_time = 0
	pr.supplier_delivery_note = header.get("bill_no")
	if pr.meta.has_field("bill_no"):
		pr.bill_no = header.get("bill_no")
	if pr.meta.has_field("bill_date") and header.get("bill_date"):
		pr.bill_date = header.get("bill_date")
	if pr.meta.has_field("branch") and not pr.get("branch") and settings.branch:
		pr.branch = settings.branch
	if settings.set_warehouse and not pr.set_warehouse:
		pr.set_warehouse = settings.set_warehouse

	for row in pr.items:
		if not row.warehouse and settings.set_warehouse:
			row.warehouse = settings.set_warehouse
		if row.meta.has_field("branch") and not row.get("branch"):
			row.branch = pr.get("branch") or settings.branch

	if not po_lines:
		pr.run_method("set_missing_values")

	pr.insert()
	if settings.submit_receipt:
		pr.submit()
	return pr


def attach_file(file_url, doctype, name):
	if not file_url:
		return
	frappe.get_doc(
		{
			"doctype": "File",
			"file_url": file_url,
			"attached_to_doctype": doctype,
			"attached_to_name": name,
			"is_private": 1,
		}
	).insert(ignore_permissions=True)
