# Copyright (c) 2026, Finbyz and contributors
# For license information, please see license.txt

import base64
import io
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase, UnitTestCase
from PIL import Image
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from docvision.invoice_bot import matching
from docvision.invoice_bot.extraction import ExtractionError, UsageTracker, to_jpeg_base64


def po_line(name, item_code, item_name, pending_qty=1, purchase_order="PO-1", uom="Nos"):
	return frappe._dict(
		name=name,
		purchase_order=purchase_order,
		item_code=item_code,
		item_name=item_name,
		description=item_name,
		pending_qty=pending_qty,
		uom=uom,
		rate=10,
	)


class TestMatching(UnitTestCase):
	def test_norm_strips_html_and_punctuation(self):
		self.assertEqual(matching.norm("<p>Pkg (2-BRD) 45x35</p>"), "PKG 2 BRD 45X35")

	def test_number_penalty_flags_wrong_size(self):
		self.assertEqual(matching.number_penalty("STUD M20 70MM", "STUD M20 70MM"), 0)
		self.assertGreater(matching.number_penalty("STUD M16 70MM", "STUD M20 70MM"), 0)

	def test_line_matches_reworded_description(self):
		lines = [{"description": "packing graphite 132x103x15 2-braided+7-die moulded", "qty": 4}]
		po_lines = [
			po_line("a", "P085", "PACKING(2-BRD+7-DM) 132X103X15 GRAPHITE BO", 4),
			po_line("b", "GS01", "GSKT(SPW) 320X296X3.2 A240 SS316L+GRAPHITE BO", 1),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0].get("item_code"), "P085")
		self.assertEqual(lines[0].get("purchase_order_item"), "a")

	def test_wrong_size_is_not_matched(self):
		lines = [{"description": "STUD M16 2P 90MM B7M", "qty": 10}]
		po_lines = [po_line("a", "S20", "STUD M20 2.5P 70mm B7M/2HM BO", 10)]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertFalse(lines[0].get("matched"))

	def test_ambiguous_line_is_left_unmatched(self):
		lines = [{"description": "GASKET SPW 150", "qty": 1}]
		po_lines = [
			po_line("a", "G1", "GASKET SPW 150 SS316", 1),
			po_line("b", "G2", "GASKET SPW 150 SS304", 1),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=60)
		self.assertFalse(lines[0].get("matched"))
		self.assertIn("G1", lines[0].get("_ambiguous", ""))

	def test_unrelated_line_is_not_called_ambiguous(self):
		lines = [{"description": "Hydraulic test pump spare kit", "qty": 1}]
		po_lines = [po_line("a", "G1", "GASKET SPW 150 SS316"), po_line("b", "G2", "GASKET SPW 150 SS304")]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertFalse(lines[0].get("matched") or lines[0].get("_ambiguous"))

	def test_same_po_line_is_used_once(self):
		lines = [{"description": "DRILL 19 MM HSS", "qty": 1}, {"description": "DRILL 19 MM HSS", "qty": 1}]
		po_lines = [po_line("a", "D19", "DRILL 19 MM HSS", 1)]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(sum(1 for line in lines if line.get("matched")), 1)

	def test_named_po_wins_over_older_po(self):
		lines = [{"description": "DRILL 19 MM HSS", "qty": 1}]
		po_lines = [
			po_line("old", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-OLD"),
			po_line("new", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-NEW"),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70, preferred_po="PO-NEW")
		self.assertEqual(lines[0]["purchase_order"], "PO-NEW")

	def test_older_po_wins_when_no_po_named(self):
		lines = [{"description": "DRILL 19 MM HSS", "qty": 1}]
		po_lines = [
			po_line("old", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-OLD"),
			po_line("new", "D19", "DRILL 19 MM HSS", 1, purchase_order="PO-NEW"),
		]
		matching.match_lines_to_po(lines, po_lines, threshold=70)
		self.assertEqual(lines[0]["purchase_order"], "PO-OLD")

	def test_parse_date(self):
		self.assertEqual(str(matching.parse_date("2026-12-09")), "2026-12-09")
		self.assertIsNone(matching.parse_date("not a date"))


class TestExtraction(UnitTestCase):
	def _png(self, size=(3000, 1000)):
		buffer = io.BytesIO()
		Image.new("RGB", size, "white").save(buffer, format="PNG")
		return buffer.getvalue()

	def test_image_becomes_resized_jpeg(self):
		b64, pages = to_jpeg_base64(self._png(), "image/png")
		image = Image.open(io.BytesIO(base64.b64decode(b64)))
		self.assertEqual((image.format, pages), ("JPEG", 1))
		self.assertLessEqual(max(image.size), 2400)

	def test_pdf_uses_first_page_and_counts_pages(self):
		page = Image.new("RGB", (800, 1000), "white")
		buffer = io.BytesIO()
		page.save(buffer, format="PDF", save_all=True, append_images=[page, page])
		_b64, pages = to_jpeg_base64(buffer.getvalue(), "application/pdf")
		self.assertEqual(pages, 3)

	def test_bad_files_give_a_plain_message(self):
		with self.assertRaises(ExtractionError):
			to_jpeg_base64(b"not a pdf", "application/pdf")
		with self.assertRaises(ExtractionError):
			to_jpeg_base64(b"not an image", "image/jpeg")


class TestReviewFixes(UnitTestCase):
	def test_network_error_does_not_leak_token(self):
		import requests

		from docvision.invoice_bot import telegram

		def boom(*args, **kwargs):
			raise requests.ConnectionError(f"Max retries exceeded with url: {args[1]}")

		with patch.object(telegram, "_token", return_value="SECRET-TOKEN"), patch("requests.request", side_effect=boom):
			with self.assertRaises(telegram.TelegramError) as ctx:
				telegram.call("getMe")
		self.assertNotIn("SECRET-TOKEN", str(ctx.exception))
		self.assertTrue(ctx.exception.__suppress_context__)  # traceback in Error Log has no URL either

	def test_reason_shows_only_user_facing_text(self):
		from docvision.invoice_bot.actions import reason

		frappe.local.message_log = []
		self.assertNotIn("SECRET", reason(RuntimeError("https://api.telegram.org/botSECRET/x")))
		self.assertEqual(reason(frappe.ValidationError("Accepted qty is missing")), "Accepted qty is missing")

	def test_submit_comment_failure_is_not_a_failed_submit(self):
		from docvision.invoice_bot import actions

		class Doc:
			name = "PR-TEST"

			def add_comment(self, *args):
				raise RuntimeError("comment table locked")

		with patch.object(actions, "safe_log") as log:
			actions.add_submit_comment(Doc(), "store@example.com", "Store (Telegram 1)")  # must not raise
		log.assert_called_once()

	def test_oversized_image_is_refused(self):
		from docvision.invoice_bot import extraction

		buffer = io.BytesIO()
		Image.new("RGB", (200, 200), "white").save(buffer, format="PNG")
		with patch.object(extraction, "MAX_IMAGE_PIXELS", 1000):
			with self.assertRaises(ExtractionError):
				to_jpeg_base64(buffer.getvalue(), "image/png")

	def test_very_wide_pdf_page_is_rendered_within_the_cap(self):
		page = Image.new("RGB", (9000, 100), "white")
		buffer = io.BytesIO()
		page.save(buffer, format="PDF", resolution=72)  # a page 9000 points wide
		b64, _pages = to_jpeg_base64(buffer.getvalue(), "application/pdf")
		self.assertLessEqual(max(Image.open(io.BytesIO(base64.b64decode(b64))).size), 2400)


class TestUsageCost(UnitTestCase):
	def result(self, usage, meta=None, model="openrouter/openai/gpt-4.1"):
		from langchain_core.messages import AIMessage
		from langchain_core.outputs import ChatGeneration, LLMResult

		message = AIMessage(content="{}", usage_metadata=meta) if meta else AIMessage(content="{}")
		return LLMResult(generations=[[ChatGeneration(message=message)]], llm_output={"token_usage": usage, "model": model})

	def test_billed_cost_is_used_and_summed(self):
		tracker = UsageTracker()
		meta = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}
		tracker.add(self.result({"cost": 0.004}, meta))
		tracker.add(self.result({"cost": 0.001}, meta))
		self.assertEqual((tracker.input_tokens, tracker.output_tokens), (2000, 400))
		self.assertEqual(tracker.cost(), (0.005, "Billed by provider"))

	def test_price_list_used_when_provider_gives_no_cost(self):
		tracker = UsageTracker()
		tracker.add(self.result({"prompt_tokens": 1_000_000, "completion_tokens": 0}))
		with patch("litellm.cost_per_token", return_value=(2.0, 0.0)):
			cost, source = tracker.cost()
		self.assertEqual((cost, source), (2.0, "LiteLLM price list"))

	def test_partial_provider_cost_falls_back_to_price_list(self):
		tracker = UsageTracker()
		meta = {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}
		tracker.add(self.result({"cost": 0.004}, meta))
		tracker.add(self.result({}, meta))
		with patch("litellm.cost_per_token", return_value=(0.01, 0.0)):
			self.assertEqual(tracker.cost(), (0.01, "LiteLLM price list"))

	def test_set_usage_keeps_configured_model(self):
		from docvision.invoice_bot.processor import set_usage

		tracker = UsageTracker()
		tracker.add(self.result({"cost": 0.004}, {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}, model="gpt-4.1-2025-04-14"))
		request = frappe._dict(ai_model="openrouter/openai/gpt-4.1")
		set_usage(request, tracker)
		self.assertEqual(request.ai_model, "openrouter/openai/gpt-4.1")
		self.assertEqual((request.total_tokens, request.ai_cost, request.cost_source), (15, 0.004, "Billed by provider"))

	def test_unknown_model_has_no_cost(self):
		tracker = UsageTracker()
		tracker.add(self.result({"prompt_tokens": 10, "completion_tokens": 5}, model="someone/made-up-model"))
		self.assertEqual(tracker.cost(), (None, "Not available"))


class TestReplyButtons(UnitTestCase):
	def test_draft_gets_open_print_submit_and_submitted_drops_submit(self):
		from docvision.invoice_bot import actions

		with (
			patch("frappe.utils.get_url_to_form", return_value="http://erp.example.com/desk/purchase-receipt/PR-1"),
			patch("frappe.db.get_value", return_value=0),
		):
			draft = actions.receipt_buttons("PR-1")
		self.assertEqual(draft[0][0]["url"], "https://erp.example.com/desk/purchase-receipt/PR-1")
		self.assertEqual([b["callback_data"] for b in draft[1]], ["pr:print:PR-1", "pr:submit:PR-1"])
		self.assertFalse(any("copy_text" in b for row in draft for b in row))

		with patch("frappe.db.get_value", return_value=1):
			submitted = actions.receipt_buttons("PR-1")
		self.assertEqual([b.get("callback_data") for b in submitted[0]], [None, "pr:print:PR-1"])

	def test_reply_is_resent_without_buttons_when_rejected(self):
		from docvision.invoice_bot import telegram

		calls = []

		def fake_call(method, timeout=15, **params):
			calls.append(params)
			if "reply_markup" in params:
				raise telegram.TelegramError("Bad Request: button URL invalid")

		with patch.object(telegram, "call", side_effect=fake_call), patch("frappe.log_error"):
			telegram.send_message(1, "done", buttons=[[{"text": "Open", "url": "http://localhost/x"}]])
		self.assertEqual(len(calls), 2)
		self.assertNotIn("reply_markup", calls[1])


class TestWebhook(IntegrationTestCase):
	TELEGRAM_ID = "999000555"

	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_single("Invoice Bot Settings")
		self._saved = {"enabled": settings.enabled, "run_as_user": settings.run_as_user}
		frappe.db.set_single_value("Invoice Bot Settings", {"enabled": 1, "run_as_user": "Administrator"})
		settings.reload()
		settings.save()
		self.secret = settings.get_password("webhook_secret")
		self.sent, self.queued = [], []
		self._patches = [
			patch("docvision.invoice_bot.telegram.send_message", side_effect=lambda c, t, reply_to=None, buttons=None: self.sent.append(t)),
			patch("frappe.enqueue", side_effect=lambda *a, **k: self.queued.append(k)),
		]
		for p in self._patches:
			p.start()

	def tearDown(self):
		for p in self._patches:
			p.stop()
		frappe.db.rollback()  # each test starts with no bot users or requests
		frappe.db.set_single_value("Invoice Bot Settings", self._saved)

	def post(self, update, token=None):
		from docvision.invoice_bot.webhook import receive_update

		headers = {"X-Telegram-Bot-Api-Secret-Token": self.secret if token is None else token}
		frappe.local.request = Request(EnvironBuilder(method="POST", json=update, headers=headers).get_environ())
		frappe.local.response = frappe._dict()
		self.sent.clear()
		self.queued.clear()
		return receive_update()

	def message(self, update_id, **extra):
		return {
			"update_id": update_id,
			"message": {
				"message_id": update_id,
				"chat": {"id": 4242, "type": "private"},
				"from": {"id": int(self.TELEGRAM_ID), "first_name": "Store"},
				**extra,
			},
		}

	def allow(self):
		self.post(self.message(1, text="/start"))
		frappe.db.set_value("Invoice Bot User", self.TELEGRAM_ID, "allow_access", 1)

	def test_only_system_manager_can_link_erp_user(self):
		self.allow()
		doc = frappe.get_doc("Invoice Bot User", self.TELEGRAM_ID)
		frappe.set_user("Guest")  # any user without System Manager
		try:
			doc.user = "Administrator"
			with self.assertRaises(frappe.PermissionError):
				doc.save(ignore_permissions=True)
		finally:
			frappe.set_user("Administrator")

	def test_wrong_secret_is_rejected(self):
		self.assertEqual(self.post(self.message(1, text="/start"), token="wrong"), {"ok": False})
		self.assertEqual(frappe.local.response.http_status_code, 403)
		self.assertFalse(frappe.db.exists("Invoice Bot User", self.TELEGRAM_ID))

	def test_new_user_is_added_without_access(self):
		self.post(self.message(1, photo=[{"file_id": "f"}]))
		self.assertEqual(frappe.db.get_value("Invoice Bot User", self.TELEGRAM_ID, "allow_access"), 0)
		self.assertIn("do not have access", self.sent[0])
		self.assertFalse(self.queued)

	def test_photo_is_logged_and_queued_once(self):
		self.allow()
		self.post(self.message(2, photo=[{"file_id": "small"}, {"file_id": "big"}]))
		self.assertEqual(len(self.queued), 1)
		self.assertEqual(self.queued[0]["file_id"], "big")
		request = frappe.get_doc("Invoice Bot Request", self.queued[0]["request_name"])
		self.assertEqual((request.status, request.chat_id), ("Queued", "4242"))

		self.post(self.message(2, photo=[{"file_id": "big"}]))  # Telegram retry
		self.assertFalse(self.queued)

		self.post(self.message(3, photo=[{"file_id": "next"}]))  # while busy
		self.assertFalse(self.queued)
		self.assertIn("still being processed", self.sent[0])

	def test_unsupported_document_is_refused(self):
		self.allow()
		self.post(self.message(2, document={"file_id": "z", "mime_type": "application/zip"}))
		self.assertFalse(self.queued)
		self.assertIn("Only JPG", self.sent[0])

	def test_pdf_document_is_queued(self):
		self.allow()
		self.post(self.message(2, document={"file_id": "p", "mime_type": "application/pdf", "file_name": "inv.pdf"}))
		self.assertEqual(len(self.queued), 1)

	def tap(self, data, telegram_id=None):
		return {
			"update_id": 99,
			"callback_query": {
				"id": "cb1",
				"data": data,
				"from": {"id": int(telegram_id or self.TELEGRAM_ID)},
				"message": {"message_id": 50, "chat": {"id": 4242, "type": "private"}},
			},
		}

	def make_bot_request(self, receipt):
		frappe.get_doc(
			{"doctype": "Invoice Bot Request", "status": "Completed", "chat_id": "4242", "purchase_receipt": receipt}
		).insert(ignore_permissions=True, ignore_links=True)

	def test_button_tap_from_unknown_user_is_refused(self):
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap("pr:print:PR-X", telegram_id="12345"))
		self.assertIn("do not have access", answer.call_args.args[1])
		self.assertFalse(self.queued)

	def test_button_tap_on_receipt_not_made_by_bot_is_refused(self):
		self.allow()
		bot_made = frappe.get_all("Invoice Bot Request", filters={"purchase_receipt": ["is", "set"]}, pluck="purchase_receipt")
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0, "name": ["not in", bot_made or [""]]}, "name")
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap(f"pr:submit:{receipt}"))
		self.assertIn("not created by the bot", answer.call_args.args[1])
		self.assertFalse(self.queued or self.sent)

	def test_print_and_submit_need_a_linked_erp_user(self):
		self.allow()
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0}, "name")
		self.make_bot_request(receipt)
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap(f"pr:print:{receipt}"))
		self.assertIn("not linked to an ERP user", answer.call_args.args[1])
		self.assertFalse(self.queued)

	def test_print_and_submit_need_the_users_own_permission(self):
		self.allow()
		frappe.db.set_value("Invoice Bot User", self.TELEGRAM_ID, "user", "Guest")
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0}, "name")
		self.make_bot_request(receipt)
		with patch("docvision.invoice_bot.telegram.answer_callback") as answer:
			self.post(self.tap(f"pr:submit:{receipt}"))
			self.assertIn("does not have permission to submit", answer.call_args.args[1])
			self.post(self.tap(f"pr:print:{receipt}"))
			self.assertIn("does not have permission to print", answer.call_args.args[1])
		self.assertFalse(self.queued or self.sent)

	def test_print_queues_pdf_and_submit_asks_first(self):
		self.allow()
		frappe.db.set_value("Invoice Bot User", self.TELEGRAM_ID, "user", "Administrator")
		receipt = frappe.db.get_value("Purchase Receipt", {"docstatus": 0}, "name")
		self.make_bot_request(receipt)
		with patch("docvision.invoice_bot.telegram.answer_callback"):
			self.post(self.tap(f"pr:print:{receipt}"))
			self.assertEqual(self.queued[0]["receipt"], receipt)
			self.assertTrue(self.queued[0]["job_id"].startswith("invoice-bot::send_print"))

			self.post(self.tap(f"pr:submit:{receipt}"))  # only asks; nothing submitted yet
			self.assertFalse(self.queued)
			self.assertIn("Submit Purchase Receipt", self.sent[0])

			with patch("docvision.invoice_bot.telegram.edit_buttons"):
				self.post(self.tap(f"pr:confirm:{receipt}:50"))
			self.assertTrue(self.queued[0]["job_id"].startswith("invoice-bot::submit_receipt"))
			self.assertEqual(self.queued[0]["source_message"], "50")
		self.assertEqual(frappe.db.get_value("Purchase Receipt", receipt, "docstatus"), 0)

	def test_group_chats_are_ignored(self):
		update = self.message(2, photo=[{"file_id": "big"}])
		update["message"]["chat"]["type"] = "group"
		self.post(update)
		self.assertFalse(self.queued or self.sent)


