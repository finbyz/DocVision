app_name = "docvision"
app_title = "Docvision"
app_publisher = "Finbyz"
app_description = "Scan business cards into Leads and Contacts, and turn supplier invoices sent on Telegram into Purchase Receipts"
app_email = "info@finbyz.tech"
app_license = "gpl-3.0"
required_apps = ["frappe/erpnext", "finbyz/finbyzai"]

add_to_apps_screen = [
	{
		"name": "docvision",
		"logo": "/assets/docvision/images/docvision-logo.svg",
		"title": "DocVision",
		"route": "/app/docvision-settings",
	}
]

# the Invoice Bot reads invoices with a hub AI Function (FinByzAI hub)
finbyzai_prompts = ["docvision.invoice_bot.setup.prompts"]
finbyzai_functions = ["docvision.invoice_bot.setup.functions"]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/docvision/css/docvision.css"
# app_include_js = "/assets/docvision/js/docvision.js"

# include js, css files in header of web template
# web_include_css = "/assets/docvision/css/docvision.css"
# web_include_js = "/assets/docvision/js/docvision.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "docvision/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
    "Contact" : "public/js/vision_contact.js",
}
doctype_list_js = {
    "Contact" : "public/js/vision_contact.js",
    "Customer" : "public/js/vision_customer.js",
    "Supplier" : "public/js/vision_supplier.js",
    "Lead" : "public/js/vision_lead.js",
}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "docvision/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "docvision.utils.jinja_methods",
# 	"filters": "docvision.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "docvision.install.before_install"
# after_install = "docvision.setup.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "docvision.uninstall.before_uninstall"
# after_uninstall = "docvision.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "docvision.utils.before_app_install"
# after_app_install = "docvision.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "docvision.utils.before_app_uninstall"
# after_app_uninstall = "docvision.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "docvision.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

scheduler_events = {
	"cron": {
		"*/10 * * * *": ["docvision.invoice_bot.processor.fail_stuck_requests"],
	},
}

# scheduler_events = {
# 	"all": [
# 		"docvision.tasks.all"
# 	],
# 	"daily": [
# 		"docvision.tasks.daily"
# 	],
# 	"hourly": [
# 		"docvision.tasks.hourly"
# 	],
# 	"weekly": [
# 		"docvision.tasks.weekly"
# 	],
# 	"monthly": [
# 		"docvision.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "docvision.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "docvision.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "docvision.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["docvision.utils.before_request"]
# after_request = ["docvision.utils.after_request"]

# Job Events
# ----------
# before_job = ["docvision.utils.before_job"]
# after_job = ["docvision.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"docvision.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }


# Apps screen tile (added Dec 2026, FinByz logo set)
add_to_apps_screen = [
	{
		"name": "docvision",
		"logo": "/assets/docvision/images/docvision-logo.svg",
		"title": "DocVision",
		"route": "/app",
	}
]
