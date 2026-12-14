"""Guards so the CVS option can never go through the stock General Ledger / Accounts Receivable
Download, Send Emails or scheduled-email paths (which would otherwise treat any non-"General Ledger"
report as Accounts Receivable)."""

import frappe
from frappe import _

from cvs_internal_improvements.cvs_internal_improvements.soa_batch.soa_batch import CVS_OPTION, DOCTYPE


def _is_cvs(document_name):
	return frappe.db.get_value(DOCTYPE, document_name, "report") == CVS_OPTION


@frappe.whitelist()
def download_statements(document_name):
	if _is_cvs(document_name):
		frappe.throw(_("Use the 'Generate & Download' button for the CVS Statement of Account."))
	from erpnext.accounts.doctype.process_statement_of_accounts import process_statement_of_accounts as core

	return core.download_statements(document_name)


@frappe.whitelist()
def send_emails(document_name, from_scheduler=False, posting_date=None):
	if _is_cvs(document_name):
		frappe.throw(_("Emailing is not available for the CVS Statement of Account."))
	from erpnext.accounts.doctype.process_statement_of_accounts import process_statement_of_accounts as core

	return core.send_emails(document_name, from_scheduler=from_scheduler, posting_date=posting_date)


def before_validate(doc, method=None):
	"""CVS statements are generated on demand and never emailed/scheduled."""
	if doc.report != CVS_OPTION:
		return
	# The CVS statement has its own layout; a Print Format left over from another report would fail
	# ERPNext's "must match the selected Report" check (Frappe v16).
	if doc.meta.has_field("print_format"):
		doc.print_format = None
	if doc.enable_auto_email:
		doc.enable_auto_email = 0
		frappe.msgprint(_("Auto Email is not available for the CVS Statement of Account and was turned off."))
