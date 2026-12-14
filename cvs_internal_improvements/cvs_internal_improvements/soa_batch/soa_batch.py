"""CVS project-wise Statement of Account for ERPNext's "Process Statement Of Accounts" form.

The form's Report field gets a third option (see setup.py). In that mode the form's Company,
Posting Date (shown as "Statement Date") and Customers table drive a background job that runs the
installed "Statement of Account" report through frappe.desk.query_report.run (the same code path as
opening the report) and renders ONE PDF per customer for the chosen company, grouped by project.
Each PDF is saved as a private File attached to the Customer under
Home/Statements of Account/<Company>/<Statement Date>/ and is downloaded as a PDF (one statement)
or a ZIP (several). Nothing here sends email.

Layout: templates/soa_pdf.html mirrors the report's own print format (a browser-side template that a
worker cannot render); its CSS is read from the report's .html file so the two stay in sync.
Dependency: the report "Statement of Account" must be installed (shipped by cvs_internal_improvements
or the older statement_of_account app - whichever the Report record points to is what runs).
"""

import base64
import io
import os
import re
import traceback
import zipfile
from urllib.parse import unquote as requests_unquote

import frappe
from frappe import _
from frappe.utils import flt, fmt_money, formatdate, getdate, now_datetime

CVS_OPTION = "CVS Statement of Account (Projectwise)"
DOCTYPE = "Process Statement Of Accounts"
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
# Whitelisted API (called from the form)
# --------------------------------------------------------------------------------------


def _load_cvs_doc(docname):
	doc = frappe.get_doc(DOCTYPE, docname)
	doc.check_permission("read")
	if doc.report != CVS_OPTION:
		frappe.throw(_("This record is not set to the report {0}.").format(frappe.bold(CVS_OPTION)))
	if not doc.company:
		frappe.throw(_("Please select a Company."))
	if not doc.posting_date:
		frappe.throw(_("Please set the Statement Date."))
	customers = list(dict.fromkeys(r.customer for r in doc.customers if r.customer))
	if not customers:
		frappe.throw(_("Please select or fetch at least one Customer. Nothing is processed without a selection."))
	return doc, customers


def _check_permissions(company, customers, need_create=True):
	from frappe.desk.query_report import get_report_doc

	get_report_doc(REPORT_NAME)  # report role + ref-doctype permission
	frappe.has_permission("Company", "read", doc=company, throw=True)
	if need_create:
		frappe.has_permission("File", "create", throw=True)
	for customer in customers:
		frappe.has_permission("Customer", "read", doc=customer, throw=True)


@frappe.whitelist()
def start_batch(docname, regenerate=0):
	"""Validate and queue the background job. Returns {run_id, folder, count}."""
	doc, customers = _load_cvs_doc(docname)
	company, as_on_date = doc.company, str(getdate(doc.posting_date))
	_check_permissions(company, customers)

	run_id = frappe.generate_hash(length=10)
	job = frappe.enqueue(
		"cvs_internal_improvements.cvs_internal_improvements.soa_batch.soa_batch.run_batch",
		queue="long",
		timeout=7200,
		job_id=f"cvs_soab::{company}::{as_on_date}",
		deduplicate=True,  # repeat clicks while this company+date is running are refused
		docname=docname,
		company=company,
		as_on_date=as_on_date,
		customers=customers,
		regenerate=int(frappe.utils.cint(regenerate)),
		orientation=doc.orientation or "Portrait",
		run_id=run_id,
	)
	if job is None:
		frappe.throw(
			_("A statement run for {0} as on {1} is already queued or running.").format(
				frappe.bold(company), frappe.bold(formatdate(as_on_date))
			)
		)
	_set_status(run_id, {"state": "Queued", "percent": 0})
	return {"run_id": run_id, "folder": folder_name(company, as_on_date), "count": len(customers)}


@frappe.whitelist()
def get_run_status(run_id):
	return frappe.cache().get_value(_status_key(run_id)) or {}


