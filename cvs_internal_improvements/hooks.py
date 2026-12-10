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

# Customer list "Process SOAs" button (bulk Statement of Account PDFs, see soa_bulk.py)
doctype_list_js = {"Customer": "public/js/customer_list.js"}

# Saved SOA PDFs sit under Home/Statements of Account/<Company>/ and follow Company access
has_permission = {"File": "cvs_internal_improvements.soa_bulk.file_has_permission"}
permission_query_conditions = {"File": "cvs_internal_improvements.soa_bulk.file_permission_query_conditions"}
