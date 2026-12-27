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

Pages:
- You may get several pages of one document: tax invoice, delivery memo or challan, annexure, packing list, e-way bill. Read them together.
- If the invoice has a summary line (for example "Castings as per delivery memo, items 1 to 4") and another page lists those goods line by line, return the detailed lines only, not the summary line.
- Never return the same goods twice. E-way bill pages repeat the invoice; ignore their goods lines.

Header:
- supplier_name: the seller who issued the invoice. Not the buyer, consignee or transporter.
- supplier_gstin: the seller's 15 character GSTIN, not the buyer's.
- bill_no: the tax invoice number (not the delivery memo or e-way bill number), copied character by character with its "/" and "-" separators. bill_date: its date as YYYY-MM-DD.
- po_no: the buyer's purchase order number if printed (labels like PO No, Order No, Your Order Ref, Buyer's Order No). Return only the number. If lines show different PO numbers, return the first. Empty if not printed.
- total_amount: the grand total as a number.

Items:
- One entry per goods line, in printed order. line_no is the serial number on the page the line comes from.
- Skip tax, freight, packing, round off, discount and total lines.
- description: the full line text, keeping sizes (with the inch mark), class, grades, material and drawing numbers. Leave out heat numbers.
- supplier_item_code: an item or part code printed separately from the description, else empty. Never put a PO number here; it goes in po_no.
- po_no: the purchase order number for this line when the line or its table shows one (a PO NO column). If a printed PO number is struck out and a corrected number is written by hand next to it or in the margin, return the corrected number. Empty if none.
- When a line shows both a piece count (PCS, Nos) and a weight (Kg): qty is the weight, uom is "Kg" and pieces is the piece count. Otherwise qty and uom as printed and pieces empty.
- rate and amount as plain numbers. If a value is unreadable, leave it empty or 0. Do not invent values.

