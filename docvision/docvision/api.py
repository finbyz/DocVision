"""Desk "Scan Card" API: read a business card image with AI and return field values for a new record.

Called by public/js/vision_{contact,customer,lead,supplier}.js. Nothing is saved here: the desk opens a new form
with these values and the user reviews and saves it.

Model: DocVision Settings (API key, model, base URL of any OpenAI-compatible API). If no API key is set there, the
AI Agent in Telegram Setting is used instead (the same agent the Telegram bot uses).
"""

import base64
import json
import mimetypes

import frappe
from frappe import _

MAX_IMAGE_BYTES = 10 * 1024 * 1024

PROMPT = """Read this business card image and return ONE JSON object with exactly these keys:
salutation, first_name, middle_name, last_name, designation, company_name, website,
emails (list of strings), mobiles (list of strings), phones (list of strings, landline numbers),
address_line1, address_line2, city, state, pincode, country.
Copy text as printed on the card. Use an empty string or an empty list when a value is not on the card.
Never guess or invent values."""


@frappe.whitelist(methods=["POST"])
def extract_data_from_image(file_id):
	"""Scan Card on the Contact list."""
	frappe.has_permission("Contact", "create", throw=True)
	return to_contact(extract_card(file_id))


@frappe.whitelist(methods=["POST"])
def extract_lead_from_image(file_id):
	"""Scan Card on the Lead list."""
	frappe.has_permission("Lead", "create", throw=True)
	return to_lead(extract_card(file_id))


@frappe.whitelist(methods=["POST"])
def extract_customer_from_image(file_id):
	"""Scan Card on the Customer list."""
	frappe.has_permission("Customer", "create", throw=True)
	return to_party(extract_card(file_id), "Customer")


@frappe.whitelist(methods=["POST"])
def extract_supplier_from_image(file_id):
	"""Scan Card on the Supplier list."""
	frappe.has_permission("Supplier", "create", throw=True)
	return to_party(extract_card(file_id), "Supplier")


# ---------------------------------------------------------------- reading the card


def extract_card(file_url):
	"""Return the card as a normalised dict (see normalise())."""
	data_url = image_data_url(file_url)

	settings = frappe.get_single("DocVision Settings")
	api_key = settings.get_password("api_key", raise_exception=False)
	if api_key:
		raw = call_openai_compatible(settings, api_key, data_url)
	else:
		agent_name = frappe.db.get_single_value("Telegram Setting", "ai_agent")
		if not agent_name:
			frappe.throw(_("Set an API key in DocVision Settings, or an AI Agent in Telegram Setting, to scan cards."))
		raw = frappe.get_doc("AI Agent", agent_name).agent_service.invoke(
			image_url=data_url, context="Scanned from the ERPNext desk"
		)

	card = normalise(raw)
	if not (card["first_name"] or card["last_name"] or card["company_name"] or card["emails"] or card["phones"]):
		frappe.throw(_("No business card details found. Use a clear, well-lit photo of one card."))
	return card


def image_data_url(file_url):
	"""Read an uploaded File the user may read and return it as a base64 data URL."""
	if not file_url:
		frappe.throw(_("Upload an image of the card first."))
	name = frappe.db.get_value("File", {"file_url": file_url}, "name", order_by="creation desc")
	if not name:
		frappe.throw(_("Uploaded file not found."))
	file = frappe.get_doc("File", name)
	if not file.has_permission("read"):
		frappe.throw(_("Not permitted to read this file."), frappe.PermissionError)

	mime = mimetypes.guess_type(file.file_name or file_url)[0] or ""
	if not mime.startswith("image/"):
		frappe.throw(_("Please upload an image (JPG or PNG)."))

	content = file.get_content()
	if isinstance(content, str):
		content = content.encode()
	if len(content) > MAX_IMAGE_BYTES:
		frappe.throw(_("The image is too large. Use a photo under 10 MB."))
	return f"data:{mime};base64,{base64.b64encode(content).decode()}"


def call_openai_compatible(settings, api_key, data_url):
	from openai import OpenAI

	client = OpenAI(api_key=api_key, base_url=(settings.base_url or None), timeout=60)
	response = client.chat.completions.create(
		model=settings.default_model,
		temperature=0,
		response_format={"type": "json_object"},
		messages=[
			{
				"role": "user",
				"content": [
					{"type": "text", "text": PROMPT},
					{"type": "image_url", "image_url": {"url": data_url}},
				],
			}
		],
	)
	text = response.choices[0].message.content or "{}"
	try:
		return json.loads(text)
	except ValueError:
		frappe.throw(_("The AI model did not return valid data. Try again or choose another model."))


