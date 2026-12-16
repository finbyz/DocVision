"""Default AI Agent for the invoice bot.

The reading runs as the hub AI Function supplier_invoice_reader (FinByzAI hub, TASK41818):
each call is an AI Call with its tokens and cost, under the hub's budgets. The AI Agent stays
as the link Invoice Bot Settings points to. Admins change the model or prompt on the AI
Function and its AI Prompt.
"""

import json

import frappe

AGENT_NAME = "Supplier Invoice Reader"
FUNCTION_NAME = "supplier_invoice_reader"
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


def prompts():
	"""Hub hook finbyzai_prompts."""
	return [{"name": FUNCTION_NAME, "category": "Invoice Bot", "system": SYSTEM_PROMPT, "user": "{{ query }}"}]


def functions():
	"""Hub hook finbyzai_functions. The image goes along as the `image_url` input."""
	return [
		{
			"name": FUNCTION_NAME,
			"kind": "JSON",
			"prompt": FUNCTION_NAME,
			"output_schema": OUTPUT_SCHEMA,
			"temperature": 0,
			"max_tokens": 8000,
			"timeout": 180,
			"models": list(PREFERRED_LLMS),  # Flow Models carry the old LLM names
			"description": "Reads a supplier invoice or delivery challan image for the Invoice Bot.",
		}
	]


def ensure_agent():
	"""Create the default agent and settings links when missing. Safe to run again."""
	if not frappe.db.exists("DocType", "AI Agent"):
		return

	function = _ensure_function()
	if frappe.db.exists("AI Agent", AGENT_NAME):
		_link_unchanged_agent(function)
	else:
		llm = next((name for name in PREFERRED_LLMS if frappe.db.exists("LLM", name)), None)
		if not (function or llm):
			message = (
				f"Invoice Bot: AI Agent '{AGENT_NAME}' was not created: the AI Function {FUNCTION_NAME} "
				f"could not be made and none of these LLMs exist: {', '.join(PREFERRED_LLMS)}."
			)
			print(message)
			frappe.log_error("Invoice Bot: AI Agent not created", message)
			return
		frappe.get_doc(
			{
				"doctype": "AI Agent",
				"title": AGENT_NAME,
				"ai_function": function,
				"llm_provider": frappe.db.get_value("LLM", llm, "provider") if llm else None,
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


def _ensure_function():
	"""The hub function, synced now if the hub's after_migrate has not made it yet."""
	if not frappe.db.exists("AI Function", FUNCTION_NAME):
		from finbyzai.hub import registry

		registry.sync()
	return FUNCTION_NAME if frappe.db.exists("AI Function", FUNCTION_NAME) else None


def _link_unchanged_agent(function):
	"""Move the agent this app made to the hub function, unless an admin changed its prompt."""
	agent = frappe.get_doc("AI Agent", AGENT_NAME)
	if agent.ai_function or agent.flow_agent or not function:
		return
	system = "\n\n".join(m.content or "" for m in agent.messages if m.type == "system")
	if system.strip() != SYSTEM_PROMPT.strip():
		return
	frappe.db.set_value("AI Agent", AGENT_NAME, "ai_function", function)