class TestHubReader(IntegrationTestCase):
	"""The reading runs as the hub AI Function supplier_invoice_reader (TASK41818)."""

	def linked_agent(self):
		from docvision.invoice_bot import setup

		setup.ensure_agent()
		frappe.db.set_value("AI Agent", setup.AGENT_NAME, "ai_function", setup.FUNCTION_NAME)
		# the old engine would make a real model call
		blocked = patch("finbyzai.ai.agent.agent_service.AgentService.invoke", side_effect=AssertionError("old engine"))
		blocked.start()
		self.addCleanup(blocked.stop)
		return setup.AGENT_NAME

	def test_function_keeps_the_agents_prompt_and_schema(self):
		from docvision.invoice_bot import setup

		(prompt,) = setup.prompts()
		(function,) = setup.functions()
		self.assertEqual((prompt["system"], prompt["user"]), (setup.SYSTEM_PROMPT, "{{ query }}"))
		self.assertEqual((function["kind"], function["output_schema"]), ("JSON", setup.OUTPUT_SCHEMA))
		self.assertEqual(function["temperature"], 0)

	def test_agent_links_to_the_function_unless_its_prompt_was_changed(self):
		from docvision.invoice_bot import setup

		setup.ensure_agent()
		self.assertEqual(frappe.db.get_value("AI Agent", setup.AGENT_NAME, "ai_function"), setup.FUNCTION_NAME)
		self.assertEqual(frappe.db.get_value("AI Function", setup.FUNCTION_NAME, "engine"), "docvision")

		message = {"parent": setup.AGENT_NAME, "type": "system"}
		self.addCleanup(frappe.db.set_value, "Chat Message", message, "content", setup.SYSTEM_PROMPT)
		self.addCleanup(frappe.db.set_value, "AI Agent", setup.AGENT_NAME, "ai_function", setup.FUNCTION_NAME)
		frappe.db.set_value("AI Agent", setup.AGENT_NAME, "ai_function", None)
		frappe.db.set_value("Chat Message", message, "content", "Our own prompt")
		setup.ensure_agent()
		self.assertFalse(frappe.db.get_value("AI Agent", setup.AGENT_NAME, "ai_function"))

	def test_linked_agent_reads_through_the_function_and_counts_usage(self):
		from docvision.invoice_bot import extraction, setup

		self.linked_agent()
		call = frappe.get_doc(
			{
				"doctype": "AI Call", "status": "Success", "model": "openrouter/openai/gpt-4.1", "input_tokens": 1200,
				"output_tokens": 300, "cost": 0.0042, "cost_source": "Provider",
			}
		)
		call.flags.ignore_mandatory = call.flags.ignore_links = True
		call.insert(ignore_permissions=True)
		output = {"is_invoice": True, "items": [{"description": "Ball valve 2in", "qty": 4}, {"description": " ", "qty": 0}]}
		tracker = UsageTracker()
		with patch("finbyzai.hub.functions.run_function", return_value={"output": output, "ai_call": call.name}) as run:
			data, model = extraction.read_invoice(setup.AGENT_NAME, "AAAA", caption="urgent", tracker=tracker)
		name, inputs = run.call_args.args
		self.assertEqual(name, setup.FUNCTION_NAME)
		self.assertEqual(inputs["image_url"], "data:image/jpeg;base64,AAAA")
		self.assertIn("urgent", inputs["query"])
		self.assertEqual([item["description"] for item in data["items"]], ["Ball valve 2in"])
		self.assertEqual(model, "openrouter/openai/gpt-4.1")
		self.assertEqual((tracker.input_tokens, tracker.output_tokens), (1200, 300))
		self.assertEqual(tracker.cost(), (0.0042, "AI Call (Provider)"))

	def test_too_large_image_is_refused_before_the_call(self):
		from docvision.invoice_bot import extraction, setup

		self.linked_agent()
		with patch("finbyzai.hub.functions.run_function") as run, patch("finbyzai.hub.functions.MAX_IMAGE_URL_LENGTH", 10):
			with self.assertRaises(ExtractionError):
				extraction.read_invoice(setup.AGENT_NAME, "A" * 100)
		run.assert_not_called()
