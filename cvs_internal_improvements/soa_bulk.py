"""Bulk "Process SOAs": one Statement of Account PDF per customer, saved as a private File.

Entry point is the whitelisted `process_soas` (called by the Customer list button). It validates
permissions, then queues `run_soas` on the long queue. The job runs the *existing* "Statement of
Account" report through frappe.desk.query_report.run (same code path as opening the report), so
figures match the report for the same company / date / customer.

The PDF layout mirrors the report's own print format (report/statement_of_account/
statement_of_account.html, which is a browser-side template and cannot be rendered by a worker):
same title, ageing summary, detail columns and totals, plus one section per project. Its CSS is
read straight from that file so the two stay in sync.
"""

import base64
import os
import re
import traceback

import frappe
from frappe import _
from frappe.utils import flt, fmt_money, formatdate, getdate, now_datetime

REPORT_NAME = "Statement of Account"
ROOT_FOLDER = "Home/Statements of Account"
NOT_SPECIFIED = "(Not Specified)"
RANGE_FIELDS = ["range1", "range2", "range3", "range4", "range5"]
STATUS_TTL = 7 * 24 * 3600

# Same defaults the report's filter bar starts with (statement_of_account.js).
REPORT_DEFAULTS = {
	"ageing_based_on": "Posting Date",
	"range": "30, 60, 90, 120",
	"report_type": "Projectwise",
}


# --------------------------------------------------------------------------------------
# Whitelisted API
# --------------------------------------------------------------------------------------


@frappe.whitelist()
def process_soas(company, as_on_date, customers=None, regenerate=0):
	"""Validate and queue the job. Returns {run_id, folder, mode}."""
	if not company or not as_on_date:
		frappe.throw(_("Company and As-on Date are required."))
	as_on_date = str(getdate(as_on_date))
	customers = _clean_customers(customers)

	_check_permissions(company, customers)

	run_id = frappe.generate_hash(length=10)
	job_id = f"cvs_soa::{company}::{as_on_date}"
	job = frappe.enqueue(
		"cvs_internal_improvements.soa_bulk.run_soas",
		queue="long",
		timeout=7200,
		job_id=job_id,
		deduplicate=True,  # a second click while a run for this company+date is active is refused
		company=company,
		as_on_date=as_on_date,
		customers=customers,
		regenerate=int(frappe.utils.cint(regenerate)),
		run_id=run_id,
	)
	if job is None:
		frappe.throw(
			_("A Statement of Account run for {0} as on {1} is already queued or running.").format(
				frappe.bold(company), frappe.bold(formatdate(as_on_date))
			)
		)

	_set_status(run_id, {"state": "Queued", "percent": 0})
	return {
		"run_id": run_id,
		"folder": folder_name(company, as_on_date),
		"mode": "selected" if customers else "all",
	}


@frappe.whitelist()
def get_run_status(run_id):
	"""Polled by the client as a fallback for realtime events."""
	return frappe.cache().get_value(_status_key(run_id)) or {}


# --------------------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------------------


def _clean_customers(customers):
	customers = frappe.parse_json(customers) if customers else []
	return list(dict.fromkeys(c for c in customers if c))


def _check_permissions(company, customers):
	# Report access (role based) + report permission on its reference doctype.
	from frappe.desk.query_report import get_report_doc

	get_report_doc(REPORT_NAME)
	# Company (incl. user permissions) and the right to create the File records.
	frappe.has_permission("Company", "read", doc=company, throw=True)
	frappe.has_permission("File", "create", throw=True)
	for customer in customers:
		frappe.has_permission("Customer", "read", doc=customer, throw=True)


# --------------------------------------------------------------------------------------
# Background job
# --------------------------------------------------------------------------------------


