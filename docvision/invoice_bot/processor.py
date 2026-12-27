"""Background job: invoice file → AI read → match → Purchase Receipt → Telegram reply."""

import base64
import json
import time

import frappe
from frappe.utils import cint, flt

from docvision.invoice_bot import matching, telegram
from docvision.invoice_bot.extraction import ExtractionError, UsageTracker, read_invoice, to_jpeg_base64
from docvision.invoice_bot.receipt import attach_file, create_purchase_receipt, find_existing_receipt
from docvision.invoice_bot.telegram import esc

MAX_UNMATCHED_IN_REPLY = 15


class StopProcessing(Exception):
	"""Ends processing with a reason the user is told."""


def process_request(request_name, file_id):
	request = frappe.get_doc("Invoice Bot Request", request_name)
	if request.status != "Queued":
		return

	settings = frappe.get_single("Invoice Bot Settings")
	request.db_set("status", "Processing", commit=True)
	started = time.monotonic()

	state = {"pr": None, "existing": None, "pages": 1, "usage": UsageTracker()}
	try:
		frappe.set_user(get_run_as_user(settings))
		run(request, settings, file_id, state)
	except (StopProcessing, ExtractionError) as e:
		frappe.db.rollback()
		request.status = "Failed"
		request.error_message = str(e)
	except Exception:
		frappe.db.rollback()
		summary = error_summary()
		safe_log_error(f"Invoice Bot: processing failed ({request_name})")
		request.status = "Failed"
		request.error_message = summary

	request.processing_seconds = round(time.monotonic() - started, 1)
	try:
		set_usage(request, state["usage"])
		request.reply_message = build_reply(request, settings, state)
	except Exception:
		safe_log_error(f"Invoice Bot: could not build reply ({request_name})")
		request.reply_message = request.reply_message or (
			f"⚠️ Invoice {request.name} finished with status {request.status}, but the reply could not be built. "
			"Please check it in ERP."
		)
	frappe.set_user("Administrator")
	try:
		request.save(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		# Never leave the request stuck in "Processing": write the outcome directly.
		frappe.db.rollback()
		safe_log_error(f"Invoice Bot: could not save result ({request_name})")
		request.db_set(
			{
				"status": request.status,
				"error_message": request.error_message,
				"reply_message": request.reply_message,
				**{field: request.get(field) for field in USAGE_FIELDS},
			},
			commit=True,
		)
	buttons = None
	receipt = request.purchase_receipt or state.get("existing")
	if receipt:
		from docvision.invoice_bot.actions import receipt_buttons

		buttons = receipt_buttons(receipt)
	telegram.send_message(request.chat_id, request.reply_message, reply_to=request.message_id, buttons=buttons)


def get_run_as_user(settings):
	"""The ERP user receipts are created as. Never falls back to Administrator."""
	user = settings.run_as_user
	if not user or not frappe.db.get_value("User", user, "enabled"):
		raise StopProcessing("The bot's Run As User is not set or is disabled. Ask your ERP admin.")
	return user


USAGE_FIELDS = ("ai_model", "input_tokens", "output_tokens", "total_tokens", "ai_cost", "cost_source")


def set_usage(request, tracker):
	"""Record what the AI call used and cost, even when processing failed later."""
	if not (tracker.input_tokens or tracker.output_tokens):
		return
	cost, source = tracker.cost()
	request.ai_model = request.ai_model or tracker.model  # keep the configured model name
	request.input_tokens = tracker.input_tokens
	request.output_tokens = tracker.output_tokens
	request.total_tokens = tracker.input_tokens + tracker.output_tokens
	request.ai_cost = cost or 0
	request.cost_source = source


STUCK_AFTER_MINUTES = 30  # longer than the 15 minute job timeout


def fail_stuck_requests():
	"""Scheduled: mark requests left in Queued or Processing (worker killed, timeout) as Failed."""
	cutoff = frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-STUCK_AFTER_MINUTES)
	for name in frappe.get_all(
		"Invoice Bot Request",
		filters={"status": ["in", ["Queued", "Processing"]], "modified": ["<", cutoff]},
		pluck="name",
	):
		frappe.db.set_value(
			"Invoice Bot Request",
			name,
			{"status": "Failed", "error_message": "Processing did not finish (timed out or the worker stopped)."},
		)
	frappe.db.commit()


