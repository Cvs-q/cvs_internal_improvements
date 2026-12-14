app_name = "cvs_internal_improvements"
app_title = "CVS Internal Improvements"
app_publisher = "Iftikhar Hussain Syed"
app_description = "CVS internal reports and AI extraction tools for ERPNext"
app_email = "iftikhar.hussain@cvshvac.com"
app_license = "Proprietary"

required_apps = ["erpnext"]

# Top-right search bar + keyboard shortcuts (merged from cvs_search_bar)
app_include_js = "cvs_internal_improvements.bundle.js"
app_include_css = "cvs_internal_improvements.bundle.css"

# Process SOAs: CVS project-wise Statement of Account option (merged from cvs_soa_batch)
doctype_js = {"Process Statement Of Accounts": "public/js/process_statement_of_accounts.js"}
after_install = "cvs_internal_improvements.cvs_internal_improvements.soa_batch.setup.after_install"
after_migrate = "cvs_internal_improvements.cvs_internal_improvements.soa_batch.setup.after_migrate"
doc_events = {
	"Process Statement Of Accounts": {"before_validate": "cvs_internal_improvements.cvs_internal_improvements.soa_batch.overrides.before_validate"}
}
override_whitelisted_methods = {
	"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.download_statements": "cvs_internal_improvements.cvs_internal_improvements.soa_batch.overrides.download_statements",
	"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.send_emails": "cvs_internal_improvements.cvs_internal_improvements.soa_batch.overrides.send_emails",
}
has_permission = {"File": "cvs_internal_improvements.cvs_internal_improvements.soa_batch.soa_batch.file_has_permission"}
permission_query_conditions = {"File": "cvs_internal_improvements.cvs_internal_improvements.soa_batch.soa_batch.file_permission_query_conditions"}
