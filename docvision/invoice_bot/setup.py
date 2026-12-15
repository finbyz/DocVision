"""Default AI Agent for the invoice bot. Admins can change the model or prompt in Desk."""

import json

import frappe

AGENT_NAME = "Supplier Invoice Reader"
PREFERRED_LLMS = (
	"openrouter/openai/gpt-4.1",
	"openai/gpt-4.1",
	"gemini/gemini-2.5-flash",
)

SYSTEM_PROMPT = """You read photos of supplier tax invoices and delivery challans received at the stores of an Indian valve manufacturer. Our company is the buyer. Extract exactly what is printed. Never guess.

Header:
- supplier_name: the seller who issued the invoice. Not the buyer, consignee or transporter.
- supplier_gstin: the seller's 15 character GSTIN, not the buyer's.
- bill_no: the invoice or challan number. bill_date: its date as YYYY-MM-DD.
- po_no: the buyer's purchase order number if printed (labels like PO No, Order No, Your Order Ref, Buyer's Order No). Return only the number. Empty if not printed.
- total_amount: the grand total as a number.

Items:
- One entry per goods line, in printed order. line_no is the serial number on the invoice.
- Skip tax, freight, packing, round off, discount and total lines.
- description: the full line text, keeping sizes, grades, material, drawing and heat numbers.
- supplier_item_code: an item or part code printed separately from the description, else empty.
- qty, rate and amount as plain numbers. uom as printed (Nos, Kg, Mtr, Set).
- If a value is unreadable, leave it empty or 0. Do not invent values.

Set is_invoice to false if the image is not an invoice, bill or delivery challan.
Return only the JSON object."""

OUTPUT_SCHEMA = {
	"type": "object",
	"properties": {
		"is_invoice": {"type": "boolean"},
		"supplier_name": {"type": ["string", "null"]},
		"supplier_gstin": {"type": ["string", "null"]},
		"bill_no": {"type": ["string", "null"]},
		"bill_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
		"po_no": {"type": ["string", "null"]},
		"total_amount": {"type": ["number", "null"]},
		"items": {
			"type": "array",
			"items": {
				"type": "object",
				"properties": {
					"line_no": {"type": ["integer", "null"]},
					"description": {"type": ["string", "null"]},
					"supplier_item_code": {"type": ["string", "null"]},
					"hsn_code": {"type": ["string", "null"]},
					"qty": {"type": ["number", "null"]},
					"uom": {"type": ["string", "null"]},
					"rate": {"type": ["number", "null"]},
					"amount": {"type": ["number", "null"]},
				},
				"required": ["description", "qty"],
			},
		},
	},
	"required": ["is_invoice", "items"],
}


def ensure_agent():
	"""Create the default agent and settings links when missing. Safe to run again."""
	if not frappe.db.exists("DocType", "AI Agent"):
		return

	if not frappe.db.exists("AI Agent", AGENT_NAME):
		llm = next((name for name in PREFERRED_LLMS if frappe.db.exists("LLM", name)), None)
		if not llm:
			message = (
				f"Invoice Bot: AI Agent '{AGENT_NAME}' was not created because none of these LLMs exist: "
				f"{', '.join(PREFERRED_LLMS)}. Add one, then click Create AI Agent in Invoice Bot Settings."
			)
			print(message)
			frappe.log_error("Invoice Bot: AI Agent not created", message)
			return
		frappe.get_doc(
			{
				"doctype": "AI Agent",
				"title": AGENT_NAME,
				"llm_provider": frappe.db.get_value("LLM", llm, "provider"),
				"llm": llm,
				"agent_type": "LangChain Chain",
				"temperature": 0,
				"max_tokens": 8000,
				"output_schema": json.dumps(OUTPUT_SCHEMA, indent=1),
				"messages": [
					{"type": "system", "content_type": "text", "content": SYSTEM_PROMPT},
					{"type": "human", "content_type": "image", "content": "base64:{image_b64}"},
				],
			}
		).insert(ignore_permissions=True)

	settings = frappe.get_single("Invoice Bot Settings")
	changed = False
	if not settings.ai_agent:
		settings.ai_agent = AGENT_NAME
		changed = True
	if not settings.company:
		companies = frappe.get_all("Company", pluck="name", limit=2)
		if len(companies) == 1:
			settings.company = companies[0]
			changed = True
	if changed:
		settings.flags.ignore_permissions = True
		settings.save()
	return frappe.db.exists("AI Agent", AGENT_NAME)
