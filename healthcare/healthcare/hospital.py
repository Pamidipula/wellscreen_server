# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import cint

SUPER_ADMIN_ROLES = ("System Manager", "Healthcare Super Admin")
STAFF_ROLES = (
	"Physician",
	"Nursing User",
	"Laboratory User",
	"LabTest Approver",
	"Healthcare Administrator",
	"System Manager",
)


def is_hospital_super_admin(user=None):
	user = user or frappe.session.user
	if user == "Administrator":
		return True
	roles = set(frappe.get_roles(user))
	return bool(roles.intersection(SUPER_ADMIN_ROLES))


def is_patient_only_user(user=None):
	user = user or frappe.session.user
	roles = set(frappe.get_roles(user))
	return "Patient" in roles and not roles.intersection(STAFF_ROLES)


def get_user_hospitals(user=None):
	"""Companies (hospitals) a user is allowed to access."""
	user = user or frappe.session.user
	if is_hospital_super_admin(user):
		return frappe.get_all("Company", pluck="name")

	hospitals = frappe.get_all(
		"User Permission",
		filters={"user": user, "allow": "Company"},
		pluck="for_value",
	)
	if hospitals:
		return hospitals

	default_company = frappe.defaults.get_user_default("Company", user)
	return [default_company] if default_company else []


def get_own_patient(user=None):
	user = user or frappe.session.user
	return frappe.db.get_value("Patient", {"user_id": user}, "name") or frappe.db.get_value(
		"Patient", {"email": user}, "name"
	)


def ensure_patient_user_permission(user, patient_name):
	"""Restrict a patient login to their own Patient record and linked docs."""
	if not user or not patient_name or user in ("Guest", "Administrator"):
		return
	exists = frappe.db.exists(
		"User Permission",
		{"user": user, "allow": "Patient", "for_value": patient_name},
	)
	if exists:
		return
	perm = frappe.new_doc("User Permission")
	perm.user = user
	perm.allow = "Patient"
	perm.for_value = patient_name
	perm.apply_to_all_doctypes = 1
	perm.insert(ignore_permissions=True)


def get_patient_link_query_conditions(doctype, user=None):
	user = user or frappe.session.user
	if is_hospital_super_admin(user) or not is_patient_only_user(user):
		return ""
	own = get_own_patient(user)
	if not own:
		return "1=0"
	return f"`tab{doctype}`.patient = {frappe.db.escape(own)}"


def get_company_permission_query_conditions(doctype, user=None):
	user = user or frappe.session.user
	if is_hospital_super_admin(user):
		return ""

	if is_patient_only_user(user):
		own = get_own_patient(user)
		if not own:
			return "1=0"
		if doctype == "Patient":
			return f"(`tabPatient`.name = {frappe.db.escape(own)} or `tabPatient`.user_id = {frappe.db.escape(user)})"
		if doctype == "User":
			return f"`tabUser`.name = {frappe.db.escape(user)}"
		if doctype == "File":
			return (
				f"(`tabFile`.attached_to_name = {frappe.db.escape(own)}"
				f" or `tabFile`.owner = {frappe.db.escape(user)})"
			)
		meta = frappe.get_meta(doctype)
		if meta.has_field("patient"):
			return f"`tab{doctype}`.patient = {frappe.db.escape(own)}"
		return ""

	hospitals = get_user_hospitals(user)
	if not hospitals:
		return "1=0"

	escaped = ", ".join(frappe.db.escape(name) for name in hospitals)
	return f"`tab{doctype}`.company in ({escaped})"


def has_company_permission(doc, ptype=None, user=None, debug=False):
	user = user or frappe.session.user
	if is_hospital_super_admin(user):
		return True

	if is_patient_only_user(user):
		if not doc:
			return True
		if doc.doctype == "Patient":
			return doc.get("user_id") == user or doc.get("email") == user
		patient = doc.get("patient")
		if patient:
			owner = frappe.db.get_value("Patient", patient, ["user_id", "email"], as_dict=True) or {}
			return owner.get("user_id") == user or owner.get("email") == user
		return True

	hospitals = get_user_hospitals(user)
	company = doc.get("company") if doc else None
	if not company:
		# List view / new document: do not block. Query conditions still filter rows.
		return True
	if not hospitals:
		return False
	return company in hospitals


