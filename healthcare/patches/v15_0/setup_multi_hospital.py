import frappe

from healthcare.healthcare.hospital import ensure_super_admin_role


def execute():
	ensure_super_admin_role()

	default_company = frappe.defaults.get_global_default("company") or frappe.db.get_single_value(
		"Global Defaults", "default_company"
	)
	if not default_company:
		default_company = frappe.db.get_value("Company", {})

	if not default_company:
		return

	if frappe.db.has_column("Patient", "company"):
		frappe.db.sql(
			"""
			UPDATE `tabPatient`
			SET company = %s
			WHERE IFNULL(company, '') = ''
			""",
			default_company,
		)

	if frappe.db.has_column("Healthcare Practitioner", "company"):
		frappe.db.sql(
			"""
			UPDATE `tabHealthcare Practitioner`
			SET company = %s
			WHERE IFNULL(company, '') = ''
			""",
			default_company,
		)

	if frappe.db.has_column("Patient Medical Record", "company"):
		frappe.db.sql(
			"""
			UPDATE `tabPatient Medical Record`
			SET company = %s
			WHERE IFNULL(company, '') = ''
			""",
			default_company,
		)
