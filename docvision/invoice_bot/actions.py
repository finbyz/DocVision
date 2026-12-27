"""Buttons under the bot's Purchase Receipt replies: Open, Print and Submit.

Button taps arrive as Telegram callback queries. The webhook only checks who
tapped and what they tapped; printing and submitting run in a background job,
as the tapping user's linked ERP user, so ERP permissions decide what is allowed.
"""

import frappe
from frappe.utils import fmt_money, strip_html

from docvision.invoice_bot import telegram
from docvision.invoice_bot.telegram import esc

DOCTYPE = "Purchase Receipt"
PREFIX = "pr"  # callback data: pr:<action>:<receipt>[:<message id>]

# Creating the receipt runs as the bot's Run As User. Printing and submitting are a
# person's decision, so they run as the ERP user linked to that Telegram user and
# need that user's own Print / Submit permission.
PERMISSION_FOR = {"print": "print", "submit": "submit", "confirm": "submit"}


def receipt_buttons(receipt):
	"""Buttons that fit the receipt's current state."""
	open_button = {"text": "📄 Open Purchase Receipt", "url": telegram.form_url(DOCTYPE, receipt)}
	docstatus = frappe.db.get_value(DOCTYPE, receipt, "docstatus")
	if docstatus == 0:
		return [
			[open_button],
			[
				{"text": "🖨 Print Purchase Receipt", "callback_data": f"{PREFIX}:print:{receipt}"},
				{"text": "✅ Submit Purchase Receipt", "callback_data": f"{PREFIX}:submit:{receipt}"},
			],
		]
	if docstatus == 1:
		return [[open_button, {"text": "🖨 Print Purchase Receipt", "callback_data": f"{PREFIX}:print:{receipt}"}]]
	return [[open_button]]


QUESTION_PREFIX = "iq"  # callback data: iq:<go|cancel>:<invoice bot request>


def question_buttons(request_name):
	return [
		[
			{"text": "✅ Go ahead as printed", "callback_data": f"{QUESTION_PREFIX}:go:{request_name}"},
			{"text": "❌ Cancel", "callback_data": f"{QUESTION_PREFIX}:cancel:{request_name}"},
		]
	]


def handle_question_callback(callback, action, request_name, chat_id, message_id):
	"""Buttons under the bot's question: carry on with what was read, or drop the invoice."""
	callback_id = callback.get("id")
	sender = str((callback.get("from") or {}).get("id"))
	request = frappe.db.get_value(
		"Invoice Bot Request", request_name, ["name", "status", "chat_id", "invoice_bot_user"], as_dict=True
	)
	# Only the person who sent the invoice, in that chat, can answer for it.
	if not request or request.chat_id != str(chat_id) or request.invoice_bot_user != sender:
		telegram.answer_callback(callback_id, "This question is not yours to answer.", alert=True)
		return
	if not frappe.db.get_value("Invoice Bot User", sender, "allow_access"):
		telegram.answer_callback(callback_id, "You do not have access to this bot.", alert=True)
		return
	if request.status != "Waiting for Answer":
		telegram.answer_callback(callback_id, f"Already handled ({request.status}).")
		telegram.edit_buttons(chat_id, message_id, [])
		return

	telegram.edit_buttons(chat_id, message_id, [])
	if action == "cancel":
		frappe.db.set_value(
			"Invoice Bot Request", request.name, {"status": "Failed", "error_message": "Cancelled by the store."}
		)
		telegram.answer_callback(callback_id, "Cancelled.")
		telegram.send_message(chat_id, f"❌ Cancelled. Nothing was created (ref {esc(request.name)}).")
		return

	frappe.db.set_value(
		"Invoice Bot Request", request.name, {"status": "Queued", "user_answer": "(Go ahead as printed)"}
	)
	file_id = frappe.db.get_value("Invoice Bot Request", request.name, "telegram_file_id")
	frappe.enqueue(
		"docvision.invoice_bot.processor.process_request",
		queue="long",
		timeout=900,
		job_id=f"invoice-bot::{request.name}::go",
		deduplicate=True,
		enqueue_after_commit=True,
		request_name=request.name,
		file_id=file_id,
		as_printed=True,
	)
	telegram.answer_callback(callback_id, "Reading the invoice as printed…")


