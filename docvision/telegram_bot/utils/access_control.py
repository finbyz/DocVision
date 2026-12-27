"""
Access control for the Telegram bot.

Only Telegram users an admin has approved may use the bot. Approvals live in Telegram Setting > Allowed Users
(DocVision's own table). If the Ai CRM app is installed, an approved "Bot Access" record also counts, so existing
approvals keep working.

A new user is added to Allowed Users with access off, so the admin only has to tick the box.
"""
import frappe

from docvision.telegram_bot.utils.logging import log_exception

PARENT = "Telegram Setting"
CHILD = "Telegram Bot User"
FIELD = "allowed_users"
MAX_PENDING = 100  # strangers waiting for approval; more are refused without a row


def check_bot_access(telegram_id, chat_id=None, user_name=None):
    """Return True if this Telegram user is approved. Records unknown users as pending."""
    if not telegram_id:
        return False
    telegram_id = str(telegram_id)

    try:
        # The Allowed Users table exists once the DocVision update is migrated; until then only Bot Access counts.
        has_table = frappe.db.table_exists(CHILD)
        row = None
        if has_table:
            row = frappe.db.get_value(
                CHILD,
                {"parent": PARENT, "parentfield": FIELD, "telegram_id": telegram_id},
                ["name", "allow_access"],
                as_dict=True,
            )
            if row and row.allow_access:
                return True

        if frappe.db.exists("DocType", "Bot Access") and frappe.db.get_value(
            "Bot Access", {"telegram_id": telegram_id, "allow_access": 1}, "name"
        ):
            return True

        if has_table and not row:
            add_pending_user(telegram_id, user_name)
        return False

    except Exception:
        log_exception("Access Check Error", telegram_id=telegram_id, chat_id=chat_id)
        return False


def add_pending_user(telegram_id, user_name=None):
    """Append a row with access off, without saving Telegram Setting (saving it re-registers the webhook)."""
    try:
        pending = {"parent": PARENT, "parentfield": FIELD, "allow_access": 0}
        if frappe.db.count(CHILD, pending) >= MAX_PENDING:
            return
        idx = (frappe.db.count(CHILD, {"parent": PARENT, "parentfield": FIELD}) or 0) + 1
        doc = frappe.get_doc(
            {
                "doctype": CHILD,
                "parent": PARENT,
                "parenttype": PARENT,
                "parentfield": FIELD,
                "idx": idx,
                "telegram_id": telegram_id,
                "full_name": (user_name or "")[:140],
                "allow_access": 0,
            }
        )
        doc.db_insert()
    except Exception:
        log_exception("Bot Access Creation Error", telegram_id=telegram_id)