def safe_log_error(title):
	"""Log to Error Log, but never let a failure here hide the bot's reply."""
	try:
		frappe.log_error(title, frappe.get_traceback())
	except Exception:
		frappe.db.rollback()
		frappe.logger("invoice_bot").exception(title)


def run(request, settings, file_id, state):
	content = telegram.download_file(file_id)
	image_b64 = None
	try:
		image_b64, state["pages"] = to_jpeg_base64(content, request.file_type)
	finally:
		save_invoice_file(request, content, image_b64)
		frappe.db.commit()  # keep the file even if a later step fails

	data, model = read_invoice(
		settings.ai_agent, image_b64, tracker=state["usage"], reference=(request.doctype, request.name)
	)
	request.ai_agent = settings.ai_agent
	request.ai_model = model
	request.ai_response = json.dumps(data, indent=1, default=str)

	request.supplier_name_read = data.get("supplier_name")
	request.supplier_gstin_read = data.get("supplier_gstin")
	request.bill_no = (data.get("bill_no") or "").strip()
	request.bill_date = matching.parse_date(data.get("bill_date"))
	request.po_no_read = data.get("po_no")
	request.invoice_total = flt(data.get("total_amount"))

	lines = [
		{
			"line_no": cint(item.get("line_no")) or idx,
			"description": (item.get("description") or "").strip(),
			"supplier_item_code": (item.get("supplier_item_code") or "").strip(),
			"hsn": item.get("hsn_code"),
			"qty": flt(item.get("qty")),
			"uom": item.get("uom"),
			"rate": flt(item.get("rate")),
			"amount": flt(item.get("amount")),
		}
		for idx, item in enumerate(data.get("items") or [], start=1)
	]

	if data.get("is_invoice") is False:
		raise StopProcessing("This does not look like a supplier invoice.")
	if not lines:
		raise StopProcessing("No item lines could be read. Please send a clearer photo.")

	supplier, how = matching.match_supplier(request.supplier_name_read, request.supplier_gstin_read)
	purchase_order = matching.find_purchase_order(request.po_no_read, supplier)
	if purchase_order and not supplier:
		supplier = frappe.db.get_value("Purchase Order", purchase_order, "supplier")
	request.supplier = supplier
	request.purchase_order = purchase_order

	try:
		if not supplier:
			raise StopProcessing(how)
		if not request.bill_no:
			raise StopProcessing(
				"The invoice number could not be read. Send a clearer photo with the invoice number visible."
			)

		# Serialise per supplier so two people sending the same invoice at once cannot
		# both pass the duplicate check. Commit first so the check below reads fresh
		# data; the row lock is held until the receipt is committed or rolled back.
		frappe.db.commit()
		frappe.db.get_value("Supplier", supplier, "name", for_update=True)
		existing = find_existing_receipt(supplier, request.bill_no)
		if existing:
			state["existing"] = existing
			request.purchase_receipt = existing
			request.status = "Duplicate"
			return

		branch = frappe.db.get_value("Invoice Bot User", request.invoice_bot_user, "branch") if request.invoice_bot_user else None
		match_items(lines, settings, supplier, purchase_order, branch)
	finally:
		set_lines(request, lines)

	if not request.items_matched:
		raise StopProcessing("None of the invoice items match a pending Purchase Order line for this supplier.")

	pr = create_purchase_receipt(settings, supplier, lines, {"bill_no": request.bill_no, "bill_date": request.bill_date})
	attach_file(request.invoice_file, "Purchase Receipt", pr.name)
	pr.add_comment("Comment", f"Created by the Telegram invoice bot from {request.name}.")
	state["pr"] = pr
	request.purchase_receipt = pr.name
	request.status = "Completed" if request.items_matched == request.items_read else "Needs Review"