@frappe.whitelist()
def download_batch(docname, customer=None):
	"""One click: a single PDF, or a ZIP of every available statement for the form's customers.
	Existing (skipped) statements are included, so repeating the download returns the full batch."""
	doc, customers = _load_cvs_doc(docname)
	company, as_on_date = doc.company, str(getdate(doc.posting_date))
	_check_permissions(company, customers, need_create=False)
	folder = folder_name(company, as_on_date)

	if customer:
		if customer not in customers:
			frappe.throw(_("Customer {0} is not in this record.").format(frappe.bold(customer)))
		customers = [customer]

	files, missing = [], []
	for customer in customers:
		name = frappe.db.get_value(
			"File",
			{
				"folder": folder,  # one statement per customer per company+date folder
				"attached_to_doctype": "Customer",
				"attached_to_name": customer,
			},
		)
		if not name:
			missing.append(customer)
			continue
		f = frappe.get_doc("File", name)
		f.check_permission("read")  # includes the per-company folder restriction
		files.append(f)
	if not files:
		frappe.throw(_("No generated statements found. Generate them first."))

	if len(files) == 1:
		frappe.local.response.filename = files[0].file_name
		frappe.local.response.filecontent = files[0].get_content()
		frappe.local.response.type = "download"
		return
	buf = io.BytesIO()
	with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
		for f in files:
			z.writestr(f.file_name, f.get_content())
	abbr = frappe.get_cached_value("Company", company, "abbr") or ""
	frappe.local.response.filename = _safe(f"SOA_{abbr}_{as_on_date}.zip")
	frappe.local.response.filecontent = buf.getvalue()
	frappe.local.response.type = "download"


@frappe.whitelist()
def list_batch(docname):
	"""Customers (from the form) that have a saved statement the user may read: used by the form to
	download each statement as its own PDF."""
	doc, customers = _load_cvs_doc(docname)
	company, as_on_date = doc.company, str(getdate(doc.posting_date))
	_check_permissions(company, customers, need_create=False)
	folder = folder_name(company, as_on_date)
	out = []
	for customer in customers:
		name = frappe.db.get_value(
			"File",
			{"folder": folder, "attached_to_doctype": "Customer", "attached_to_name": customer, "is_folder": 0},
		)
		if name and frappe.has_permission("File", "read", doc=name):
			out.append(customer)
	return out


@frappe.whitelist()
def batch_info(docname):
	"""For the form: how many of the selected customers already have a saved statement."""
	doc, customers = _load_cvs_doc(docname)
	company, as_on_date = doc.company, str(getdate(doc.posting_date))
	folder = folder_name(company, as_on_date)
	have = frappe.db.count("File", {"folder": folder, "attached_to_doctype": "Customer", "attached_to_name": ["in", customers]})
	return {"customers": len(customers), "existing": have, "folder": folder}


# --------------------------------------------------------------------------------------
# Background job
# --------------------------------------------------------------------------------------


def run_batch(docname, company, as_on_date, customers, regenerate=0, orientation="Portrait", run_id=None):
	"""Runs as the user who clicked (frappe.enqueue carries the session user). A failing customer is
	logged and the rest continue."""
	user = frappe.session.user
	run_id = run_id or frappe.generate_hash(length=10)
	summary = {
		"state": "Running", "docname": docname, "company": company, "as_on_date": as_on_date,
		"folder": folder_name(company, as_on_date), "generated": [], "skipped": [], "failed": [], "percent": 0,
		"letter_head": letter_head_note(company),
	}
	try:
		total = len(customers)
		folder = ensure_folder(company, as_on_date)
		frappe.db.commit()
		for i, customer in enumerate(customers, 1):
			try:
				outcome, detail = _process_customer(customer, company, as_on_date, folder, regenerate, orientation)
				summary["generated" if outcome == "generated" else "skipped"].append({"customer": customer, "reason": detail})
				frappe.db.commit()
			except Exception as e:
				frappe.db.rollback()
				summary["failed"].append({"customer": customer, "reason": str(e) or e.__class__.__name__})
				frappe.log_error(
					title=f"SOA PDF failed: {customer} ({company}, {as_on_date})",
					message=traceback.format_exc(),
					reference_doctype="Customer",
					reference_name=customer,
				)
				frappe.db.commit()
			summary["percent"] = int(i * 100 / total)
			_set_status(run_id, summary)
			if i < total:  # the stock progress dialog does not close itself at 100%
				frappe.publish_progress(
					summary["percent"], title=_("Processing statements"),
					description=_("{0} of {1}: {2}").format(i, total, customer),
				)
		summary["state"] = "Completed"
	except Exception as e:
		frappe.db.rollback()
		summary["state"] = "Failed"
		summary["error"] = str(e) or e.__class__.__name__
		frappe.log_error(title=f"SOA batch failed ({company}, {as_on_date})", message=traceback.format_exc())
		frappe.db.commit()
	_set_status(run_id, summary)
	frappe.publish_realtime("cvs_soab_complete", _public_summary(summary), user=user)
	return _public_summary(summary)