def run_soas(company, as_on_date, customers=None, regenerate=0, run_id=None):
	"""Runs as the user who clicked the button (frappe.enqueue carries the session user)."""
	user = frappe.session.user
	run_id = run_id or frappe.generate_hash(length=10)
	summary = {
		"state": "Running",
		"company": company,
		"as_on_date": as_on_date,
		"folder": folder_name(company, as_on_date),
		"generated": [],
		"skipped": [],
		"failed": [],
		"percent": 0,
	}
	try:
		parties = _resolve_customers(company, as_on_date, customers)
		total = len(parties)
		folder = ensure_folder(company, as_on_date)
		frappe.db.commit()

		for i, customer in enumerate(parties, 1):
			try:
				outcome, detail = _process_customer(customer, company, as_on_date, folder, regenerate)
				summary["generated" if outcome == "generated" else "skipped"].append(
					{"customer": customer, "reason": detail}
				)
				frappe.db.commit()
			except Exception as e:
				frappe.db.rollback()
				reason = str(e) or e.__class__.__name__
				summary["failed"].append({"customer": customer, "reason": reason})
				frappe.log_error(
					title=f"SOA PDF failed: {customer} ({company}, {as_on_date})",
					message=traceback.format_exc(),
					reference_doctype="Customer",
					reference_name=customer,
				)
				frappe.db.commit()
			summary["percent"] = int(i * 100 / total)
			_set_status(run_id, summary)
			frappe.publish_progress(
				summary["percent"],
				title=_("Processing SOAs"),
				description=_("{0} of {1}: {2}").format(i, total, customer),
			)
		summary["state"] = "Completed"
	except Exception as e:
		frappe.db.rollback()
		summary["state"] = "Failed"
		summary["error"] = str(e) or e.__class__.__name__
		frappe.log_error(title=f"SOA run failed ({company}, {as_on_date})", message=traceback.format_exc())
		frappe.db.commit()

	_set_status(run_id, summary)
	frappe.publish_realtime("cvs_soa_complete", _public_summary(summary), user=user)
	return _public_summary(summary)


def _public_summary(s):
	return {
		"state": s["state"],
		"error": s.get("error"),
		"company": s["company"],
		"as_on_date": s["as_on_date"],
		"folder": s["folder"],
		"generated": len(s["generated"]),
		"skipped": len(s["skipped"]),
		"failed": len(s["failed"]),
		"failures": s["failed"][:50],
		"skipped_detail": s["skipped"][:50],
	}


def _resolve_customers(company, as_on_date, customers):
	"""Selected customers as given; otherwise everyone the report shows a balance for."""
	if customers:
		return customers
	rows, _columns = _run_report(company, as_on_date)
	parties = list(dict.fromkeys(r["party"] for r in rows if r.get("party")))
	if not parties:
		return []
	# Only customers this user may read (honours User Permissions).
	permitted = set(
		frappe.get_list("Customer", filters={"name": ["in", parties]}, pluck="name", limit_page_length=0)
	)
	return [p for p in parties if p in permitted]


def _run_report(company, as_on_date, customer=None):
	filters = dict(REPORT_DEFAULTS, company=company, report_date=as_on_date)
	if customer:
		filters["party"] = [customer]
	from frappe.desk.query_report import run

	res = run(REPORT_NAME, filters, are_default_filters=False)
	rows = [r for r in res["result"] if isinstance(r, dict) and r.get("voucher_no")]
	return rows, res["columns"]


def _process_customer(customer, company, as_on_date, folder, regenerate):
	file_name = _file_name(customer, company, as_on_date)
	existing = frappe.db.get_value(
		"File",
		{"folder": folder, "file_name": file_name, "attached_to_doctype": "Customer", "attached_to_name": customer},
		"name",
	)
	if existing and not frappe.utils.cint(regenerate):
		return "skipped", _("PDF already exists")

	rows, columns = _run_report(company, as_on_date, customer)
	if not rows:
		return "skipped", _("No outstanding balance")

	html = render_statement_html(company, as_on_date, customer, rows, columns)
	from frappe.utils.pdf import get_pdf

	content = get_pdf(html, {"orientation": "Portrait"})

	if existing:  # regenerate: overwrite the same File in place, never a second one
		doc = frappe.get_doc("File", existing)
		doc.save_file(content=content, overwrite=True)
		doc.save(ignore_permissions=True)
		return "generated", file_name
	frappe.get_doc(
		{
			"doctype": "File",
			"file_name": file_name,
			"is_private": 1,
			"folder": folder,
			"attached_to_doctype": "Customer",
			"attached_to_name": customer,
			"content": content,
		}
	).insert(ignore_permissions=True)
	return "generated", file_name


def _file_name(customer, company, as_on_date):
	abbr = frappe.get_cached_value("Company", company, "abbr") or ""
	return _safe(f"SOA_{customer}_{as_on_date}_{abbr}".rstrip("_")) + ".pdf"


def _safe(s):
	return re.sub(r'[\\/:*?"<>|]', "-", str(s))


# --------------------------------------------------------------------------------------
# Folders
# --------------------------------------------------------------------------------------


def folder_name(company, as_on_date):
	return f"{ROOT_FOLDER}/{_safe(company)}/{as_on_date}"


def ensure_folder(company, as_on_date):
	"""Create Home/Statements of Account/<Company>/<date> if missing. Permissions were already
	checked in process_soas, so the folder records are inserted directly (newer Frappe versions
	permission-check frappe.core.api.file.create_new_folder, which fails inside the job)."""
	parent = "Home"
	for part in ["Statements of Account", _safe(company), str(as_on_date)]:
		path = f"{parent}/{part}"
		if not frappe.db.exists("File", path):
			frappe.get_doc(
				{"doctype": "File", "file_name": part, "is_folder": 1, "folder": parent}
			).insert(ignore_permissions=True, ignore_if_duplicate=True)
		parent = path
	return parent


