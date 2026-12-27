"""Background job: invoice file → AI read → match → Purchase Receipt → Telegram reply."""

import base64
import json
import time

import frappe
from frappe.utils import cint, flt

from docvision.invoice_bot import matching, telegram
from docvision.invoice_bot.extraction import (
	ExtractionError,
	UsageTracker,
	pages_supported,
	read_invoice,
	to_jpeg_pages,
)
from docvision.invoice_bot.receipt import attach_file, create_purchase_receipt, find_existing_receipt
from docvision.invoice_bot.telegram import esc

MAX_UNMATCHED_IN_REPLY = 15


class StopProcessing(Exception):
	"""Ends processing with a reason the user is told."""


class AskStore(Exception):
	"""The AI needs an answer from the store before the receipt can be made."""


def process_request(request_name, file_id=None, as_printed=False):
	"""Process one invoice. Runs again after the store answers the bot's question
	(read again with the answer) or taps "Go ahead as printed" (as_printed: read again
	without the unclear instructions; the first reading may have half applied them)."""
	request = frappe.get_doc("Invoice Bot Request", request_name)
	if request.status != "Queued":
		return

	settings = frappe.get_single("Invoice Bot Settings")
	request.db_set("status", "Processing", commit=True)
	started = time.monotonic()

	state = {"pr": None, "existing": None, "pages": 1, "usage": UsageTracker()}
	# A second round adds its AI usage to the first one's.
	state["previous_usage"] = {f: request.get(f) or 0 for f in ("input_tokens", "output_tokens", "ai_cost")}
	try:
		frappe.set_user(get_run_as_user(settings))
		run(request, settings, file_id, state, as_printed)
	except AskStore as e:
		request.status = "Waiting for Answer"
		request.bot_question = str(e)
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
		set_usage(request, state["usage"], state.get("previous_usage"))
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
	if request.status == "Waiting for Answer":
		from docvision.invoice_bot.actions import question_buttons

		buttons = question_buttons(request.name)
	elif receipt:
		from docvision.invoice_bot.actions import receipt_buttons

		buttons = receipt_buttons(receipt)
	telegram.send_message(request.chat_id, request.reply_message, reply_to=request.message_id, buttons=buttons)
	if state.get("missing_pos") or state.get("done_pos"):
		telegram.send_message(
			request.chat_id,
			missing_po_message(state.get("missing_pos") or {}, state.get("done_pos")),
			reply_to=request.message_id,
		)


def missing_po_message(missing, done=None):
	"""Second message: PO numbers on the invoice whose lines were left out, and why."""

	def rows(pos):
		return "\n".join(f"• PO <b>{esc(po)}</b> (line {', '.join(nos)})" for po, nos in sorted(pos.items()))

	parts = []
	if missing:
		parts.append(
			"⚠️ I could not find these PO numbers open in the system for this supplier, so their lines "
			"were <b>not added</b> to the receipt:\n" + rows(missing) + "\n\nCheck the PO number on the invoice. "
			"If it is right, the PO may be closed or not yet approved in ERP."
		)
	if done:
		parts.append(
			"⚠️ These POs are already fully received in ERP, and no other PO on this invoice has the "
			"item pending, so their lines were <b>not added</b>:\n" + rows(done) + "\n\nCheck whether this "
			"material was already received on another receipt."
		)
	return "\n\n".join(parts)


def get_run_as_user(settings):
	"""The ERP user receipts are created as. Never falls back to Administrator."""
	user = settings.run_as_user
	if not user or not frappe.db.get_value("User", user, "enabled"):
		raise StopProcessing("The bot's Run As User is not set or is disabled. Ask your ERP admin.")
	return user


USAGE_FIELDS = ("ai_model", "input_tokens", "output_tokens", "total_tokens", "ai_cost", "cost_source")


def set_usage(request, tracker, previous=None):
	"""Record what the AI call used and cost, even when processing failed later."""
	if not (tracker.input_tokens or tracker.output_tokens):
		return
	cost, source = tracker.cost()
	previous = previous or {}
	request.ai_model = request.ai_model or tracker.model  # keep the configured model name
	request.input_tokens = tracker.input_tokens + cint(previous.get("input_tokens"))
	request.output_tokens = tracker.output_tokens + cint(previous.get("output_tokens"))
	request.total_tokens = request.input_tokens + request.output_tokens
	request.ai_cost = (cost or 0) + flt(previous.get("ai_cost"))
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


