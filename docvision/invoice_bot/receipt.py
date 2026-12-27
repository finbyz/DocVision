"""Build the Purchase Receipt from matched invoice lines."""

import re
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

	# The AI can misread a separator ("GSTI26-27/199" for "GST/26-27/199") and stores
	# may drop leading zeros ("G/602/26-27" for "G/0602/26-27"). Same supplier and the
	# same numbers in the same order is the same invoice.
	numbers = bill_numbers(bill_no)
	if not numbers or sum(len(n) for n in numbers) < 3:
		return None
	key = max(numbers, key=len)
	for field in ("bill_no", "supplier_delivery_note"):
		if not meta.has_field(field):
			continue
		for row in frappe.get_all(
			"Purchase Receipt",
			filters={"supplier": supplier, "docstatus": ["<", 2], field: ["like", f"%{key}%"]},
			fields=["name", field],
			limit=500,
		):
			if bill_numbers(row.get(field)) == numbers:
				return row.name
	return None


def bill_numbers(bill_no):
	"""The digit groups of a bill number without leading zeros: G/0602/26-27 -> 602, 26, 27."""
	return [n.lstrip("0") or "0" for n in re.findall(r"\d+", bill_no or "")]


def create_purchase_receipt(settings, supplier, lines, header):
	from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_receipt

	matched = [line for line in lines if line.get("matched")]
	if not matched:
		frappe.throw(_("No matched lines"))

	# One invoice line can fill several PO lines (see matching.allocate); two invoice
	# lines can also share one PO line. Sum per PO line.
	po_lines = OrderedDict()
	by_po_item = {}
	for line in matched:
		for allocation in line.get("allocations") or []:
			po_line = allocation["po_line"]
			children = po_lines.setdefault(po_line.purchase_order, [])
			if po_line.name not in children:
				children.append(po_line.name)
			total = by_po_item.setdefault(po_line.name, {"qty": 0, "pieces": 0})
			total["qty"] += flt(allocation["qty"])
			total["pieces"] += flt(allocation.get("pieces"))

	pr = None
	for purchase_order, children in po_lines.items():
		pr = make_purchase_receipt(purchase_order, target_doc=pr, args={"filtered_children": children})

	if pr is None:
		pr = frappe.new_doc("Purchase Receipt")
		pr.supplier = supplier
		pr.company = settings.company

	for row in pr.items:
		total = by_po_item.get(row.purchase_order_item)
		if not total:
			continue
		qty = total["qty"] or flt(row.qty)
		row.qty = qty
		row.received_qty = qty
		row.rejected_qty = 0
		if total["pieces"] and qty:
			# Castings: bought by weight, stocked by piece. The actual weight per piece
			# differs from the PO, so the conversion factor is set from this delivery.
			row.conversion_factor = total["pieces"] / qty
		row.stock_qty = qty * flt(row.conversion_factor or 1)
		if row.meta.has_field("received_stock_qty"):
			row.received_stock_qty = row.stock_qty

	for line in matched:
		if line.get("allocations"):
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

	# Fixed "Actual" charges on the PO (testing, freight) are for the whole order, but
	# ERPNext copies them in full to every receipt. Leave them out; the store adds the
	# charges this invoice actually bills. Set to zero rather than removed, because the
	# GST rows are "On Previous Row Total" and point at them.
	fixed = [row for row in pr.get("taxes") or [] if row.charge_type == "Actual" and flt(row.tax_amount)]
	if fixed:
		pr.flags.dropped_charges = [(row.account_head, flt(row.tax_amount)) for row in fixed]
		for row in fixed:
			row.tax_amount = 0
		pr.calculate_taxes_and_totals()

	pr.insert()
	return pr  # processor.run submits it when Submit Receipt is on and nothing needs checking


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
