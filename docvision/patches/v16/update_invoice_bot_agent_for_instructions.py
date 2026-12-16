from docvision.invoice_bot.setup import update_agent


def execute():
	"""Teach the invoice reader to follow the store's caption instructions and ask when unsure."""
	update_agent()