def _public_summary(s):
	return {
		"state": s["state"], "error": s.get("error"), "docname": s.get("docname"), "company": s["company"],
		"as_on_date": s["as_on_date"], "folder": s["folder"], "percent": s.get("percent", 0), "letter_head": s.get("letter_head"),
		"generated": len(s["generated"]), "skipped": len(s["skipped"]), "failed": len(s["failed"]),
		"failures": s["failed"][:50], "skipped_detail": s["skipped"][:50],
	}


def _run_report(company, as_on_date, customer):
	filters = dict(REPORT_DEFAULTS, company=company, report_date=as_on_date, party=[customer])
	from frappe.desk.query_report import run

	res = run(REPORT_NAME, filters, are_default_filters=False)
	rows = [r for r in res["result"] if isinstance(r, dict) and r.get("voucher_no")]
	return rows, res["columns"]


def _process_customer(customer, company, as_on_date, folder, regenerate, orientation="Portrait"):
	file_name = _file_name(customer, company, as_on_date)
	existing = frappe.db.get_value(
		"File",
		# Looked up by folder + customer, not file name: Frappe appends a hash to the name if a file with
		# the same name is already on disk, so the stored name is not always the one we asked for.
		{"folder": folder, "attached_to_doctype": "Customer", "attached_to_name": customer, "is_folder": 0},
		"name",
	)
	if existing and not frappe.utils.cint(regenerate):
		return "skipped", _("PDF already exists")

	rows, columns = _run_report(company, as_on_date, customer)
	if not rows:
		return "skipped", _("No outstanding balance")

	html = render_statement_html(company, as_on_date, customer, rows, columns)
	from frappe.utils.pdf import get_pdf

	content = get_pdf(html, {"orientation": orientation})
	# "Page x of y" only helps on multi-page statements; a one-page statement matches the report's
	# own print (header, table, footer and nothing else).
	if _page_count(content) == 1:
		content = get_pdf(
			render_statement_html(company, as_on_date, customer, rows, columns, page_numbers=False),
			{"orientation": orientation},
		)
	if existing:  # regenerate: overwrite only this company/customer/date file, in place
		doc = frappe.get_doc("File", existing)
		doc.save_file(content=content, overwrite=True)
		doc.save(ignore_permissions=True)
		return "generated", file_name
	_drop_orphan_disk_file(file_name)
	frappe.get_doc(
		{
			"doctype": "File", "file_name": file_name, "is_private": 1, "folder": folder,
			"attached_to_doctype": "Customer", "attached_to_name": customer, "content": content,
		}
	).insert(ignore_permissions=True)
	return "generated", file_name


def _page_count(pdf_bytes):
	try:
		from pypdf import PdfReader

		return len(PdfReader(io.BytesIO(pdf_bytes)).pages)
	except Exception:
		return 0


def _drop_orphan_disk_file(file_name):
	"""A statement PDF left on disk without a File record (record deleted, or an earlier run rolled
	back) would make Frappe append a hash to the new file's name. Remove such an orphan first."""
	path = frappe.get_site_path("private", "files", file_name)
	if os.path.exists(path) and not frappe.db.exists("File", {"file_url": f"/private/files/{file_name}"}):
		os.remove(path)


def _file_name(customer, company, as_on_date):
	abbr = frappe.get_cached_value("Company", company, "abbr") or ""
	return _safe(f"SOA_{abbr}_{customer}_{as_on_date}") + ".pdf"


def _safe(s):
	return re.sub(r'[\\/:*?"<>|]', "-", str(s))


def folder_name(company, as_on_date):
	return f"{ROOT_FOLDER}/{_safe(company)}/{as_on_date}"


