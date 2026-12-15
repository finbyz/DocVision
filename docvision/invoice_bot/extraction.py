"""Turn the invoice file into one JPEG and read it with the configured AI Agent."""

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


def to_jpeg_base64(content, mime_type):
	"""Return (base64_jpeg, page_count). PDFs use page 1 only in phase 1."""
	pages = 1
	if mime_type == "application/pdf":
		import pypdfium2 as pdfium

		try:
			pdf = pdfium.PdfDocument(content)
		except Exception:
			raise ExtractionError("The PDF could not be opened. It may be damaged or password protected.")
		pages = len(pdf)
		if not pages:
			raise ExtractionError("The PDF has no pages.")
		page = pdf[0]
		width, height = page.get_size()  # points
		# 200 DPI, but never more than MAX_RENDER_SIDE pixels on the longest side.
		scale = min(PDF_DPI / 72, MAX_RENDER_SIDE / max(width, height, 1))
		image = page.render(scale=scale).to_pil()
		pdf.close()
	else:
		try:
			image = Image.open(io.BytesIO(content))  # reads the header only
		except Exception:
			raise ExtractionError("The image could not be opened. Please send a JPG or PNG.")
		if image.width * image.height > MAX_IMAGE_PIXELS:
			raise ExtractionError("The image is too large. Please send a normal photo or a PDF.")
		try:
			image.draft("RGB", (MAX_RENDER_SIDE, MAX_RENDER_SIDE))  # JPEG: decode at reduced size
			image = ImageOps.exif_transpose(image)
		except Image.DecompressionBombError:
			raise ExtractionError("The image is too large. Please send a normal photo or a PDF.")
		except Exception:
			raise ExtractionError("The image could not be opened. Please send a JPG or PNG.")

	image = image.convert("RGB")
	image.thumbnail((MAX_SIDE, MAX_SIDE))
	buffer = io.BytesIO()
	image.save(buffer, format="JPEG", quality=88)
	return base64.b64encode(buffer.getvalue()).decode(), pages


class UsageTracker:
	"""Collects tokens and cost from every LLM call made while reading one invoice."""

	def __init__(self):
		self.model = None
		self.input_tokens = 0
		self.output_tokens = 0
		self.provider_cost = 0.0
		self.calls = 0
		self.calls_with_cost = 0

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

	def cost(self):
		"""(cost in USD or None, where the figure came from)."""
		# Use the billed figure only when every call reported it, else it would be too low.
		if self.calls and self.calls_with_cost == self.calls:
			return round(self.provider_cost, 6), "Billed by provider"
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


def read_invoice(agent_name, image_b64, caption="", tracker=None):
	"""Call the AI Agent and return the invoice as a plain dict."""
	from finbyzai.ai.agent.agent_service import AgentService

	if not agent_name:
		frappe.throw(_("AI Agent is not set in Invoice Bot Settings."))

	service = AgentService(agent_name)
	query = "Read this supplier invoice and return the JSON."
	if caption:
		query += f"\nNote from the sender: {caption}"
	try:
		callbacks = [tracker.handler()] if tracker else None
		response = service.invoke(query=query, image_b64=image_b64, callbacks=callbacks)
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

	data["items"] = [item for item in (data.get("items") or []) if item and (item.get("description") or "").strip()]
	return data, service.agent_doc.llm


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
