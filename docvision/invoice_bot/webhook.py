"""Telegram webhook for the supplier invoice bot.

The webhook only validates and records the update, then queues the heavy work
(download, AI extraction, matching, Purchase Receipt) so Telegram gets a fast
200 response and does not resend the update.
"""

import hmac

import frappe
from frappe.utils import add_to_date, now_datetime

from docvision.invoice_bot import telegram
from docvision.invoice_bot.telegram import esc

SUPPORTED_DOCUMENT_TYPES = {
	"application/pdf": ".pdf",
	"image/jpeg": ".jpg",
	"image/png": ".png",
	"image/webp": ".webp",
}
ACTIVE_STATUSES = ("Queued", "Processing")
MAX_PENDING_USERS = 100  # strangers waiting for approval; more are refused without a record
ANSWER_WITHIN_HOURS = 24  # a question left longer than this is not answered by the next text
STALE_AFTER_MINUTES = 20  # longer than the 15 minute processing job timeout

HELP_TEXT = (
	"Send a photo or PDF of <b>one supplier invoice</b>. I will create a Purchase Receipt "
	"against the supplier's Purchase Order and reply with its number.\n\n"
	"• One invoice at a time, up to 5 pages in one PDF. Wait for my reply before sending the next one.\n"
	"• For best reading, send the photo <b>as a file</b> (📎 → File) so Telegram does not compress it.\n"
	"• To give instructions (skip a row, change a qty, use another PO), type them in the <b>caption</b> "
	"when you attach the invoice.\n"
	"• Keep the whole invoice in frame, flat and in good light.\n\n"
	"/status shows your last invoice."
)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def receive_update():
	settings = frappe.get_single("Invoice Bot Settings")
	secret = settings.get_password("webhook_secret", raise_exception=False) or ""
	header = frappe.get_request_header("X-Telegram-Bot-Api-Secret-Token") or ""
	if not secret or not hmac.compare_digest(secret.encode(), header.encode()):
		frappe.local.response.http_status_code = 403
		return {"ok": False}

	if not settings.enabled:
		return {"ok": True}

	update = frappe.request.get_json(silent=True) or {}
	callback = update.get("callback_query")
	if callback:
		if ((callback.get("message") or {}).get("chat") or {}).get("type") == "private":
			try:
				from docvision.invoice_bot.actions import handle_callback

				handle_callback(callback)
			except Exception:
				frappe.db.rollback()
				frappe.log_error("Invoice Bot: button error", frappe.get_traceback())
				telegram.answer_callback(callback.get("id"), "Something went wrong. Please try again.", alert=True)
		return {"ok": True}

	message = update.get("message") or {}
	chat = message.get("chat") or {}
	if not message or chat.get("type") != "private":
		return {"ok": True}

	try:
		handle_message(update.get("update_id"), message)
	except Exception:
		frappe.db.rollback()
		frappe.log_error("Invoice Bot: webhook error", frappe.get_traceback())
		telegram.send_message(chat.get("id"), "⚠️ Something went wrong on our side. Please try again in a minute.")
	return {"ok": True}


def handle_message(update_id, message):
	chat_id = message["chat"]["id"]
	sender = message.get("from") or {}
	bot_user = get_or_create_bot_user(sender)
	send = telegram.send_message

	if not bot_user.allow_access:
		send(
			chat_id,
			"🔒 You do not have access yet.\n"
			f"Ask your ERP admin to allow Telegram ID <code>{esc(bot_user.telegram_user_id)}</code> "
			"in <b>Invoice Bot User</b>.",
		)
		return

	text = (message.get("text") or "").strip()
	if text.startswith("/start") or text.startswith("/help"):
		send(chat_id, f"Hello {esc(bot_user.full_name)}!\n\n{HELP_TEXT}")
		return
	if text.startswith("/status"):
		send(chat_id, last_status_text(chat_id))
		return

	attachment = get_attachment(message)
	if not attachment:
		if message.get("document"):
			send(chat_id, "❌ Only JPG, PNG, WEBP images or PDF files are supported.")
		elif text and answer_question(chat_id, bot_user, text, message):
			pass
		else:
			send(chat_id, HELP_TEXT)
		return

	update_key = str(update_id) if update_id is not None else None
	if update_key and frappe.db.exists("Invoice Bot Request", {"update_id": update_key}):
		return  # Telegram retried an update we already have.

	# Lock this Telegram user's row so two quick messages cannot both start a job.
	frappe.db.get_value("Invoice Bot User", bot_user.name, "name", for_update=True)
	active = get_active_request(chat_id)
	if active:
		send(
			chat_id,
			f"⏳ Invoice <b>{esc(active)}</b> is still being processed. Please wait for the reply, then send the next one.",
			reply_to=message.get("message_id"),
		)
		return

	# A new invoice while a question is open: the old one is dropped.
	for waiting in frappe.get_all(
		"Invoice Bot Request", filters={"chat_id": str(chat_id), "status": "Waiting for Answer"}, pluck="name"
	):
		frappe.db.set_value(
			"Invoice Bot Request",
			waiting,
			{"status": "Failed", "error_message": "Question not answered; a new invoice was sent."},
		)

	request = frappe.get_doc(
		{
			"doctype": "Invoice Bot Request",
			"status": "Queued",
			"caption": (message.get("caption") or "").strip() or None,
			"telegram_file_id": attachment["file_id"],
			"invoice_bot_user": bot_user.name,
			"sender_name": bot_user.full_name,
			"received_on": now_datetime(),
			"chat_id": str(chat_id),
			"message_id": str(message.get("message_id") or ""),
			"update_id": update_key,
			"file_name": attachment["file_name"],
			"file_type": attachment["mime_type"],
		}
	)
	try:
		request.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		frappe.db.rollback()
		return  # a concurrent retry of the same update already created it

	frappe.enqueue(
		"docvision.invoice_bot.processor.process_request",
		queue="long",
		timeout=900,
		job_id=f"invoice-bot::{request.name}",
		deduplicate=True,
		enqueue_after_commit=True,
		request_name=request.name,
		file_id=attachment["file_id"],
	)
	send(
		chat_id,
		f"📥 Received. Reading the invoice now (ref {esc(request.name)})…",
		reply_to=message.get("message_id"),
	)