def handle_callback(callback):
	"""Handle one button tap. Called from the webhook."""
	callback_id = callback.get("id")
	message = callback.get("message") or {}
	chat_id = (message.get("chat") or {}).get("id")
	parts = (callback.get("data") or "").split(":")
	if len(parts) == 3 and parts[0] == QUESTION_PREFIX and chat_id:
		handle_question_callback(callback, parts[1], parts[2], chat_id, message.get("message_id"))
		return
	if len(parts) < 3 or parts[0] != PREFIX or not chat_id:
		telegram.answer_callback(callback_id)
		return

	action, receipt = parts[1], parts[2]
	bot_user = frappe.db.get_value(
		"Invoice Bot User", str((callback.get("from") or {}).get("id")), ["name", "allow_access", "user", "full_name"], as_dict=True
	)
	if not bot_user or not bot_user.allow_access:
		telegram.answer_callback(callback_id, "You do not have access to this bot.", alert=True)
		return
	# Buttons only act on receipts this bot created; anything else is a forged tap.
	if not frappe.db.exists("Invoice Bot Request", {"purchase_receipt": receipt}):
		telegram.answer_callback(callback_id, "This Purchase Receipt was not created by the bot.", alert=True)
		return
	if not frappe.db.exists(DOCTYPE, receipt):
		telegram.answer_callback(callback_id, f"{receipt} no longer exists in ERP.", alert=True)
		return

	message_id = message.get("message_id")
	if action in PERMISSION_FOR:
		erp_user, problem = check_permission(bot_user, PERMISSION_FOR[action], receipt)
		if problem:
			telegram.answer_callback(callback_id, problem, alert=True)
			return

	if action == "print":
		telegram.answer_callback(callback_id, "Preparing the print…")
		enqueue("send_print", receipt, chat_id=chat_id, erp_user=erp_user, reply_to=message_id)

	elif action == "submit":
		telegram.answer_callback(callback_id)
		ask_to_confirm(receipt, chat_id, message_id)

	elif action == "confirm":
		source_message = parts[3] if len(parts) > 3 else None
		telegram.edit_buttons(chat_id, message_id, [])
		telegram.answer_callback(callback_id, "Submitting…")
		enqueue(
			"submit_receipt",
			receipt,
			chat_id=chat_id,
			erp_user=erp_user,
			reply_to=message_id,
			source_message=source_message,
			tapped_by=f"{bot_user.full_name or bot_user.name} (Telegram {bot_user.name})",
		)

	elif action == "cancel":
		telegram.edit_buttons(chat_id, message_id, [])
		telegram.answer_callback(callback_id, "Not submitted.")
		telegram.send_message(chat_id, f"↩️ {esc(receipt)} was not submitted.", reply_to=message_id)

	else:
		telegram.answer_callback(callback_id)


def check_permission(bot_user, ptype, receipt):
	"""Return (erp_user, None) when allowed, else (None, reason shown to the user)."""
	if not bot_user.user:
		return None, (
			"Your Telegram account is not linked to an ERP user. "
			"Ask your ERP admin to set the User in Invoice Bot User, then try again."
		)
	if not frappe.db.get_value("User", bot_user.user, "enabled"):
		return None, f"Your ERP user {bot_user.user} is disabled. Ask your ERP admin."
	if not frappe.has_permission(DOCTYPE, ptype, doc=receipt, user=bot_user.user):
		action = "print" if ptype == "print" else "submit"
		return None, f"Your ERP user {bot_user.user} does not have permission to {action} Purchase Receipts."
	return bot_user.user, None


def ask_to_confirm(receipt, chat_id, source_message_id):
	doc = frappe.db.get_value(
		DOCTYPE, receipt, ["docstatus", "supplier", "bill_no", "grand_total", "currency"], as_dict=True
	)
	if doc.docstatus != 0:
		telegram.send_message(
			chat_id, f"ℹ️ {esc(receipt)} is already submitted.", buttons=receipt_buttons(receipt)
		)
		return
	rows = frappe.db.count(f"{DOCTYPE} Item", {"parent": receipt})
	text = (
		f"Submit Purchase Receipt <b>{esc(receipt)}</b>?\n\n"
		f"Supplier: {esc(doc.supplier)}\n"
		f"Invoice: {esc(doc.bill_no)}\n"
		f"Items: {rows}\n"
		f"Total: {esc(fmt_money(doc.grand_total, currency=doc.currency))}\n\n"
		"Submitting updates stock. Check the print first if you have not."
	)
	telegram.send_message(
		chat_id,
		text,
		reply_to=source_message_id,
		buttons=[
			[
				{"text": "✅ Yes, submit", "callback_data": f"{PREFIX}:confirm:{receipt}:{source_message_id}"},
				{"text": "✖️ Cancel", "callback_data": f"{PREFIX}:cancel:{receipt}"},
			]
		],
	)