def run(request, settings, file_id, state, as_printed=False):
	first_round = not request.invoice_file
	content = telegram.download_file(file_id)
	images = []
	try:
		images, state["pages"] = to_jpeg_pages(content, request.file_type, pages_supported(settings.ai_agent))
		state["pages_read"] = len(images)
	finally:
		if first_round:
			save_invoice_file(request, content, images[0] if images else None)
			frappe.db.commit()  # keep the file even if a later step fails

	answered = bool(request.user_answer) and not as_printed
	data, model = read_invoice(
		settings.ai_agent,
		images,
		caption="" if as_printed else (request.caption or ""),
		tracker=state["usage"],
		reference=(request.doctype, request.name),
		question=request.bot_question if answered else "",
		answer=request.user_answer if answered else "",
	)
	request.ai_agent = settings.ai_agent
	request.ai_model = model
	request.ai_response = json.dumps(data, indent=1, default=str)
	question = (data.get("question") or "").strip()
	# When the AI asks, the instruction was unclear: nothing from it counts as applied.
	request.instructions_applied = None if question else ((data.get("instructions_applied") or "").strip() or None)
	if as_printed and request.caption:
		state["not_applied"] = True

	request.supplier_name_read = data.get("supplier_name")
	request.supplier_gstin_read = data.get("supplier_gstin")
	request.bill_no = (data.get("bill_no") or "").strip()
	request.bill_date = sane_bill_date(matching.parse_date(data.get("bill_date")))
	request.po_no_read = data.get("po_no")
	request.invoice_total = flt(data.get("total_amount"))

	lines = [
		{
			"line_no": cint(item.get("line_no")) or idx,
			"description": (item.get("description") or "").strip(),
			"supplier_item_code": (item.get("supplier_item_code") or "").strip(),
			"hsn": item.get("hsn_code"),
			"po_no": (item.get("po_no") or "").strip(),
			"qty": flt(item.get("qty")),
			"pieces": flt(item.get("pieces")),
			"uom": item.get("uom"),
			"rate": flt(item.get("rate")),
			"amount": flt(item.get("amount")),
		}
		for idx, item in enumerate(data.get("items") or [], start=1)
	]

	if not lines and request.instructions_applied:
		raise StopProcessing("All lines were left out as you asked, so nothing was created.")
	if data.get("is_invoice") is False:
		raise StopProcessing("This does not look like a supplier invoice.")
	if not lines:
		raise StopProcessing("No item lines could be read. Please send a clearer photo.")

	if question and not as_printed and not request.user_answer:
		raise AskStore(question[:500])
	# Asked once already (or told to go ahead): carry on, and show what is still unsure.
	state["unsure"] = question if question and answered else None

	supplier, how = matching.match_supplier(request.supplier_name_read, request.supplier_gstin_read)
	purchase_order = matching.find_purchase_order(request.po_no_read, supplier)
	resolve_line_pos(lines, supplier)
	if request.po_no_read and not purchase_order and matching.looks_like_our_po(request.po_no_read):
		# The invoice names one of our PO numbers that is not open in ERP: its lines
		# are not guessed against other POs.
		for line in lines:
			if not line.get("_po") and not line.get("_po_missing") and not line.get("_po_done"):
				line["_po_missing"] = request.po_no_read.strip()
	if not purchase_order:
		purchase_order = next((line["_po"] for line in lines if line.get("_po")), None)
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
		missing, done = {}, {}
		for line in lines:
			if line.get("_po_missing") and not line.get("_po"):
				missing.setdefault(line["_po_missing"], []).append(str(line["line_no"]))
			elif line.get("_po_done") and not line.get("matched"):
				done.setdefault(line["_po_done"], []).append(str(line["line_no"]))
		state["missing_pos"] = missing
		state["done_pos"] = done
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
	if settings.submit_receipt:
		state["held"] = review_reasons(request, lines, pr, state)
		if not state["held"]:
			pr.submit()


