# Copyright (c) 2026, Finbyz and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

# Print and Submit from Telegram run as the linked ERP user, so only a System Manager
# may grant access or choose that user. The fields are also at permlevel 1.
PROTECTED_FIELDS = ("allow_access", "user")


class InvoiceBotUser(Document):
	def validate(self):
		if frappe.flags.in_install or frappe.flags.in_migrate or frappe.session.user == "Administrator":
			return
		if "System Manager" in frappe.get_roles():
			return
		changed = [
			self.meta.get_label(field)
			for field in PROTECTED_FIELDS
			if (self.is_new() and self.get(field)) or (not self.is_new() and self.has_value_changed(field))
		]
		if changed:
			frappe.throw(_("Only a System Manager can change {0}.").format(", ".join(changed)), frappe.PermissionError)