def enqueue(method, receipt, **kwargs):
	frappe.enqueue(
		f"docvision.invoice_bot.actions.{method}",
		queue="short",
		timeout=300,
		job_id=f"invoice-bot::{method}::{receipt}",
		deduplicate=True,
		enqueue_after_commit=True,
		receipt=receipt,
		**kwargs,
	)


def send_print(receipt, chat_id, erp_user, reply_to=None):
	"""Send the receipt as a PDF in the Purchase Receipt's default print format."""
	frappe.set_user(erp_user)
	try:
		if not frappe.has_permission(DOCTYPE, "print", doc=receipt):
			raise frappe.PermissionError(f"{erp_user} does not have permission to print Purchase Receipts.")
		print_format = frappe.get_meta(DOCTYPE).default_print_format or "Standard"
		pdf = frappe.get_print(DOCTYPE, receipt, print_format=print_format, as_pdf=True)
		docstatus = frappe.db.get_value(DOCTYPE, receipt, "docstatus")
		if docstatus == 0:
			caption = (
				f"🖨 <b>{esc(receipt)}</b> (Draft), print format {esc(print_format)}.\n"
				"Check the details. If everything is correct, submit it."
			)
			buttons = [[{"text": "✅ Submit Purchase Receipt", "callback_data": f"{PREFIX}:submit:{receipt}"}]]
		else:
			caption = f"🖨 <b>{esc(receipt)}</b>, print format {esc(print_format)}."
			buttons = [[{"text": "📄 Open Purchase Receipt", "url": telegram.form_url(DOCTYPE, receipt)}]]
		telegram.send_document(chat_id, f"{receipt}.pdf", pdf, caption=caption, reply_to=reply_to, buttons=buttons)
	except Exception as e:
		frappe.db.rollback()
		safe_log(f"Invoice Bot: print failed ({receipt})")
		telegram.send_message(chat_id, f"❌ Could not print {esc(receipt)}: {esc(reason(e))}", reply_to=reply_to)
	finally:
		frappe.set_user("Administrator")


def submit_receipt(receipt, chat_id, erp_user, reply_to=None, source_message=None, tapped_by=None):
	"""Submit the draft as the tapping user's ERP user and report the result."""
	frappe.set_user(erp_user)
	try:
		doc = frappe.get_doc(DOCTYPE, receipt)
		doc.check_permission("submit")
		if doc.docstatus == 1:
			text = f"ℹ️ {esc(receipt)} is already submitted."
		elif doc.docstatus == 2:
			text = f"ℹ️ {esc(receipt)} is cancelled and cannot be submitted."
		else:
			doc.submit()
			frappe.db.commit()
			text = f"✅ Purchase Receipt <b>{esc(receipt)}</b> submitted. Stock is updated."
			add_submit_comment(doc, erp_user, tapped_by)
	except Exception as e:
		frappe.db.rollback()
		safe_log(f"Invoice Bot: submit failed ({receipt})")
		text = f"❌ Could not submit {esc(receipt)}:\n{esc(reason(e))}\n\nFix it in ERP, then tap Submit again."
	finally:
		frappe.set_user("Administrator")

	buttons = receipt_buttons(receipt)
	if source_message:
		telegram.edit_buttons(chat_id, source_message, buttons)  # the original reply drops its Submit button
	telegram.send_message(chat_id, text, reply_to=reply_to, buttons=buttons)


def add_submit_comment(doc, erp_user, tapped_by):
	"""Audit note. The receipt is already submitted, so a failure here must not be reported as a failed submit."""
	who = f"{tapped_by} as ERP user {erp_user}" if tapped_by else erp_user
	try:
		doc.add_comment("Comment", f"Submitted from the Telegram invoice bot by {who}.")
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		safe_log(f"Invoice Bot: could not add submit comment ({doc.name})")


def reason(exc):
	"""The message ERP showed for the failure, without HTML.

	Only text meant for users is shown: ERP's message log, a validation or permission
	error, or a TelegramError. Any other exception text may hold internals (for example
	a URL with the bot token), so it is replaced with a generic line.
	"""
	messages = [m for m in (frappe.local.message_log or []) if m]
	frappe.local.message_log = []
	if messages:
		last = messages[-1]
		text = last.get("message") if isinstance(last, dict) else str(last)
	elif isinstance(exc, (frappe.ValidationError, telegram.TelegramError)) and str(exc):
		text = str(exc)
	else:
		text = "An unexpected error occurred. The details are in the ERP Error Log."
	return strip_html(frappe.as_unicode(text)).strip()[:500]


def safe_log(title):
	try:
		frappe.log_error(title, frappe.get_traceback())
	except Exception:
		frappe.db.rollback()
		frappe.logger("invoice_bot").exception(title)