def review_reasons(request, lines, pr, state):
	"""Why a receipt the bot could submit on its own should stay a draft for the store."""
	reasons = []
	if request.items_matched != request.items_read:
		reasons.append("some lines were not matched")
	if any(line.get("_review") for line in lines if line.get("matched")):
		reasons.append("some lines need checking")
	if request.instructions_applied or state.get("unsure") or state.get("not_applied"):
		reasons.append("your instructions changed the invoice")
	if pr.flags.dropped_charges:
		reasons.append("PO charges were left out")
	if request.invoice_total and abs(flt(pr.grand_total) - flt(request.invoice_total)) > 1:
		reasons.append("the receipt total differs from the invoice")
	return reasons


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


def resolve_line_pos(lines, supplier):
	"""Find the open Purchase Order for the PO number printed on each line (delivery memos list one per line)."""
	found = {}
	for line in lines:
		po_no = line.get("po_no") or po_number_in_line(line, supplier)
		if not po_no:
			continue
		if not matching.looks_like_our_po(po_no):
			# Not one of our PO numbers (the supplier's own order number read into the
			# PO field): ignore it, the line goes with the invoice's PO.
			continue
		if po_no not in found:
			found[po_no] = matching.find_purchase_order(po_no, supplier)
		if found[po_no]:
			line["_po"] = found[po_no]
			if not same_po_number(po_no, found[po_no]):
				line["_po_taken"] = po_no
		elif done_po_status(po_no, supplier):
			# The PO exists but is already fully received: suppliers repeat an old PO
			# number; the item may still be pending on another PO of this invoice.
			line["_po_done"] = po_no
		else:
			line["_po_missing"] = po_no


def done_po_status(po_no, supplier):
	"""Status of a submitted PO of this supplier that is no longer open for receipt."""
	if not supplier:
		return None
	return frappe.db.get_value(
		"Purchase Order", {"name": po_no.strip().upper(), "supplier": supplier, "docstatus": 1}, "status"
	)


def po_number_in_line(line, supplier):
	"""A PO number printed elsewhere on the line, e.g. read into the item code column
	("SD2600440") or in the text ("PO No SD2600440 Line 7"). Only exact open POs of
	this supplier count, so a supplier's own codes are never taken for a PO."""
	import re

	for field in ("supplier_item_code", "description"):
		for token in matching.PO_NAME_RE.findall((line.get(field) or "").upper()):
			po = matching.find_purchase_order(token, supplier) if supplier else None
			if po and same_po_number(token, po):
				if field == "supplier_item_code":
					line["supplier_item_code"] = ""  # it was the PO number, not an item code
				return token
	return None


def sane_bill_date(bill_date):
	"""Drop a date that cannot be right (a misread year like 2016, or a future date);
	the receipt then simply has no bill date and the store fills it in."""
	from frappe.utils import add_days, getdate, nowdate

	if not bill_date:
		return None
	date = getdate(bill_date)
	if date > getdate(add_days(nowdate(), 1)) or date < getdate(add_days(nowdate(), -365)):
		return None
	return date


def same_po_number(read, name):
	"""True when the ERP name is the printed number, maybe with an amendment suffix (-1)."""
	import re

	base = matching.norm_code(re.sub(r"-\d+$", "", name))
	return base in matching.norm_code(read)


WITHIN_PO_THRESHOLD = 45  # inside one PO's few items, the closest one is taken from this score


def same_uom(a, b):
	"""SETS and Set, KGS and Kg, Nos and No are the same unit."""
	pieces = {"NO", "NOS", "NUMBER", "NUMBERS", "PC", "PCS", "PIECE", "PIECES", "EA", "EACH", "UNIT", "UNITS"}

	def unit(u):
		code = matching.norm_code(u)
		return "NOS" if code in pieces else code.rstrip("S")

	return unit(a) == unit(b)


