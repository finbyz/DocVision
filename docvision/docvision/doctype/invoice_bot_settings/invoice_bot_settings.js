// Copyright (c) 2026, Finbyz and contributors
// For license information, please see license.txt

frappe.ui.form.on("Invoice Bot Settings", {
	refresh(frm) {
		if (!frm.doc.ai_agent) {
			frm.add_custom_button(__("Create AI Agent"), () => {
				frappe.call({
					method: "docvision.docvision.doctype.invoice_bot_settings.invoice_bot_settings.create_ai_agent",
					freeze: true,
					callback: () => frm.reload_doc(),
				});
			});
		}
		frm.add_custom_button(__("Register Webhook"), () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the settings first."));
				return;
			}
			frappe.call({
				method: "docvision.docvision.doctype.invoice_bot_settings.invoice_bot_settings.register_webhook",
				freeze: true,
				freeze_message: __("Registering webhook with Telegram..."),
				callback(r) {
					if (r.message) {
						frappe.msgprint(
							__("Bot @{0} now sends updates to {1}", [r.message.bot_username, r.message.webhook_url]),
							__("Webhook Registered")
						);
						frm.reload_doc();
					}
				},
			});
		});

		frm.add_custom_button(__("Webhook Status"), () => {
			frappe.call({
				method: "docvision.docvision.doctype.invoice_bot_settings.invoice_bot_settings.get_webhook_info",
				callback(r) {
					const info = r.message || {};
					frappe.msgprint(
						`<b>${__("URL")}:</b> ${frappe.utils.escape_html(info.url || __("Not set"))}<br>
						<b>${__("Pending updates")}:</b> ${info.pending_update_count || 0}<br>
						<b>${__("Last error")}:</b> ${frappe.utils.escape_html(info.last_error_message || __("None"))}`,
						__("Webhook Status")
					);
				},
			});
		});
	},
});
