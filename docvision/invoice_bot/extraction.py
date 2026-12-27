"""Turn the invoice file into JPEG pages and read them with the configured AI Agent or its hub AI Function."""

import base64
import json
import io

import frappe
from frappe import _
from PIL import Image, ImageOps

MAX_SIDE = 2400  # px; enough for small print, keeps the request size sane
PDF_DPI = 200
MAX_RENDER_SIDE = MAX_SIDE * 2  # px; cap before shrinking, so a huge page cannot exhaust memory
MAX_IMAGE_PIXELS = 60_000_000  # about 60 MP; a real invoice photo is far smaller


class ExtractionError(Exception):
	"""A problem the user should hear about in plain words."""


MAX_INSTRUCTION_CHARS = 1000  # longest caption or answer passed to the AI
MAX_PAGES = 5  # pages sent to the AI; invoice + delivery memo + annexure fit well within this


def to_jpeg_pages(content, mime_type, max_pages=MAX_PAGES):
	"""Return (list of base64 JPEGs, total page count). PDFs give one JPEG per page, up to max_pages."""
	if mime_type != "application/pdf":
		return [_encode(_open_image(content))], 1

	import pypdfium2 as pdfium

	try:
		pdf = pdfium.PdfDocument(content)
	except Exception:
		raise ExtractionError("The PDF could not be opened. It may be damaged or password protected.")
	try:
		total = len(pdf)
		if not total:
			raise ExtractionError("The PDF has no pages.")
		images = []
		for index in range(min(total, max_pages)):
			page = pdf[index]
			width, height = page.get_size()  # points
			# 200 DPI, but never more than MAX_RENDER_SIDE pixels on the longest side.
			scale = min(PDF_DPI / 72, MAX_RENDER_SIDE / max(width, height, 1))
			images.append(_encode(page.render(scale=scale).to_pil()))
		return images, total
	finally:
		pdf.close()


def to_jpeg_base64(content, mime_type):
	"""Return (base64 JPEG of the first page, total page count)."""
	images, total = to_jpeg_pages(content, mime_type, max_pages=1)
	return images[0], total


def _open_image(content):
	try:
		image = Image.open(io.BytesIO(content))  # reads the header only
	except Exception:
		raise ExtractionError("The image could not be opened. Please send a JPG or PNG.")
	if image.width * image.height > MAX_IMAGE_PIXELS:
		raise ExtractionError("The image is too large. Please send a normal photo or a PDF.")
	try:
		image.draft("RGB", (MAX_RENDER_SIDE, MAX_RENDER_SIDE))  # JPEG: decode at reduced size
		return ImageOps.exif_transpose(image)
	except Image.DecompressionBombError:
		raise ExtractionError("The image is too large. Please send a normal photo or a PDF.")
	except Exception:
		raise ExtractionError("The image could not be opened. Please send a JPG or PNG.")


def _encode(image):
	image = image.convert("RGB")
	image.thumbnail((MAX_SIDE, MAX_SIDE))
	buffer = io.BytesIO()
	image.save(buffer, format="JPEG", quality=88)
	return base64.b64encode(buffer.getvalue()).decode()


class UsageTracker:
	"""Collects tokens and cost from every LLM call made while reading one invoice."""

	def __init__(self):
		self.model = None
		self.input_tokens = 0
		self.output_tokens = 0
		self.provider_cost = 0.0
		self.calls = 0
		self.calls_with_cost = 0
		self.cost_label = "Billed by provider"

	def handler(self):
		from langchain_core.callbacks import BaseCallbackHandler

		tracker = self

		class Handler(BaseCallbackHandler):
			def on_llm_end(self, response, **kwargs):
				try:
					tracker.add(response)
				except Exception:
					# cost tracking must never break reading the invoice
					try:
						frappe.log_error(title="Invoice Bot: usage tracking failed")
					except Exception:
						pass

		return Handler()

	def add(self, response):
		output = response.llm_output or {}
		usage = output.get("token_usage")
		self.calls += 1
		self.model = output.get("model") or output.get("model_name") or self.model

		meta = None
		for generations in response.generations or []:
			for generation in generations:
				meta = getattr(getattr(generation, "message", None), "usage_metadata", None) or meta
		if meta:
			self.input_tokens += int(meta.get("input_tokens") or 0)
			self.output_tokens += int(meta.get("output_tokens") or 0)
		elif usage is not None:
			self.input_tokens += int(_get(usage, "prompt_tokens") or 0)
			self.output_tokens += int(_get(usage, "completion_tokens") or 0)

		# OpenRouter and some other providers report the billed cost with each call.
		cost = _get(usage, "cost") if usage is not None else None
		if cost is not None:
			self.provider_cost += float(cost)
			self.calls_with_cost += 1

	def add_ai_calls(self, names):
		"""Usage from hub AI Call rows. Their cost is the provider's figure or the hub's price."""
		rows = frappe.get_all(
			"AI Call",
			filters={"name": ("in", names)},
			fields=["model", "input_tokens", "output_tokens", "cost", "cost_source"],
			order_by="creation asc",
		)
		for row in rows:
			self.calls += 1
			self.model = row.model or self.model
			self.input_tokens += int(row.input_tokens or 0)
			self.output_tokens += int(row.output_tokens or 0)
			if row.cost is not None and row.cost_source not in (None, "", "Unknown"):
				self.provider_cost += float(row.cost)
				self.calls_with_cost += 1
				self.cost_label = f"AI Call ({row.cost_source})"

	def cost(self):
		"""(cost in USD or None, where the figure came from)."""
		# Use the billed figure only when every call reported it, else it would be too low.
		if self.calls and self.calls_with_cost == self.calls:
			return round(self.provider_cost, 6), self.cost_label
		price = price_from_litellm(self.model, self.input_tokens, self.output_tokens)
		if price:
			return round(price, 6), "LiteLLM price list"
		return None, "Not available"