def answer_question(chat_id, bot_user, text, message):
	"""Text sent while the bot waits for an answer: read the invoice again with it."""
	frappe.db.get_value("Invoice Bot User", bot_user.name, "name", for_update=True)
	name = frappe.db.get_value(
		"Invoice Bot Request",
		{
			"chat_id": str(chat_id),
			"invoice_bot_user": bot_user.name,
			"status": "Waiting for Answer",
			"modified": [">", add_to_date(now_datetime(), hours=-ANSWER_WITHIN_HOURS)],
		},
		"name",
		order_by="modified desc",
	)
	if not name:
		return False
	request = frappe.get_doc("Invoice Bot Request", name)
	if not request.telegram_file_id:
		return False
	request.db_set({"status": "Queued", "user_answer": text[:1000]})
	frappe.enqueue(
		"docvision.invoice_bot.processor.process_request",
		queue="long",
		timeout=900,
		job_id=f"invoice-bot::{request.name}::answer",
		deduplicate=True,
		enqueue_after_commit=True,
		request_name=request.name,
		file_id=request.telegram_file_id,
	)
	telegram.send_message(
		chat_id,
		f"👍 Got it. Reading invoice {esc(request.bill_no or request.name)} again with your answer…",
		reply_to=message.get("message_id"),
	)
	return True


def get_or_create_bot_user(sender):
	telegram_id = str(sender.get("id"))
	full_name = " ".join(filter(None, [sender.get("first_name"), sender.get("last_name")])) or telegram_id
	if frappe.db.exists("Invoice Bot User", telegram_id):
		return frappe.get_doc("Invoice Bot User", telegram_id)

	doc = frappe.get_doc(
		{
			"doctype": "Invoice Bot User",
			"telegram_user_id": telegram_id,
			"full_name": full_name,
			"telegram_username": sender.get("username"),
			"allow_access": 0,
		}
	)
	if frappe.db.count("Invoice Bot User", {"allow_access": 0}) >= MAX_PENDING_USERS:
		return doc  # not saved; it has no access, so the sender is only told their ID
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		frappe.db.rollback()  # created by a concurrent update from the same person
		return frappe.get_doc("Invoice Bot User", telegram_id)
	return doc


def get_attachment(message):
	"""Return file details for a supported photo or document, else None."""
	if message.get("photo"):
		photo = message["photo"][-1]  # largest size
		return {
			"file_id": photo["file_id"],
			"file_name": f"telegram-photo-{message.get('message_id')}.jpg",
			"mime_type": "image/jpeg",
		}

	document = message.get("document")
	if document and (document.get("mime_type") or "").lower() in SUPPORTED_DOCUMENT_TYPES:
		mime_type = document["mime_type"].lower()
		# The sender chooses the file name: keep its stem, but never an extension such as .html
		stem = (document.get("file_name") or "").rsplit(".", 1)[0] or f"telegram-file-{message.get('message_id')}"
		return {
			"file_id": document["file_id"],
			"file_name": stem[:100] + SUPPORTED_DOCUMENT_TYPES[mime_type],
			"mime_type": mime_type,
		}
	return None


def get_active_request(chat_id):
	return frappe.db.get_value(
		"Invoice Bot Request",
		{
			"chat_id": str(chat_id),
			"status": ["in", ACTIVE_STATUSES],
			"modified": [">", add_to_date(now_datetime(), minutes=-STALE_AFTER_MINUTES)],
		},
		"name",
	)


def last_status_text(chat_id):
	last = frappe.db.get_value(
		"Invoice Bot Request",
		{"chat_id": str(chat_id)},
		["name", "status", "purchase_receipt", "items_read", "items_matched"],
		order_by="creation desc",
		as_dict=True,
	)
	if not last:
		return "You have not sent any invoice yet."
	text = f"Last invoice <b>{esc(last.name)}</b>: {esc(last.status)}"
	if last.purchase_receipt:
		text += f"\nPurchase Receipt: <b>{esc(last.purchase_receipt)}</b>"
	if last.items_read:
		text += f"\nItems matched: {last.items_matched} of {last.items_read}"
	return text