# ---------------------------------------------------------------- normalising


def _get(obj, key, default=None):
	if obj is None:
		return default
	if isinstance(obj, dict):
		return obj.get(key, default)
	return getattr(obj, key, default)


def _text(value):
	return (str(value).strip() if value not in (None, "") else "")[:140]


def _list(value, inner_key=None):
	out = []
	for item in value or []:
		v = _get(item, inner_key) if (inner_key and not isinstance(item, str)) else item
		v = _text(v)
		if v and v not in out:
			out.append(v)
	return out


def normalise(raw):
	"""Accept the DocVision prompt shape or the Telegram agent's shape (email_ids, phone_nos, address{})."""
	if hasattr(raw, "model_dump"):
		raw = raw.model_dump()
	elif hasattr(raw, "dict") and not isinstance(raw, dict):
		raw = raw.dict()
	if isinstance(raw, str):
		try:
			raw = json.loads(raw)
		except ValueError:
			raw = {}
	raw = raw or {}

	address = _get(raw, "address") or {}
	emails = _list(_get(raw, "emails")) or _list(_get(raw, "email_ids"), "email_id")
	phones = _list(_get(raw, "mobiles")) + _list(_get(raw, "phones"))
	phones = phones or _list(_get(raw, "phone_nos"), "phone")

	def addr(key):
		return _text(_get(raw, key) or _get(address, key))

	return {
		"salutation": _text(_get(raw, "salutation")),
		"first_name": _text(_get(raw, "first_name")),
		"middle_name": _text(_get(raw, "middle_name")),
		"last_name": _text(_get(raw, "last_name")),
		"designation": _text(_get(raw, "designation")),
		"company_name": _text(_get(raw, "company_name") or _get(raw, "core_company_name")),
		"website": _text(_get(raw, "website") or _get(raw, "company_domain")),
		"emails": emails,
		"phones": list(dict.fromkeys(phones)),
		"address_line1": addr("address_line1"),
		"address_line2": addr("address_line2"),
		"city": addr("city"),
		"state": addr("state"),
		"pincode": addr("pincode"),
		"country": addr("country"),
	}


# ---------------------------------------------------------------- field values per doctype


def _link(doctype, value):
	return value if value and frappe.db.exists(doctype, value) else None


def _clean(values):
	return {k: v for k, v in values.items() if v not in (None, "", [])}


def to_contact(c):
	return _clean(
		{
			"salutation": _link("Salutation", c["salutation"]),
			"first_name": c["first_name"] or c["company_name"],
			"middle_name": c["middle_name"],
			"last_name": c["last_name"],
			"designation": c["designation"],
			"company_name": c["company_name"],
			"email_ids": [{"email_id": e, "is_primary": 1 if i == 0 else 0} for i, e in enumerate(c["emails"])],
			"phone_nos": [
				{"phone": p, "is_primary_mobile_no": 1 if i == 0 else 0, "is_primary_phone": 1 if i == 1 else 0}
				for i, p in enumerate(c["phones"])
			],
		}
	)


def to_lead(c):
	return _clean(
		{
			"salutation": _link("Salutation", c["salutation"]),
			"first_name": c["first_name"] or c["company_name"],
			"middle_name": c["middle_name"],
			"last_name": c["last_name"],
			"job_title": c["designation"],
			"company_name": c["company_name"],
			"email_id": c["emails"][0] if c["emails"] else None,
			"mobile_no": c["phones"][0] if c["phones"] else None,
			"phone": c["phones"][1] if len(c["phones"]) > 1 else None,
			"website": c["website"],
			"city": c["city"],
			"state": c["state"],
			"country": _link("Country", c["country"]),
		}
	)


def to_party(c, doctype):
	"""Customer or Supplier. email_id / mobile_no make ERPNext create the primary contact on save."""
	person = " ".join(x for x in (c["first_name"], c["middle_name"], c["last_name"]) if x)
	name_field = "customer_name" if doctype == "Customer" else "supplier_name"
	type_field = "customer_type" if doctype == "Customer" else "supplier_type"
	values = {
		name_field: c["company_name"] or person,
		type_field: "Company" if c["company_name"] else "Individual",
		"website": c["website"],
		"email_id": c["emails"][0] if c["emails"] else None,
		"mobile_no": c["phones"][0] if c["phones"] else None,
	}
	if doctype == "Customer" and c["company_name"]:
		values.update({"first_name": c["first_name"], "last_name": c["last_name"]})
	if doctype == "Supplier":
		values["country"] = _link("Country", c["country"])
	return _clean(values)
