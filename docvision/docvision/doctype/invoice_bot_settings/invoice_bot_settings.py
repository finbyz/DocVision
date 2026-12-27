# Copyright (c) 2026, Finbyz and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

WEBHOOK_METHOD = "docvision.invoice_bot.webhook.receive_update"


class InvoiceBotSettings(Document):
	def validate(self):
		if not self.get_password("webhook_secret", raise_exception=False):
			# Telegram allows A-Z, a-z, 0-9, _ and - in the secret token.
			self.webhook_secret = frappe.generate_hash(length=48)

		for field in ("po_item_match_threshold", "item_match_threshold"):
			value = self.get(field)
			if value is not None and not 0 <= value <= 100:
				frappe.throw(_("{0} must be between 0 and 100.").format(self.meta.get_label(field)))

		if self.enabled:
			missing = [
				self.meta.get_label(field)
				for field in ("ai_agent", "company", "run_as_user")
				if not self.get(field)
			]
			if missing:
				frappe.throw(_("Set {0} before enabling the bot.").format(", ".join(missing)))


def get_webhook_url():
	host = frappe.conf.get("host_name") or frappe.utils.get_url()
	if not host.startswith("http"):
		host = f"https://{host}"
	host = host.replace("http://", "https://", 1).rstrip("/")
	return f"{host}/api/method/{WEBHOOK_METHOD}"


@frappe.whitelist(methods=["POST"])
def register_webhook():
	"""Point the Telegram bot at this site and store the bot username."""
	frappe.only_for("System Manager")
	from docvision.invoice_bot import telegram

	settings = frappe.get_single("Invoice Bot Settings")
	if not settings.get_password("telegram_bot_token", raise_exception=False):
		frappe.throw(_("Add the Telegram Bot Token first."))
	if not settings.get_password("webhook_secret", raise_exception=False):
		settings.save()

	me = telegram.call("getMe")
	url = get_webhook_url()
	telegram.call(
		"setWebhook",
		url=url,
		secret_token=settings.get_password("webhook_secret"),
		allowed_updates=["message", "callback_query"],
		drop_pending_updates=False,  # keep invoices sent while the webhook was down
		max_connections=10,
	)
	frappe.db.set_single_value(
		"Invoice Bot Settings",
		{"bot_username": "@" + (me.get("username") or ""), "webhook_url": url},
	)
	return {"bot_username": me.get("username"), "webhook_url": url}


@frappe.whitelist(methods=["POST"])
def create_ai_agent():
	"""Create the Supplier Invoice Reader agent if the install patch could not."""
	frappe.only_for("System Manager")
	from docvision.invoice_bot.setup import AGENT_NAME, PREFERRED_LLMS, ensure_agent

	if not ensure_agent():
		frappe.throw(
			_("Could not create the AI Agent. Add one of these Flow Models first: {0}").format(", ".join(PREFERRED_LLMS))
		)
	return AGENT_NAME


@frappe.whitelist()
def get_webhook_info():
	frappe.only_for("System Manager")
	from docvision.invoice_bot import telegram

	info = telegram.call("getWebhookInfo")
	return {
		"url": info.get("url"),
		"pending_update_count": info.get("pending_update_count"),
		"last_error_date": info.get("last_error_date"),
		"last_error_message": info.get("last_error_message"),
	}
