from docvision.invoice_bot.setup import ensure_agent


def execute():
	"""Move the Supplier Invoice Reader to the hub AI Function supplier_invoice_reader."""
	ensure_agent()