def match_items(lines, settings, supplier, purchase_order, branch=None):
	po_threshold = cint(settings.po_item_match_threshold) or 70
	remaining = {}  # open qty per PO line, shared by all passes

	# 1. A line whose PO is found is matched only against that PO's own items. A PO
	#    has a handful of items, so the most likely one is taken even when the names
	#    differ a lot (short names, cut names); clear clashes still rule items out.
	by_po = {}
	for line in lines:
		if line.get("_po"):
			by_po.setdefault(line["_po"], []).append(line)
	for po, group in by_po.items():
		matching.match_lines_to_po(group, matching.get_open_po_lines([po]), WITHIN_PO_THRESHOLD, po, remaining)

	# 2. A line whose printed PO is already fully received: take the item from the
	#    other POs on this invoice (as the store does), never from unrelated POs.
	done = [line for line in lines if line.get("_po_done")]
	invoice_pos = [po for po in dict.fromkeys([purchase_order, *by_po]) if po]
	if done and invoice_pos:
		matching.match_lines_to_po(
			done, matching.get_open_po_lines(invoice_pos), WITHIN_PO_THRESHOLD, purchase_order, remaining
		)

	# 3. A line whose printed PO is not in ERP is left out; never guessed elsewhere.
	rest = [line for line in lines if not line.get("_po") and not line.get("_po_missing") and not line.get("_po_done")]

	# 4. Lines with no PO of their own: the invoice's PO, then the supplier's open POs.
	if purchase_order and rest:
		matching.match_lines_to_po(
			rest, matching.get_open_po_lines([purchase_order]), WITHIN_PO_THRESHOLD, purchase_order, remaining
		)
	if settings.match_open_purchase_orders and any(not line.get("matched") for line in rest):
		open_lines = matching.get_open_po_lines(supplier=supplier, branch=branch)
		matching.match_lines_to_po(rest, open_lines, po_threshold, purchase_order, remaining)

	po_required = frappe.db.get_single_value("Buying Settings", "po_required") == "Yes"
	if not po_required:
		matching.match_lines_to_items(rest, supplier, cint(settings.item_match_threshold) or 88)

	for line in lines:
		notes = []

		def check(text, line=line, notes=notes):
			"""A note the store must look at: also keeps an auto-submitted receipt as a draft."""
			notes.append(text)
			line["_review"] = True

		if line.get("_po_missing"):
			notes.append(f"PO {line['_po_missing']} is not found open in ERP for this supplier, so this line was not added.")
		if line.get("_po_done") and line.get("matched"):
			check(
				f"Invoice says PO {line['_po_done']}, which is already fully received; "
				f"taken from PO {line.get('purchase_order')}. Check it."
			)
		if line.get("_po_taken"):
			check(f"PO read as {line['_po_taken']}, taken as {line['_po']} (closest open PO). Check it.")
		if line.get("matched"):
			allocations = line.get("allocations") or []
			po_line = line.get("_po_line")
			by_pieces = any(a.get("pieces") for a in allocations)
			if po_line and not by_pieces and line.get("uom") and not same_uom(line["uom"], po_line.uom):
				check(f"Invoice UOM {line['uom']}, PO UOM {po_line.uom}. Check the qty.")
			if line.get("_weight_from") == "amount":
				notes.append(f"Billed in {line.get('uom')}; weight taken as amount ÷ rate = {flt(line['_weight']):.3f} {po_line.uom}.")
			elif line.get("_weight_from") == "po":
				check(f"Billed in {line.get('uom')}; weight taken from the PO ({flt(line['_weight']):.3f} {po_line.uom}). Check it.")
			if line.get("_pieces_read"):
				check(
					f"Pieces read as {flt(line['_pieces_read']):g}, which does not fit the PO weight per piece; "
					f"taken as {line['_pieces_estimated']}. Check it."
				)
			elif line.get("_pieces_estimated"):
				check(f"Piece count not printed; estimated as {line['_pieces_estimated']} from the PO weight. Check it.")
			if flt(line.get("match_score")) < po_threshold and line.get("item_code") not in (line.get("_by_drawing") or ()):
				check(f"Closest item in PO {line.get('purchase_order')} (names differ). Check it.")
			if line.get("item_code") in (line.get("_by_drawing_loose") or ()):
				check("Matched by drawing number (printed slightly differently). Check it.")
			elif line.get("item_code") in (line.get("_by_drawing") or ()):
				notes.append("Matched by drawing number.")
			if line.get("_po") and line.get("purchase_order") != line["_po"]:
				check(f"Invoice says PO {line['_po']}, matched to {line['purchase_order']}. Check it.")
			if len(allocations) > 1:
				pos = sorted({a["po_line"].purchase_order for a in allocations})
				text = f"Split over {len(allocations)} PO lines ({', '.join(pos)})"
				if by_pieces:
					text += f", {flt(line['_qty_used']) / flt(line['_pieces_used']):.3f} {po_line.uom} per piece"
				notes.append(text + ".")
			if line.get("_over"):
				check("Invoice qty is more than the pending PO qty. Check it.")
			if line.get("_qty_from_po"):
				check("Qty not read; the pending PO qty was used. Check it.")
			line["note"] = " ".join(notes) or None
			continue
		line["match_method"] = "Not Matched"
		if line.get("_po_missing"):
			pass  # the reason is already in the note
		elif line.get("_po_done"):
			notes.append(
				f"PO {line['_po_done']} is already fully received in ERP and no other PO on this invoice "
				"has this item pending, so this line was not added."
			)
		elif line.get("_ambiguous"):
			notes.append(f"Could be {line['_ambiguous']}. Not picked automatically.")
		elif line.get("_used_up"):
			notes.append(f"All pending PO qty for {line['_used_up']} is already received or used by another line.")
		elif line.get("_po"):
			notes.append(f"No pending item in PO {line['_po']} matches this line.")
		elif po_required:
			notes.append("No pending PO line for this item.")
		else:
			notes.append("No pending PO line or Item master match.")
		line["note"] = " ".join(notes)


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
				"po_no_read": line.get("po_no"),
				"qty": line["qty"],
				"pieces": line.get("pieces"),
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
	if request.status == "Waiting for Answer":
		about = f" about invoice <b>{esc(request.bill_no)}</b>" if request.bill_no else ""
		if request.supplier or request.supplier_name_read:
			about += f" from {esc(request.supplier or request.supplier_name_read)}"
		return (
			f"❓ A question{about}:\n\n<b>{esc(request.bot_question)}</b>\n\n"
			"Type your answer here, or tap a button.\n"
			f"Ref: {esc(request.name)}"
		)
	if request.status == "Duplicate":
		parts.append(
			f"♻️ Invoice <b>{esc(request.bill_no)}</b> from {esc(request.supplier)} is already in "
			f"Purchase Receipt <b>{esc(state['existing'])}</b>. Nothing new was created."
		)
		return "\n".join(parts)

	if request.purchase_receipt:
		pr = state.get("pr")
		draft = " (Draft)" if pr is None or pr.docstatus == 0 else ""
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
		if request.po_no_read and request.purchase_order and not same_po_number(request.po_no_read, request.purchase_order):
			header.append(f"(PO on invoice read as {esc(request.po_no_read)}, taken as {esc(request.purchase_order)})")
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

	pr = state.get("pr")
	if pr is not None:
		totals = []
		for account, amount in pr.flags.dropped_charges or []:
			totals.append(f"PO charge {esc(account.rsplit(' - ', 1)[0])} ₹{amount:,.2f} not copied (it is for the whole PO).")
		if request.invoice_total and abs(flt(pr.grand_total) - flt(request.invoice_total)) > 1:
			totals.append(
				f"Receipt total ₹{flt(pr.grand_total):,.2f}, invoice total ₹{flt(request.invoice_total):,.2f}. "
				"Add any freight or other charges on the invoice before submitting."
			)
		if totals:
			parts.append("💰 " + "\n".join(totals))

	if request.instructions_applied:
		parts.append(f"📝 Your instructions:\n{esc(request.instructions_applied)}")
	if state.get("not_applied"):
		parts.append("📝 Your instruction was not clear, so the invoice was taken as printed. Change the receipt if needed.")
	if state.get("unsure"):
		parts.append(f"❓ Still not sure: {esc(state['unsure'])} Please check the receipt.")

	read = state.get("pages_read") or 1
	if state["pages"] > read:
		pages = "page was" if read == 1 else f"{read} pages were"
		parts.append(f"ℹ️ The PDF has {state['pages']} pages. Only the first {pages} read.")
	if state.get("held"):
		parts.append(f"Kept as a draft because {', '.join(state['held'])}.")
	if request.purchase_receipt and (state.get("pr") is None or state["pr"].docstatus == 0):
		parts.append("Tap Print to check the receipt, then Submit.")
	parts.append(f"Ref: {esc(request.name)}")
	return "\n\n".join(parts)