def save_invoice_file(request, content, image_b64=None):
	"""Attach the invoice to the request.

	The original is kept when it fits the site's upload limit. A larger file
	(a photo sent "as file" is often 3-10 MB) is stored as the resized JPEG the
	AI read, so the limit never stops the invoice from being processed.
	"""
	from frappe.utils.file_manager import get_max_file_size

	file_name, data = request.file_name, content
	if len(content) > get_max_file_size():
		if not image_b64:
			return
		data = base64.b64decode(image_b64)
		file_name = (request.file_name or "invoice").rsplit(".", 1)[0] + ".jpg"

	try:
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": file_name,
				"content": data,
				"is_private": 1,
				"attached_to_doctype": "Invoice Bot Request",
				"attached_to_name": request.name,
				"attached_to_field": "invoice_file",
			}
		).insert(ignore_permissions=True)
		request.invoice_file = file_doc.file_url
	except Exception:
		# Frappe rejects some files on save (damaged PDFs, PDFs with scripts). A missing
		# attachment must not stop processing or hide the real reason from the user.
		frappe.db.rollback()
		frappe.clear_messages()
		frappe.log_error(f"Invoice Bot: could not attach file ({request.name})", frappe.get_traceback())


def match_items(lines, settings, supplier, purchase_order, branch=None):
	po_threshold = cint(settings.po_item_match_threshold) or 70
	if purchase_order:
		matching.match_lines_to_po(lines, matching.get_open_po_lines([purchase_order]), po_threshold, purchase_order)

	if settings.match_open_purchase_orders and any(not line.get("matched") for line in lines):
		used = {line.get("purchase_order_item") for line in lines if line.get("matched")}
		open_lines = [p for p in matching.get_open_po_lines(supplier=supplier, branch=branch) if p.name not in used]
		pending = [line for line in lines if not line.get("matched")]
		matching.match_lines_to_po(pending, open_lines, po_threshold, purchase_order)

	po_required = frappe.db.get_single_value("Buying Settings", "po_required") == "Yes"
	if not po_required:
		matching.match_lines_to_items(lines, supplier, cint(settings.item_match_threshold) or 88)

	for line in lines:
		if line.get("matched"):
			po_line = line.get("_po_line")
			if po_line and line.get("uom") and matching.norm_code(line["uom"]) != matching.norm_code(po_line.uom):
				line["note"] = f"Invoice UOM {line['uom']}, PO UOM {po_line.uom}. Check the qty."
			elif po_line and flt(line.get("qty")) > flt(po_line.pending_qty):
				line["note"] = f"Invoice qty is more than the pending PO qty ({flt(po_line.pending_qty)})."
			continue
		line["match_method"] = "Not Matched"
		if line.get("_ambiguous"):
			line["note"] = f"Could be {line['_ambiguous']}. Not picked automatically."
		elif po_required:
			line["note"] = "No pending PO line for this item."
		else:
			line["note"] = "No pending PO line or Item master match."


def set_lines(request, lines):
	request.set("items", [])
	for line in lines:
		request.append(
			"items",
			{
				"line_no": line["line_no"],
				"description_read": line["description"],
				"supplier_item_code_read": line["supplier_item_code"],
				"hsn_read": line["hsn"],
				"qty": line["qty"],
				"uom_read": line["uom"],
				"rate": line["rate"],
				"amount": line["amount"],
				"matched": line.get("matched", 0),
				"item_code": line.get("item_code"),
				"match_method": line.get("match_method"),
				"match_score": line.get("match_score"),
				"purchase_order": line.get("purchase_order"),
				"purchase_order_item": line.get("purchase_order_item"),
				"note": line.get("note"),
			},
		)
	request.items_read = len(lines)
	request.items_matched = sum(1 for line in lines if line.get("matched"))
	request.accuracy = round(100 * request.items_matched / request.items_read, 1) if lines else 0