# --------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------


def _fmt_acc(value, currency):
	"""Same as the print format: negatives in brackets."""
	value = flt(value)
	formatted = fmt_money(abs(value), currency=currency)
	return f"({formatted})" if value < 0 else formatted


def build_context(company, as_on_date, customer, rows, columns):
	"""Group the report rows by project and total them exactly like the print format does."""
	currency = rows[0].get("currency") or frappe.get_cached_value("Company", company, "default_currency")
	labels = {c["fieldname"]: c["label"] for c in columns}
	buckets = [labels.get(f, f) for f in RANGE_FIELDS]

	project_buckets = {}
	grand_out = [0.0] * 5
	grand_pdc = [0.0] * 5
	grand_rem = [0.0] * 5
	unallocated_pdc = sum(flt(r.get("future_amount")) for r in rows if r.get("is_unallocated_pdc"))
	has_pdc = any(flt(r.get("future_amount")) for r in rows)

	sections = {}
	for r in rows:
		project = r.get("project") or _(NOT_SPECIFIED)
		project_buckets.setdefault(project, [0.0] * 5)
		sec = sections.setdefault(
			project, {"project": project, "rows": [], "inv": 0.0, "out": 0.0, "pdc": 0.0, "rem": 0.0}
		)
		for i, f in enumerate(RANGE_FIELDS):
			v = flt(r.get(f))
			if v:
				project_buckets[project][i] += v
				grand_out[i] += v
				grand_pdc[i] += flt(r.get("future_amount"))
				grand_rem[i] += flt(r.get("remaining_balance"))
		sec["inv"] += flt(r.get("invoiced"))
		sec["out"] += flt(r.get("outstanding"))
		sec["pdc"] += flt(r.get("future_amount"))
		sec["rem"] += flt(r.get("remaining_balance"))
		sec["rows"].append(
			{
				"date": formatdate(r.get("posting_date")) if r.get("posting_date") else "",
				"age": r.get("age") if r.get("age") is not None else "",
				"voucher_no": r.get("voucher_no") or "",
				"invoiced": _fmt_acc(r.get("invoiced"), currency),
				"outstanding": _fmt_acc(r.get("outstanding"), currency),
				"po_no": r.get("po_no") or "",
				"future_ref": r.get("future_ref") or "",
				"future_amount": _fmt_acc(r.get("future_amount"), currency),
				"remaining": _fmt_acc(r.get("remaining_balance"), currency),
			}
		)

	f = lambda v: _fmt_acc(v, currency)  # noqa: E731
	section_list = []
	for s in sections.values():
		section_list.append(
			{
				"project": s["project"],
				"rows": s["rows"],
				"inv": f(s["inv"]),
				"out": f(s["out"]),
				"pdc": f(s["pdc"]),
				"rem": f(s["rem"]),
			}
		)

	customer_name = rows[0].get("customer_name") or frappe.db.get_value("Customer", customer, "customer_name")
	return {
		"title": f"{_(REPORT_NAME)} {_('as of')} {formatdate(as_on_date)}",
		"customer_name": customer_name or customer,
		"buckets": buckets,
		"summary": [
			{"project": p, "vals": [f(v) for v in b], "total": f(sum(b))} for p, b in project_buckets.items()
		],
		"grand": {
			"vals": [f(v) for v in grand_out],
			"total": f(sum(grand_out)),
			"pdc": f(sum(grand_pdc) + unallocated_pdc),
			"remaining": f(sum(grand_rem) - unallocated_pdc),
		},
		"sections": section_list,
		"grand_rows": {
			"inv": f(sum(flt(r.get("invoiced")) for r in rows)),
			"out": f(sum(flt(r.get("outstanding")) for r in rows)),
			"pdc": f(sum(flt(r.get("future_amount")) for r in rows)),
			"rem": f(sum(flt(r.get("remaining_balance")) for r in rows)),
		},
		"has_pdc": has_pdc,
		"printed_on": formatdate(now_datetime().date()) + " " + now_datetime().strftime("%H:%M"),
	}


def get_letter_head(company):
	"""Company's default Letter Head, else the one flagged as default (same fallback as the report's print dialog)."""
	name = frappe.get_cached_value("Company", company, "default_letter_head") or frappe.db.get_value(
		"Letter Head", {"is_default": 1}, "name"
	)
	if not name:
		return {}
	return frappe.db.get_value("Letter Head", name, ["content", "footer"], as_dict=True) or {}


def _app_file(*parts):
	return os.path.join(frappe.get_app_path("cvs_internal_improvements"), *parts)