def _get(obj, key):
	if isinstance(obj, dict):
		return obj.get(key)
	return getattr(obj, key, None)


def price_from_litellm(model, input_tokens, output_tokens):
	"""Estimate from LiteLLM's public price list when the provider does not report cost."""
	if not model or not (input_tokens or output_tokens):
		return None
	try:
		import litellm
	except Exception:
		return None
	names = [model]
	if model.startswith("openrouter/"):
		names += [model.split("/", 1)[1], model.rsplit("/", 1)[-1]]
	for name in names:
		try:
			prompt, completion = litellm.cost_per_token(
				model=name, prompt_tokens=input_tokens, completion_tokens=output_tokens
			)
		except Exception:
			continue
		if prompt or completion:
			return prompt + completion
	return None


def read_invoice(agent_name, images, caption="", tracker=None, reference=None, question="", answer=""):
	"""Call the AI Agent and return (invoice as a plain dict, model name).

	`images` is one base64 JPEG or a list of them (one per page); send at most
	pages_supported(agent). An agent linked to a hub AI Function runs that function with
	every page as its `image_urls` input. `reference` is the (doctype, name) the AI Calls
	are logged against. An agent on the old path gets every page: pages after the first
	are added to its prompt in memory, after its first image, so an admin's own prompt
	and model are kept.
	"""
	from finbyzai.ai.agent.agent_service import AgentService

	if not agent_name:
		frappe.throw(_("AI Agent is not set in Invoice Bot Settings."))

	images = [images] if isinstance(images, str) else list(images)
	query = "Read this supplier invoice and return the JSON."
	if len(images) > 1:
		query += f" It has {len(images)} pages; read all of them together as one document."
	if caption:
		query += (
			"\n\nInstructions from the store person who sent this invoice "
			f"(follow them over what is printed):\n{caption.strip()[:MAX_INSTRUCTION_CHARS]}"
		)
	if question and answer:
		query += (
			f"\n\nYou asked the store: {question.strip()}\nThe store answered: {answer.strip()[:MAX_INSTRUCTION_CHARS]}\n"
			"Apply the answer. Ask again only if the answer still leaves it impossible to decide."
		)
	function = hub_function(agent_name)
	if function:
		if len(images) > _function_page_limit():
			# an older hub sends one image only; the other pages would be dropped unread
			frappe.throw(_("The installed FinByz AI reads one page at a time. Please update it."))
		data, model = _read_with_function(function, query, images, tracker, reference)
		return _clean_items(data), model

	agent_doc = frappe.get_doc("AI Agent", agent_name)
	extra = {}
	if len(images) > 1:
		add_page_messages(agent_doc, len(images))
		extra = {f"page_{n}_b64": image for n, image in enumerate(images[1:], start=2)}
	service = AgentService(agent_doc)
	try:
		callbacks = [tracker.handler()] if tracker else None
		response = service.invoke(query=query, image_b64=images[0], callbacks=callbacks, **extra)
	except Exception as e:
		# The model answered with JSON that does not fit the schema (say, a null where a
		# string is expected). The JSON itself is still usable, so read it directly.
		response = _json_from_parser_error(e)
		if response is None:
			raise

	if hasattr(response, "model_dump"):
		data = response.model_dump()
	elif isinstance(response, dict):
		data = response.get("output", response)
	else:
		data = frappe.parse_json(str(response))
	if not isinstance(data, dict):
		raise ExtractionError("The AI did not return invoice data.")
	return _clean_items(data), service.agent_doc.llm


