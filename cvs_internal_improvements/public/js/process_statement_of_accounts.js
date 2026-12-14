// Extends ERPNext's "Process Statement Of Accounts" form with the CVS project-wise option.
const CVS_OPTION = "CVS Statement of Account (Projectwise)";
const API = "cvs_internal_improvements.cvs_internal_improvements.soa_batch.soa_batch.";

frappe.ui.form.on("Process Statement Of Accounts", {
	refresh(frm) {
		cvs_soab.setup(frm);
	},
	report(frm) {
		cvs_soab.setup(frm);
	},
});

const cvs_soab = {
	setup(frm) {
		const cvs = frm.doc.report === CVS_OPTION;
		frm.set_df_property("posting_date", "label", cvs ? __("Statement Date") : __("Posting Date"));
		frm.toggle_display("print_format", !cvs);
		if (cvs && frm.doc.print_format) frm.set_value("print_format", "");
		if (!cvs) return;
		// Stock Download / Send Emails would build General Ledger or Accounts Receivable output.
		setTimeout(() => {
			frm.remove_custom_button(__("Send Emails"));
			frm.remove_custom_button(__("Download"));
			if (frm.is_new()) return;
			frm.add_custom_button(__("Generate & Download"), () => cvs_soab.generate(frm));
			frm.add_custom_button(__("Download Saved Statements"), () => cvs_soab.download(frm));
		}, 300);
		frm.dashboard.set_headline(
			__("CVS Statement of Account: one PDF per customer for {0}, grouped by project. Nothing is emailed.", [
				frm.doc.company || "",
			])
		);
	},

	check_ready(frm) {
		if (frm.is_dirty()) {
			frappe.throw(__("Please save before proceeding."));
		}
		if (!(frm.doc.customers || []).some((r) => r.customer)) {
			frappe.throw(__("Please select or fetch customers first. Nothing is processed without a selection."));
		}
	},

	generate(frm) {
		cvs_soab.check_ready(frm);
		const d = new frappe.ui.Dialog({
			title: __("Generate CVS Statements"),
			fields: [
				{
					fieldtype: "HTML",
					options: `<p>${__("Company")}: <b>${frappe.utils.escape_html(frm.doc.company)}</b><br>
						${__("Statement Date")}: <b>${frappe.datetime.str_to_user(frm.doc.posting_date)}</b><br>
						${__("Customers")}: <b>${frm.doc.customers.length}</b> ${__("(one PDF each; existing ones are skipped)")}</p>`,
				},
				{
					fieldtype: "Check",
					fieldname: "regenerate",
					label: __("Regenerate statements that already exist"),
					description: __("Replaces only this company / customer / date file."),
				},
			],
			primary_action_label: __("Generate"),
			primary_action(values) {
				d.hide();
				frappe.call({
					method: API + "start_batch",
					args: { docname: frm.doc.name, regenerate: values.regenerate ? 1 : 0 },
					freeze: true,
					callback(r) {
						if (r.message) {
							frappe.show_alert({ message: __("Generating statements in the background…"), indicator: "blue" });
							cvs_soab.wait(frm, r.message);
						}
					},
				});
			},
		});
		d.show();
	},

	wait(frm, job) {
		const finish = (s) => {
			if (cvs_soab._done === job.run_id) return;
			cvs_soab._done = job.run_id;
			frappe.realtime.off("cvs_soab_complete");
			clearInterval(cvs_soab._poll);
			if (frappe.hide_progress) frappe.hide_progress();
			cvs_soab.summary(frm, s);
		};
		frappe.realtime.on("cvs_soab_complete", finish);
		cvs_soab._poll = setInterval(() => {
			frappe.call({
				method: API + "get_run_status",
				args: { run_id: job.run_id },
				callback(r) {
					const s = r.message || {};
					if (s.state === "Completed" || s.state === "Failed") finish(s);
				},
			});
		}, 4000);
	},

	summary(frm, s) {
		const list = (rows) =>
			rows.length
				? "<ul>" + rows.map((x) => `<li>${frappe.utils.escape_html(x.customer)}: ${frappe.utils.escape_html(x.reason)}</li>`).join("") + "</ul>"
				: "";
		const folder = "/app/file/view/" + encodeURI(s.folder);
		let html = s.state === "Failed" ? `<p class="text-danger">${frappe.utils.escape_html(s.error || "")}</p>` : "";
		html += `<p><b>${s.generated}</b> ${__("generated")}, <b>${s.skipped}</b> ${__("skipped")}, <b>${s.failed}</b> ${__("failed")}</p>`;
		html += list(s.failures || []) + list(s.skipped_detail || []);
		if (s.letter_head) html += `<p class="text-muted">${frappe.utils.escape_html(s.letter_head)}</p>`;
		html += `<p><a href="${folder}" target="_blank">${__("Open saved files folder")}</a></p>`;
		frappe.msgprint({
			title: __("Statements: {0}", [s.state]),
			indicator: s.failed || s.state === "Failed" ? "orange" : "green",
			message: html,
		});
		// Includes statements skipped because they already exist, so repeat runs still return the batch.
		if (s.state !== "Failed") cvs_soab.download(frm);
	},

	// One click: a single statement downloads as a PDF; several download as separate PDFs, one per customer.
	download(frm) {
		cvs_soab.check_ready(frm);
		frappe.call({
			method: API + "list_batch",
			args: { docname: frm.doc.name },
			freeze: true,
			callback(r) {
				const customers = r.message || [];
				if (!customers.length) {
					frappe.msgprint(__("No generated statements found. Generate them first."));
					return;
				}
				if (customers.length > 1) {
					frappe.show_alert({
						message: __("Downloading {0} PDFs. If the browser asks, allow multiple downloads.", [customers.length]),
						indicator: "blue",
					});
				}
				customers.forEach((customer, i) => setTimeout(() => cvs_soab.download_one(frm, customer), i * 800));
			},
		});
	},

	download_one(frm, customer) {
		const url = frappe.urllib.get_full_url(
			"/api/method/" + API + "download_batch?docname=" + encodeURIComponent(frm.doc.name) +
				"&customer=" + encodeURIComponent(customer)
		);
		const iframe = $('<iframe style="display:none"></iframe>').attr("src", url).appendTo("body");
		setTimeout(() => iframe.remove(), 60000);
	},

};