def ensure_folder(company, as_on_date):
	"""Create Home/Statements of Account/<Company>/<date>. Permissions were checked in start_batch, so
	folder records are inserted directly (Frappe v16 permission-checks create_new_folder in the job)."""
	parent = "Home"
	for part in ["Statements of Account", _safe(company), str(as_on_date)]:
		path = f"{parent}/{part}"
		if not frappe.db.exists("File", path):
			frappe.get_doc({"doctype": "File", "file_name": part, "is_folder": 1, "folder": parent}).insert(
				ignore_permissions=True, ignore_if_duplicate=True
			)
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
	detail_rows = []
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
		detail_rows.append(
			{
				"project": r.get("project") or "",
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
		"detail_rows": detail_rows,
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
	lh = frappe.db.get_value("Letter Head", name, ["content", "footer"], as_dict=True) or {}
	lh["name"] = name
	return lh


def _inline_images(html):
	"""Embed the letterhead's images as data: URIs read straight from disk. The PDF is built in a
	background job, where relative /files/... URLs may not resolve over the network (the browser-posted
	manual print has the site's base URL; a worker may not), which left empty boxes in place of the logo."""
	if not html:
		return html

	def repl(m):
		src = m.group(2)
		path = re.sub(r"^https?://[^/]+", "", src).split("?")[0]
		path = requests_unquote(path)
		if path.startswith("/private/files/"):
			fp = frappe.get_site_path("private", "files", path[len("/private/files/"):])
		elif path.startswith("/files/"):
			fp = frappe.get_site_path("public", "files", path[len("/files/"):])
		else:
			return m.group(0)
		try:
			with open(fp, "rb") as f:
				data = base64.b64encode(f.read()).decode()
		except OSError:
			return m.group(0)
		import mimetypes

		mime = mimetypes.guess_type(fp)[0] or "image/png"
		return f"{m.group(1)}data:{mime};base64,{data}"

	return re.sub(r"""(<img[^>]*?\ssrc=["'])([^"']+)""", repl, html, flags=re.I)


def letter_head_note(company):
	"""Human-readable note on which Letter Head the PDFs will use (shown in the run summary)."""
	lh = get_letter_head(company)
	if not lh:
		return _("No Letter Head found for {0} (set the Company's default Letter Head or mark one as default): PDFs have no header/footer.").format(company)
	missing = [x for x, v in (("header", lh.get("content")), ("footer", lh.get("footer"))) if not v]
	if missing:
		return _("Letter Head {0} has no {1} content.").format(lh["name"], " / ".join(missing))
	return _("Letter Head used: {0}").format(lh["name"])


def _app_file(*parts):
	return os.path.join(os.path.dirname(__file__), *parts)


def _report_css():
	# The report lives in whichever app currently ships it
	html = None
	for app, mod in (("cvs_internal_improvements", "cvs_internal_improvements"), ("statement_of_account", "statement_of_account")):
		try:
			path = os.path.join(
				frappe.get_app_path(app), mod, "report", "statement_of_account", "statement_of_account.html"
			)
		except Exception:
			continue
		if os.path.exists(path):
			html = open(path, encoding="utf-8").read()
			break
	m = re.search(r"<style>(.*?)</style>", html or "", re.S)
	return m.group(1) if m else ""


def _print_css():
	"""Frappe's print bundle as a data: URI. A worker can't rely on fetching it over HTTP, and a
	plain <style> of this size makes frappe's PDF option parser (cssutils) take minutes."""
	from frappe.utils.jinja_globals import bundled_asset

	path = os.path.join(frappe.local.sites_path, bundled_asset("print.bundle.css").lstrip("/"))
	with open(path, "rb") as f:
		return "data:text/css;base64," + base64.b64encode(f.read()).decode()


def render_statement_html(company, as_on_date, customer, rows, columns, page_numbers=True):
	ctx = build_context(company, as_on_date, customer, rows, columns)
	ctx["page_numbers"] = page_numbers
	lh = get_letter_head(company)
	ctx["letter_head"] = {**lh, "content": _inline_images(lh.get("content")), "footer": _inline_images(lh.get("footer"))}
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
	if isinstance(data.get("generated"), list):  # full in-job summary -> counts only
		data = _public_summary(data)
	frappe.cache().set_value(_status_key(run_id), data, expires_in_sec=STATUS_TTL)