def get_permission_query_conditions_for_patient(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Patient", user)


def get_permission_query_conditions_for_practitioner(user, doctype=None, **kwargs):
	if is_patient_only_user(user):
		return ""
	return get_company_permission_query_conditions("Healthcare Practitioner", user)


def get_permission_query_conditions_for_medical_record(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Patient Medical Record", user)


def get_permission_query_conditions_for_appointment(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Patient Appointment", user)


def get_permission_query_conditions_for_vital_signs(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Vital Signs", user)


def get_permission_query_conditions_for_encounter(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Patient Encounter", user)


def get_permission_query_conditions_for_lab_test(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Lab Test", user)


def get_permission_query_conditions_for_pharmacy_order(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("Wellscreen Pharmacy Order", user)


def get_permission_query_conditions_for_cgm(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions(doctype, user)


def get_permission_query_conditions_for_file(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("File", user)


def get_permission_query_conditions_for_user(user, doctype=None, **kwargs):
	return get_company_permission_query_conditions("User", user)


def ensure_super_admin_role():
	if frappe.db.exists("Role", "Healthcare Super Admin"):
		return
	role = frappe.new_doc("Role")
	role.role_name = "Healthcare Super Admin"
	role.desk_access = 1
	role.is_custom = 0
	role.save(ignore_permissions=True)


@frappe.whitelist()
def create_hospital(hospital_name, abbr, country=None, default_currency=None):
	"""Create a hospital as a Company. Super admin can see all hospitals."""
	frappe.only_for(list(SUPER_ADMIN_ROLES))
	ensure_super_admin_role()

	if frappe.db.exists("Company", hospital_name):
		frappe.throw(_("Hospital {0} already exists").format(hospital_name))

	company = frappe.new_doc("Company")
	company.company_name = hospital_name
	company.abbr = abbr
	company.country = country or frappe.db.get_single_value("System Settings", "country") or "India"
	company.default_currency = default_currency or frappe.db.get_single_value(
		"Global Defaults", "default_currency"
	) or "INR"
	company.insert(ignore_permissions=True)
	return company.name


@frappe.whitelist()
def assign_user_to_hospital(user, hospital, is_hospital_admin=0):
	"""Restrict a user to one hospital. Super admin users are not restricted."""
	frappe.only_for(list(SUPER_ADMIN_ROLES))
	ensure_super_admin_role()

	if not frappe.db.exists("User", user):
		frappe.throw(_("User {0} does not exist").format(user))
	if not frappe.db.exists("Company", hospital):
		frappe.throw(_("Hospital {0} does not exist").format(hospital))

	if is_hospital_super_admin(user):
		frappe.throw(
			_("User {0} is a Super Admin and can already see all hospitals").format(user)
		)

	existing = frappe.get_all(
		"User Permission",
		filters={"user": user, "allow": "Company", "for_value": hospital},
		pluck="name",
	)
	if not existing:
		perm = frappe.new_doc("User Permission")
		perm.user = user
		perm.allow = "Company"
		perm.for_value = hospital
		perm.apply_to_all_doctypes = 1
		perm.insert(ignore_permissions=True)

	frappe.defaults.set_user_default("company", hospital, user)

	if cint(is_hospital_admin):
		user_doc = frappe.get_doc("User", user)
		needed_roles = (
			"Healthcare Administrator",
			"Physician",
			"Nursing User",
			"Laboratory User",
		)
		existing = {row.role for row in user_doc.roles}
		changed = False
		for role in needed_roles:
			if role not in existing:
				user_doc.append("roles", {"role": role})
				changed = True
		if changed:
			user_doc.save(ignore_permissions=True)

	return {"user": user, "hospital": hospital}


@frappe.whitelist()
def list_hospitals():
	"""Super admin sees all hospitals; hospital users see only assigned ones."""
	hospitals = get_user_hospitals()
	return frappe.get_all(
		"Company",
		filters={"name": ["in", hospitals]} if hospitals else {"name": ["in", []]},
		fields=["name", "abbr", "country", "default_currency"],
		order_by="name",
	)
