"""Turn the invoice file into one JPEG and read it with the configured AI Agent."""

import base64
import json
import io

import frappe
from frappe import _
from PIL import Image, ImageOps

MAX_SIDE = 2400  # px; enough for small print, keeps the request size sane
PDF_DPI = 200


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
		image = pdf[0].render(scale=PDF_DPI / 72).to_pil()
		pdf.close()
	else:
		try:
			image = Image.open(io.BytesIO(content))
			image = ImageOps.exif_transpose(image)
		except Exception:
			raise ExtractionError("The image could not be opened. Please send a JPG or PNG.")

	image = image.convert("RGB")
	image.thumbnail((MAX_SIDE, MAX_SIDE))
	buffer = io.BytesIO()
	image.save(buffer, format="JPEG", quality=88)
	return base64.b64encode(buffer.getvalue()).decode(), pages


def read_invoice(agent_name, image_b64, caption=""):
	"""Call the AI Agent and return the invoice as a plain dict."""
	from finbyzai.ai.agent.agent_service import AgentService

	if not agent_name:
		frappe.throw(_("AI Agent is not set in Invoice Bot Settings."))

	service = AgentService(agent_name)
	query = "Read this supplier invoice and return the JSON."
	if caption:
		query += f"\nNote from the sender: {caption}"
	try:
		response = service.invoke(query=query, image_b64=image_b64)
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