def error_summary():
	"""A short, safe reason for an unexpected failure (the full traceback is in Error Log)."""
	messages = [m for m in (frappe.local.message_log or []) if m]
	if messages:
		last = messages[-1]
		text = last.get("message") if isinstance(last, dict) else str(last)
		text = frappe.utils.strip_html(frappe.as_unicode(text))
		frappe.local.message_log = []
		return f"Could not finish: {text[:300]}"
	return "System error while processing. The team has been notified in the Error Log."


def build_reply(request, settings, state):
	parts = []
	if request.status == "Duplicate":
		parts.append(
			f"♻️ Invoice <b>{esc(request.bill_no)}</b> from {esc(request.supplier)} is already in "
			f"Purchase Receipt <b>{esc(state['existing'])}</b>. Nothing new was created."
		)
		return "\n".join(parts)

	if request.purchase_receipt:
		draft = "" if settings.submit_receipt else " (Draft)"
		icon = "✅" if request.status == "Completed" else "⚠️"
		parts.append(f"{icon} Purchase Receipt <b>{esc(request.purchase_receipt)}</b> created{draft}")
	else:
		parts.append("❌ No Purchase Receipt was created.")
		if request.error_message:
			parts.append(f"Reason: {esc(request.error_message)}")

	header = []
	if request.supplier or request.supplier_name_read:
		header.append(f"Supplier: {esc(request.supplier or request.supplier_name_read)}")
	if request.bill_no:
		header.append(f"Invoice: {esc(request.bill_no)}" + (f" dt {request.get_formatted('bill_date')}" if request.bill_date else ""))
	pos = sorted({row.purchase_order for row in request.items if row.purchase_order})
	if not pos and request.purchase_order:
		pos = [request.purchase_order]
	if pos:
		header.append(f"PO: {esc(', '.join(pos))}")
	elif request.po_no_read:
		header.append(f"PO on invoice: {esc(request.po_no_read)} (not found open in ERP)")
	if header:
		parts.append("\n".join(header))

	# Lines get a match_method only once matching has run; before that, just count them.
	matched_attempted = any(row.match_method for row in request.items)
	if request.items_read and matched_attempted:
		parts.append(f"Items matched: <b>{request.items_matched} of {request.items_read}</b> ({flt(request.accuracy):.0f}%)")
	elif request.items_read:
		parts.append(f"Items read: {request.items_read}. Not matched yet, see the reason above.")

	unmatched = [row for row in request.items if not row.matched] if matched_attempted else []
	if unmatched:
		lines = ["Not matched:"]
		for row in unmatched[:MAX_UNMATCHED_IN_REPLY]:
			qty = f" – {flt(row.qty):g} {esc(row.uom_read or '')}".rstrip() if row.qty else ""
			lines.append(f"{row.line_no}. {esc((row.description_read or '')[:80])}{qty}\n    <i>{esc(row.note or '')}</i>")
		if len(unmatched) > MAX_UNMATCHED_IN_REPLY:
			lines.append(f"…and {len(unmatched) - MAX_UNMATCHED_IN_REPLY} more. See {esc(request.name)} in ERP.")
		parts.append("\n".join(lines))

	warnings = [row for row in request.items if row.matched and row.note]
	if warnings:
		parts.append("Check:\n" + "\n".join(f"{row.line_no}. {esc(row.item_code)}: {esc(row.note)}" for row in warnings[:10]))

	if state["pages"] > 1:
		parts.append(f"ℹ️ The PDF has {state['pages']} pages. Only page 1 was read.")
	if request.purchase_receipt and not settings.submit_receipt:
		parts.append("Tap Print to check the receipt, then Submit.")
	parts.append(f"Ref: {esc(request.name)}")
	return "\n\n".join(parts)
