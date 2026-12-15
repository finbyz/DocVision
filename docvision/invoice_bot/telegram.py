"""Small Telegram Bot API client for the invoice bot.

The bot token never leaves this module. Every request goes through `_request`,
which turns network errors (whose text contains the token-bearing URL) into a
TelegramError that names only the method and the error type.
"""

import html
import json

import frappe
import requests
from frappe import _

API = "https://api.telegram.org"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Bot API getFile limit


class TelegramError(Exception):
	pass


def _token():
	token = frappe.get_single("Invoice Bot Settings").get_password("telegram_bot_token", raise_exception=False)
	if not token:
		frappe.throw(_("Telegram Bot Token is not set in Invoice Bot Settings."))
	return token.strip()


def _request(http_method, path, label, **kwargs):
	"""Send a request to the Bot API without letting the token reach error text."""
	try:
		return requests.request(http_method, f"{API}/{path}", **kwargs)
	except requests.RequestException as e:
		raise TelegramError(f"{label}: {e.__class__.__name__} (could not reach Telegram)") from None


def call(method, timeout=15, **params):
	response = _request("POST", f"bot{_token()}/{method}", method, json=params, timeout=timeout)
	try:
		data = response.json()
	except ValueError:
		raise TelegramError(f"{method}: HTTP {response.status_code}")
	if not data.get("ok"):
		raise TelegramError(f"{method}: {data.get('description') or response.status_code}")
	return data.get("result")


def send_message(chat_id, text, reply_to=None, buttons=None):
	"""Send an HTML message. Failures are logged, never raised.

	buttons: rows of inline keyboard buttons, e.g. [[{"text": "Open", "url": "https://..."}]].
	If Telegram rejects the buttons (an old client feature, a URL it will not accept),
	the message is sent again without them so the user still gets the reply.
	"""
	params = {"chat_id": chat_id, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": True}
	if reply_to:
		params["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": True}
	if buttons:
		try:
			call("sendMessage", timeout=10, reply_markup={"inline_keyboard": buttons}, **params)
			return
		except Exception:
			frappe.log_error("Invoice Bot: buttons rejected, sending plain reply", frappe.get_traceback())
	try:
		call("sendMessage", timeout=10, **params)
	except Exception:
		frappe.log_error("Invoice Bot: send message failed", frappe.get_traceback())


def send_document(chat_id, file_name, content, caption="", reply_to=None, buttons=None):
	"""Send a file (e.g. a PDF). Failures are logged and re-raised so the caller can tell the user."""
	data = {"chat_id": str(chat_id), "caption": caption[:1024], "parse_mode": "HTML"}
	if reply_to:
		data["reply_parameters"] = json.dumps({"message_id": int(reply_to), "allow_sending_without_reply": True})
	if buttons:
		data["reply_markup"] = json.dumps({"inline_keyboard": buttons})
	response = _request(
		"POST",
		f"bot{_token()}/sendDocument",
		"sendDocument",
		data=data,
		files={"document": (file_name, content, "application/pdf")},
		timeout=60,
	)
	try:
		result = response.json() if response.content else {}
	except ValueError:
		result = {}
	if not result.get("ok"):
		raise TelegramError(f"sendDocument: {result.get('description') or response.status_code}")
	return result.get("result")


def answer_callback(callback_id, text="", alert=False):
	"""Stop the button's loading spinner; optional short toast. Never raises."""
	try:
		call("answerCallbackQuery", timeout=5, callback_query_id=callback_id, text=text[:200], show_alert=alert)
	except Exception:
		frappe.log_error("Invoice Bot: answerCallbackQuery failed", frappe.get_traceback())


def edit_buttons(chat_id, message_id, buttons):
	"""Replace the buttons under a message we sent. Never raises."""
	try:
		call(
			"editMessageReplyMarkup",
			timeout=5,
			chat_id=chat_id,
			message_id=int(message_id),
			reply_markup={"inline_keyboard": buttons or []},
		)
	except Exception:
		pass  # "message is not modified" or too old to edit: harmless


def form_url(doctype, name):
	url = frappe.utils.get_url_to_form(doctype, name)
	if url.startswith("http://") and "localhost" not in url and "127.0.0.1" not in url:
		url = "https://" + url[len("http://") :]  # site is public over HTTPS; avoid the redirect
	return url


def download_file(file_id):
	"""Return the bytes of a Telegram file."""
	info = call("getFile", file_id=file_id)
	if (info.get("file_size") or 0) > MAX_DOWNLOAD_BYTES:
		raise TelegramError("File is larger than 20 MB")
	response = _request("GET", f"file/bot{_token()}/{info['file_path']}", "File download", timeout=60)
	if response.status_code != 200:
		raise TelegramError(f"File download failed: HTTP {response.status_code}")
	return response.content


def esc(value):
	return html.escape(str(value if value is not None else ""), quote=False)