def _report_css():
	path = _app_file(
		"cvs_internal_improvements", "report", "statement_of_account", "statement_of_account.html"
	)
	with open(path, encoding="utf-8") as f:
		m = re.search(r"<style>(.*?)</style>", f.read(), re.S)
	return m.group(1) if m else ""


def _print_css():
	"""Frappe's print bundle as a data: URI. A worker can't rely on fetching it over HTTP, and a
	plain <style> of this size makes frappe's PDF option parser (cssutils) take minutes."""
	from frappe.utils.jinja_globals import bundled_asset

	path = os.path.join(frappe.local.sites_path, bundled_asset("print.bundle.css").lstrip("/"))
	with open(path, "rb") as f:
		return "data:text/css;base64," + base64.b64encode(f.read()).decode()


def render_statement_html(company, as_on_date, customer, rows, columns):
	ctx = build_context(company, as_on_date, customer, rows, columns)
	ctx["letter_head"] = get_letter_head(company)
	ctx["report_css"] = _report_css()
	ctx["print_css"] = _print_css()
	with open(_app_file("templates", "soa_pdf.html"), encoding="utf-8") as f:
		return frappe.render_template(f.read(), ctx)


# --------------------------------------------------------------------------------------
# Company-level access to the saved files
# --------------------------------------------------------------------------------------
# A private File is readable by anyone who can read its Customer. Customers are shared across
# companies, so that alone would let a user restricted (User Permission) to Company A open
# Company B's statement. These hooks restrict anything under ROOT_FOLDER/<Company>/ to users
# who may access that Company.


def _company_of_path(path):
	"""Company whose folder `path` (a folder path or a File.folder value) lives under, or None."""
	if not path or not path.startswith(ROOT_FOLDER + "/"):
		return None
	segment = path[len(ROOT_FOLDER) + 1 :].split("/")[0]
	for company in frappe.get_all("Company", pluck="name"):
		if _safe(company) == segment:
			return company
	return "?"  # unknown folder under the root: treat as restricted


def _allowed_companies(user):
	"""None = unrestricted, else the list of companies the user is limited to.

	Read straight from User Permission (applicable to File/All) rather than through
	frappe.permissions helpers, whose location/behaviour differs between Frappe versions."""
	if user == "Administrator":
		return None
	allowed = frappe.get_all(
		"User Permission", filters={"user": user, "allow": "Company"}, pluck="for_value"
	)
	return allowed or None


def file_has_permission(doc, ptype=None, user=None, debug=False):
	"""Controller hook: deny other companies' SOA files, otherwise defer to Frappe's File check.

	Must return a real bool: Frappe v16 treats a falsy return (including None) from a
	has_permission hook as a denial, while v15 treated None as "no opinion". So when this rule
	doesn't deny, it returns Frappe's own File permission result instead of None."""
	from frappe.core.doctype.file.file import has_permission as core_file_permission

	user = user or frappe.session.user
	try:
		company = _company_of_path(doc.folder) or (
			_company_of_path(doc.name) if doc.get("is_folder") else None
		)
		if company:
			allowed = _allowed_companies(user)
			if allowed is not None and company not in allowed:
				return False
	except Exception:
		frappe.log_error(title="SOA file permission hook failed")
	return bool(core_file_permission(doc, ptype=ptype, user=user, debug=debug))


def file_permission_query_conditions(user=None):
	"""Hide other companies' statement folders/files from restricted users in File lists."""
	user = user or frappe.session.user
	allowed = _allowed_companies(user)
	if allowed is None:
		return ""

	def under(col, path, include_self=True):
		prefix = frappe.db.escape(path + "/")
		cond = f"LEFT(`tabFile`.`{col}`, {len(path) + 1}) = {prefix}"
		if include_self:
			cond = f"`tabFile`.`{col}` = {frappe.db.escape(path)} OR {cond}"
		return f"({cond})"

	# `folder` = ROOT itself holds the company folders; a folder record's own path is its `name`
	# (the root folder record itself stays visible so users can navigate in).
	in_root = f"({under('folder', ROOT_FOLDER)} OR {under('name', ROOT_FOLDER, False)})"
	ok = " OR ".join(
		f"({under('folder', f'{ROOT_FOLDER}/{_safe(c)}')} OR {under('name', f'{ROOT_FOLDER}/{_safe(c)}')})"
		for c in allowed
	)
	return f"(NOT {in_root} OR {ok})"


# --------------------------------------------------------------------------------------


def _status_key(run_id):
	return f"cvs_soa_run:{run_id}"


def _set_status(run_id, data):
	if "generated" in data:  # full in-job summary -> counts only
		data = _public_summary(data)
	frappe.cache().set_value(_status_key(run_id), data, expires_in_sec=STATUS_TTL)