def hub_function(agent_name):
	"""The hub AI Function the agent is linked to. None on a finbyzai without the hub (before 16.2.0)."""
	if not frappe.get_meta("AI Agent").has_field("ai_function"):
		return None
	return frappe.db.get_value("AI Agent", agent_name, "ai_function")


def pages_supported(agent_name, max_pages=MAX_PAGES):
	"""How many pages one reading can take. A hub AI Function takes as many as the hub sends."""
	if not hub_function(agent_name):
		return max_pages
	return min(max_pages, _function_page_limit())


def _function_page_limit():
	"""Images one hub AI Function call sends: MAX_IMAGE_URLS, or 1 on a hub without `image_urls`."""
	from finbyzai.hub import functions

	return getattr(functions, "MAX_IMAGE_URLS", 1)


def _read_with_function(function, query, images, tracker, reference):
	"""Run the hub function with the pages as data URLs. Each model call is an AI Call."""
	from finbyzai.hub import functions

	image_urls = [f"data:image/jpeg;base64,{image}" for image in images]
	# the function leaves out an image over its limits, and the model would not read that page
	if any(len(url) > functions.MAX_IMAGE_URL_LENGTH for url in image_urls):
		raise ExtractionError("The image is too large to read. Please send a smaller photo or a PDF.")
	total_limit = getattr(functions, "MAX_TOTAL_IMAGE_URL_LENGTH", None)
	if total_limit and sum(map(len, image_urls)) > total_limit:
		raise ExtractionError("The pages are too large to read together. Please send fewer pages or a smaller PDF.")
	inputs = {"query": query}
	if hasattr(functions, "MAX_IMAGE_URLS"):
		inputs["image_urls"] = image_urls
	else:
		inputs["image_url"] = image_urls[0]  # an older hub; read_invoice sends it one page only
	doctype, name = reference or (None, None)
	started = frappe.utils.now()
	result = {}
	try:
		result = functions.run_function(function, inputs, reference_doctype=doctype, reference_name=name)
	finally:
		# usage counts even when the call fails; the function may call twice (a JSON repair,
		# or the fallback model), so with a reference every AI Call since the start is read
		calls = [result.get("ai_call")]
		if name:
			calls = frappe.get_all(
				"AI Call",
				filters={"reference_doctype": doctype, "reference_name": name, "creation": (">=", started)},
				pluck="name",
			)
		if tracker and any(calls):
			tracker.add_ai_calls([call for call in calls if call])
	data = result.get("output")
	if not isinstance(data, dict):
		raise ExtractionError("The AI did not return invoice data.")
	model = frappe.db.get_value("AI Call", result.get("ai_call"), "model") if result.get("ai_call") else None
	return dict(data), model or frappe.db.get_value("AI Function", function, "model")


def _clean_items(data):
	data["items"] = [item for item in (data.get("items") or []) if item and (item.get("description") or "").strip()]
	return data


def add_page_messages(agent_doc, page_count):
	"""Add one image message per extra page right after the agent's first image message."""
	rows = list(agent_doc.messages)
	position = next(
		(i + 1 for i, row in enumerate(rows) if row.content_type == "image" and "{image_b64}" in (row.content or "")),
		len(rows),
	)
	new_rows = [
		frappe._dict(type="human", content_type="image", content=f"base64:{{page_{n}_b64}}")
		for n in range(2, page_count + 1)
	]
	agent_doc.messages = []
	for row in rows[:position] + new_rows + rows[position:]:
		agent_doc.append("messages", {"type": row.type, "content_type": row.content_type, "content": row.content})


def _json_from_parser_error(exc):
	"""Return the model's JSON from a LangChain OutputParserException, or None."""
	from langchain_core.exceptions import OutputParserException

	while exc is not None and not isinstance(exc, OutputParserException):
		exc = exc.__cause__ or exc.__context__
	if exc is None or not exc.llm_output:
		return None
	text = str(exc.llm_output).strip()
	start, end = text.find("{"), text.rfind("}")
	if start < 0 or end <= start:
		return None
	try:
		data = json.loads(text[start : end + 1])
	except ValueError:
		return None
	return data if isinstance(data, dict) else None
