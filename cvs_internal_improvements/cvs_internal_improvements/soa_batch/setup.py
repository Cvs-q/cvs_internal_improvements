"""Idempotent customization of the stock form, applied on install and after every migrate."""

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from cvs_internal_improvements.cvs_internal_improvements.soa_batch.soa_batch import CVS_OPTION, DOCTYPE

STANDARD_OPTIONS = ["General Ledger", "Accounts Receivable"]


def apply_customizations():
	make_property_setter(DOCTYPE, "report", "options", "\n".join(STANDARD_OPTIONS + [CVS_OPTION]), "Text")
	# The cut-off date field (Posting Date) is only shown/mandatory for Accounts Receivable by default.
	cond = f"eval:(doc.report == 'Accounts Receivable' || doc.report == '{CVS_OPTION}');"
	make_property_setter(DOCTYPE, "posting_date", "depends_on", cond, "Data")
	make_property_setter(DOCTYPE, "posting_date", "mandatory_depends_on", cond, "Data")
	frappe.clear_cache(doctype=DOCTYPE)


def after_install():
	apply_customizations()


def after_migrate():
	apply_customizations()
