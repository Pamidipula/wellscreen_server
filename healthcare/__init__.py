__version__ = "15.1.18"

import frappe


def check_app_permission():
	if frappe.session.user == "Administrator":
		return True

	from frappe.utils.user import is_website_user

	if is_website_user():
		return False

	roles = set(frappe.get_roles())
	healthcare_roles = {
		"Healthcare Administrator",
		"Healthcare Super Admin",
		"Physician",
		"Nursing User",
		"Laboratory User",
		"LabTest Approver",
		"Patient",
		"System Manager",
	}
	return bool(roles.intersection(healthcare_roles)) or "Healthcare" in frappe.get_active_domains()