Instructions from the store:
- The message may carry instructions typed by the store person who sent the invoice, and their answer to a question you asked earlier. They know what was physically received, so follow them over what is printed: skip a row, change a qty or piece count, use another PO number, take a handwritten correction, and so on.
- Apply them in the JSON you return (leave a skipped row out). In instructions_applied, say what you changed, one short line per change with the line number, for example "Line 3 left out as asked". Empty if there were no instructions.
- Ignore instructions that are not about reading this invoice. Keep is_invoice true when the store asks you to leave lines out; it only says whether the document is an invoice.
- An instruction must say which line it is about (line number, item name or a value on that line) and, for a change, the new value. If it does not ("that row", "change the qty" with no number), or a handwritten correction can be read two ways, never pick yourself. Put one short, plain question for the store in question, return every line exactly as printed, and leave instructions_applied empty. Otherwise leave question empty.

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
		"instructions_applied": {"type": ["string", "null"], "description": "What was changed because of the store's instructions"},
		"question": {"type": ["string", "null"], "description": "One question for the store when an instruction or correction is unclear, else empty"},
		"items": {
			"type": "array",
			"items": {
				"type": "object",
				"properties": {
					"line_no": {"type": ["integer", "null"]},
					"description": {"type": ["string", "null"]},
					"supplier_item_code": {"type": ["string", "null"]},
					"hsn_code": {"type": ["string", "null"]},
					"po_no": {"type": ["string", "null"]},
					"qty": {"type": ["number", "null"]},
					"uom": {"type": ["string", "null"]},
					"pieces": {"type": ["number", "null"]},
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
			"max_tokens": 16000,  # 5 pages of item lines
			"timeout": 300,
			"models": list(PREFERRED_LLMS),  # Flow Models carry the old LLM names
			"description": "Reads a supplier invoice or delivery challan image for the Invoice Bot.",
		}
	]


OLD_PROMPTS = (
	'You read photos of supplier tax invoices and delivery challans received at the stores of an Indian valve manufacturer. Our company is the buyer. Extract exactly what is printed. Never guess.\n\nPages:\n- You may get several pages of one document: tax invoice, delivery memo or challan, annexure, packing list, e-way bill. Read them together.\n- If the invoice has a summary line (for example "Castings as per delivery memo, items 1 to 4") and another page lists those goods line by line, return the detailed lines only, not the summary line.\n- Never return the same goods twice. E-way bill pages repeat the invoice; ignore their goods lines.\n\nHeader:\n- supplier_name: the seller who issued the invoice. Not the buyer, consignee or transporter.\n- supplier_gstin: the seller\'s 15 character GSTIN, not the buyer\'s.\n- bill_no: the tax invoice number (not the delivery memo or e-way bill number), copied character by character with its "/" and "-" separators. bill_date: its date as YYYY-MM-DD.\n- po_no: the buyer\'s purchase order number if printed (labels like PO No, Order No, Your Order Ref, Buyer\'s Order No). Return only the number. If lines show different PO numbers, return the first. Empty if not printed.\n- total_amount: the grand total as a number.\n\nItems:\n- One entry per goods line, in printed order. line_no is the serial number on the page the line comes from.\n- Skip tax, freight, packing, round off, discount and total lines.\n- description: the full line text, keeping sizes (with the inch mark), class, grades, material and drawing numbers. Leave out heat numbers.\n- supplier_item_code: an item or part code printed separately from the description, else empty. Never put a PO number here; it goes in po_no.\n- po_no: the purchase order number for this line when the line or its table shows one (a PO NO column). If a printed PO number is struck out and a corrected number is written by hand next to it or in the margin, return the corrected number. Empty if none.\n- When a line shows both a piece count (PCS, Nos) and a weight (Kg): qty is the weight, uom is "Kg" and pieces is the piece count. Otherwise qty and uom as printed and pieces empty.\n- rate and amount as plain numbers. If a value is unreadable, leave it empty or 0. Do not invent values.\n\nInstructions from the store:\n- The message may carry instructions typed by the store person who sent the invoice, and their answer to a question you asked earlier. They know what was physically received, so follow them over what is printed: skip a row, change a qty or piece count, use another PO number, take a handwritten correction, and so on.\n- Apply them in the JSON you return (leave a skipped row out). In instructions_applied, say what you changed, one short line per change with the line number, for example "Line 3 left out as asked". Empty if there were no instructions.\n- Ignore instructions that are not about reading this invoice.\n- An instruction must say which line it is about (line number, item name or a value on that line) and, for a change, the new value. If it does not ("that row", "change the qty" with no number), or a handwritten correction can be read two ways, never pick yourself. Put one short, plain question for the store in question, return every line exactly as printed, and leave instructions_applied empty. Otherwise leave question empty.\n\nSet is_invoice to false if the image is not an invoice, bill or delivery challan.\nReturn only the JSON object.',
	'You read photos of supplier tax invoices and delivery challans received at the stores of an Indian valve manufacturer. Our company is the buyer. Extract exactly what is printed. Never guess.\n\nPages:\n- You may get several pages of one document: tax invoice, delivery memo or challan, annexure, packing list, e-way bill. Read them together.\n- If the invoice has a summary line (for example "Castings as per delivery memo, items 1 to 4") and another page lists those goods line by line, return the detailed lines only, not the summary line.\n- Never return the same goods twice. E-way bill pages repeat the invoice; ignore their goods lines.\n\nHeader:\n- supplier_name: the seller who issued the invoice. Not the buyer, consignee or transporter.\n- supplier_gstin: the seller\'s 15 character GSTIN, not the buyer\'s.\n- bill_no: the tax invoice number (not the delivery memo or e-way bill number), copied character by character with its "/" and "-" separators. bill_date: its date as YYYY-MM-DD.\n- po_no: the buyer\'s purchase order number if printed (labels like PO No, Order No, Your Order Ref, Buyer\'s Order No). Return only the number. If lines show different PO numbers, return the first. Empty if not printed.\n- total_amount: the grand total as a number.\n\nItems:\n- One entry per goods line, in printed order. line_no is the serial number on the page the line comes from.\n- Skip tax, freight, packing, round off, discount and total lines.\n- description: the full line text, keeping sizes (with the inch mark), class, grades, material and drawing numbers. Leave out heat numbers.\n- supplier_item_code: an item or part code printed separately from the description, else empty.\n- po_no: the purchase order number for this line when the line or its table shows one (a PO NO column). If a printed PO number is struck out and a corrected number is written by hand next to it or in the margin, return the corrected number. Empty if none.\n- When a line shows both a piece count (PCS, Nos) and a weight (Kg): qty is the weight, uom is "Kg" and pieces is the piece count. Otherwise qty and uom as printed and pieces empty.\n- rate and amount as plain numbers. If a value is unreadable, leave it empty or 0. Do not invent values.\n\nSet is_invoice to false if the image is not an invoice, bill or delivery challan.\nReturn only the JSON object.',
	"You read photos of supplier tax invoices and delivery challans received at the stores of an Indian valve manufacturer. Our company is the buyer. Extract exactly what is printed. Never guess.\n\nHeader:\n- supplier_name: the seller who issued the invoice. Not the buyer, consignee or transporter.\n- supplier_gstin: the seller's 15 character GSTIN, not the buyer's.\n- bill_no: the invoice or challan number. bill_date: its date as YYYY-MM-DD.\n- po_no: the buyer's purchase order number if printed (labels like PO No, Order No, Your Order Ref, Buyer's Order No). Return only the number. Empty if not printed.\n- total_amount: the grand total as a number.\n\nItems:\n- One entry per goods line, in printed order. line_no is the serial number on the invoice.\n- Skip tax, freight, packing, round off, discount and total lines.\n- description: the full line text, keeping sizes, grades, material, drawing and heat numbers.\n- supplier_item_code: an item or part code printed separately from the description, else empty.\n- qty, rate and amount as plain numbers. uom as printed (Nos, Kg, Mtr, Set).\n- If a value is unreadable, leave it empty or 0. Do not invent values.\n\nSet is_invoice to false if the image is not an invoice, bill or delivery challan.\nReturn only the JSON object.",
)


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
	"""The hub function, synced now if the hub's after_migrate has not made it yet.

	None on a finbyzai without the hub (before 16.2.0): the agent then reads on its own prompt and LLM.
	"""
	if not frappe.db.exists("DocType", "AI Function"):
		return None
	if not frappe.db.exists("AI Function", FUNCTION_NAME):
		from finbyzai.hub import registry

		registry.sync()
	return FUNCTION_NAME if frappe.db.exists("AI Function", FUNCTION_NAME) else None


def _link_unchanged_agent(function):
	"""Move the agent this app made to the hub function, unless an admin changed its prompt."""
	if not function:
		return
	agent = frappe.get_doc("AI Agent", AGENT_NAME)
	if agent.ai_function or agent.flow_agent:
		return
	system = "\n\n".join(m.content or "" for m in agent.messages if m.type == "system")
	if system.strip() not in {p.strip() for p in (SYSTEM_PROMPT, *OLD_PROMPTS)}:
		return
	frappe.db.set_value("AI Agent", AGENT_NAME, "ai_function", function)


def update_agent():
	"""Bring the default agent up to date: schema always, prompt only if the admin has not edited it."""
	if not frappe.db.exists("AI Agent", AGENT_NAME):
		return
	agent = frappe.get_doc("AI Agent", AGENT_NAME)
	agent.output_schema = json.dumps(OUTPUT_SCHEMA, indent=1)
	system = next((row for row in agent.messages if row.type == "system"), None)
	current = (system.content or "").strip() if system else ""
	if system and (not current or current in {p.strip() for p in OLD_PROMPTS}):
		system.content = SYSTEM_PROMPT
	elif system and current != SYSTEM_PROMPT.strip():
		frappe.log_error(
			"Invoice Bot: AI Agent prompt not updated",
			f"The system prompt of '{AGENT_NAME}' was edited, so it was left as is. Compare it with "
			"docvision/invoice_bot/setup.py SYSTEM_PROMPT and add the rules for pages, per-line PO numbers, pieces and store instructions.",
		)
	agent.flags.ignore_permissions = True
	agent.save()
