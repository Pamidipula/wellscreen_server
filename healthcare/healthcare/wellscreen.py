# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

"""Wellscreen Wellness APIs — patient-centric workflow on Frappe Healthcare."""

import json

import frappe
from frappe.utils import cint, getdate, now_datetime, nowdate, get_time, strip_html
from frappe.utils.password import update_password, check_password

from healthcare.healthcare.api import (
	_as_dict,
	_as_list,
	_default_company,
	_insert_snapshot_vitals,
	_insert_typed_reading,
	_map_sex,
	_register_patient,
)


def ensure_patient_frontend_permissions():
	"""Allow Patient role to load desk/frontend (Page) and own healthcare docs."""
	from frappe.permissions import add_permission, update_permission_property

	read_doctypes = [
		"Page",
		"Workspace",
		"Workspace Sidebar Item",
		"Module Def",
		"Navbar Settings",
		"Gender",
		"Company",
		"Appointment Type",
		"Healthcare Practitioner",
		"Patient Encounter",
		"Lab Test",
		"Wellscreen Pharmacy Order",
		"CGM Connection",
		"CGM Reading",
		"CGM Device",
		"CGM Health Event",
		"CGM Alert",
		"File",
		"User",
		"Report",
	]
	read_write = ["Patient", "Patient Appointment", "Vital Signs"]

	for dt in read_doctypes:
		if not frappe.db.exists("DocType", dt):
			continue
		add_permission(dt, "Patient", 0)
		update_permission_property(dt, "Patient", 0, "read", 1, validate=False)
		update_permission_property(dt, "Patient", 0, "select", 1, validate=False)

	for dt in read_write:
		if not frappe.db.exists("DocType", dt):
			continue
		add_permission(dt, "Patient", 0)
		for ptype in ("read", "select", "write", "create", "print", "email"):
			update_permission_property(dt, "Patient", 0, ptype, 1, validate=False)


def _json(value):
	return _as_dict(value)


def _require(*pairs):
	for key, val in pairs:
		if val in (None, ""):
			frappe.throw(f"{key} is required")


def _patient_from_user(user=None):
	user = user or frappe.session.user
	if user in ("Guest", "Administrator"):
		return frappe.db.get_value("Patient", {"user_id": user}, "name")
	return frappe.db.get_value("Patient", {"user_id": user}, "name") or frappe.db.get_value(
		"Patient", {"email": user}, "name"
	)


def _require_clinician(allow_nursing=False, allow_lab=False):
	"""Patients can read their chart. Only a practitioner can change it."""
	from healthcare.healthcare.hospital import is_hospital_super_admin, is_patient_only_user

	user = frappe.session.user
	if user in ("Guest", None, ""):
		frappe.throw("Sign in required", frappe.AuthenticationError)
	if is_patient_only_user(user):
		frappe.throw(
			"Patients can view records but cannot create or change them",
			frappe.PermissionError,
		)
	if is_hospital_super_admin(user):
		return frappe.db.get_value("Healthcare Practitioner", {"user_id": user}, "name")
	roles = set(frappe.get_roles(user))
	practitioner = frappe.db.get_value(
		"Healthcare Practitioner", {"user_id": user, "status": "Active"}, "name"
	)
	allowed = {"Physician"}
	if allow_nursing:
		allowed.add("Nursing User")
	if allow_lab:
		allowed.update({"Laboratory User", "LabTest Approver"})
	if not practitioner and not roles.intersection(allowed):
		frappe.throw(
			"Only a practitioner can create or change this medical record",
			frappe.PermissionError,
		)
	return practitioner


def _assert_doctor_patient(patient, practitioner, appointment=None):
	"""The visit, when given, must belong to this patient and this practitioner."""
	patient = _restrict_patient_arg(patient)
	if not practitioner:
		if appointment and frappe.db.get_value("Patient Appointment", appointment, "patient") not in (
			patient,
			None,
		):
			owner = frappe.db.get_value("Patient Appointment", appointment, "patient")
			if owner and owner != patient:
				frappe.throw("Appointment does not belong to this patient")
		return patient
	if appointment:
		row = frappe.db.get_value(
			"Patient Appointment", appointment, ["patient", "practitioner"], as_dict=True
		)
		if not row:
			frappe.throw("Appointment not found")
		if row.patient != patient:
			frappe.throw("Appointment does not belong to this patient")
		if row.practitioner and row.practitioner != practitioner:
			frappe.throw(
				"This appointment belongs to another practitioner",
				frappe.PermissionError,
			)
		return patient
	if not frappe.db.exists(
		"Patient Appointment", {"patient": patient, "practitioner": practitioner}
	):
		frappe.throw(
			"No appointment links this patient to you",
			frappe.PermissionError,
		)
	return patient


def _restrict_patient_arg(patient=None):
	from healthcare.healthcare.hospital import is_patient_only_user

	own = _patient_from_user()
	if not is_patient_only_user():
		if patient and not frappe.db.exists("Patient", patient):
			return frappe.db.get_value("Patient", {"uid": patient}, "name") or patient
		return patient or own
	if not own:
		frappe.throw("No patient record is linked to this login")
	if not patient:
		return own
	resolved = patient
	if not frappe.db.exists("Patient", patient):
		resolved = frappe.db.get_value("Patient", {"uid": patient}, "name") or patient
	if resolved != own:
		frappe.throw("Not permitted to access another patient's records")
	return own


def _map_appt_status(status):
	return {
		"Open": "Requested",
		"Scheduled": "Requested",
		"Confirmed": "Confirmed",
		"Checked In": "Checked-in",
		"Checked Out": "Completed",
		"Closed": "Completed",
		"Cancelled": "Cancelled",
		"No Show": "No Show",
	}.get(status, status)


# Domain for JitsiMeetExternalAPI. No scheme. Script: https://zyta.net:8443/external_api.js
VIDEO_HOST = "zyta.net:8443"
_VIDEO_CLOSED = {"Cancelled", "Closed", "Checked Out", "No Show"}


def ensure_telemedicine_fields():
	"""Clinic or video on the appointment. The room token is permlevel 1 so the patient role cannot read it from the document API."""
	if frappe.db.exists("Custom Field", "Patient Appointment-visit_mode") and frappe.db.exists(
		"Custom Field", "Patient Appointment-video_room"
	):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

	create_custom_fields(
		{
			"Patient Appointment": [
				{
					"fieldname": "visit_mode",
					"label": "Visit Mode",
					"fieldtype": "Select",
					"options": "Clinic\nVideo",
					"insert_after": "appointment_type",
					"default": "Clinic",
					"in_list_view": 1,
				},
				{
					"fieldname": "video_room",
					"label": "Video Room",
					"fieldtype": "Data",
					"insert_after": "visit_mode",
					"read_only": 1,
					"hidden": 1,
					"permlevel": 1,
					"no_copy": 1,
				},
			]
		}
	)
	frappe.clear_cache(doctype="Patient Appointment")


def _new_video_room():
	import secrets

	return "Wellscreen-" + secrets.token_urlsafe(16)


def _service_unit_root(company):
	"""Group node for a hospital. Created once per company."""
	root = frappe.db.sql(
		"""select name from `tabHealthcare Service Unit`
		where company=%s and is_group=1
		and ifnull(parent_healthcare_service_unit, '')=''
		order by creation asc limit 1""",
		company,
	)
	if root:
		return root[0][0]
	from healthcare.healthcare.utils import create_healthcare_service_unit_tree_root

	create_healthcare_service_unit_tree_root(frappe.get_doc("Company", company))
	root = frappe.db.sql(
		"""select name from `tabHealthcare Service Unit`
		where company=%s and is_group=1
		and ifnull(parent_healthcare_service_unit, '')=''
		order by creation asc limit 1""",
		company,
	)
	return root[0][0] if root else None


def _create_clinic_service_unit(company):
	"""Consultation room that can take clinic-visit appointments."""
	if not frappe.db.exists("Healthcare Service Unit Type", "Consultation"):
		unit_type = frappe.new_doc("Healthcare Service Unit Type")
		unit_type.service_unit_type = "Consultation"
		unit_type.allow_appointments = 1
		unit_type.inpatient_occupancy = 0
		unit_type.overlap_appointments = 0
		unit_type.insert(ignore_permissions=True)
	root = _service_unit_root(company)
	room = frappe.new_doc("Healthcare Service Unit")
	room.healthcare_service_unit_name = "Clinic Consultation"
	room.company = company
	room.is_group = 0
	room.service_unit_type = "Consultation"
	room.parent_healthcare_service_unit = root
	room.insert(ignore_permissions=True)
	return room.name


def appointment_service_unit(company=None, practitioner=None):
	"""Room for this visit: the practitioner's room, else the hospital's consultation room."""
	if practitioner:
		rows = frappe.get_all(
			"Practitioner Service Unit Schedule",
			filters={"parent": practitioner, "parenttype": "Healthcare Practitioner"},
			fields=["service_unit"],
			ignore_permissions=True,
		)
		for row in rows:
			unit = row.service_unit
			if not unit or not frappe.db.exists("Healthcare Service Unit", unit):
				continue
			unit_company = frappe.db.get_value("Healthcare Service Unit", unit, "company")
			if company and unit_company and unit_company != company:
				continue
			allowed = frappe.db.get_value("Healthcare Service Unit", unit, "allow_appointments")
			if allowed:
				return unit
	if not company:
		return None
	unit = frappe.db.get_value(
		"Healthcare Service Unit",
		{"company": company, "is_group": 0, "allow_appointments": 1},
		"name",
	)
	if unit:
		return unit
	return _create_clinic_service_unit(company)


def repair_clinic_service_units():
	"""Give every hospital a root and a consultation room, under that hospital."""
	for company in frappe.get_all("Company", pluck="name"):
		root = _service_unit_root(company)
		rooms = frappe.get_all(
			"Healthcare Service Unit",
			filters={"company": company, "is_group": 0, "allow_appointments": 1},
			fields=["name", "parent_healthcare_service_unit"],
			ignore_permissions=True,
		)
		if not rooms:
			_create_clinic_service_unit(company)
			continue
		for room in rooms:
			parent = room.parent_healthcare_service_unit
			parent_company = (
				frappe.db.get_value("Healthcare Service Unit", parent, "company") if parent else None
			)
			if root and parent != root and parent_company != company:
				frappe.db.set_value(
					"Healthcare Service Unit",
					room.name,
					"parent_healthcare_service_unit",
					root,
					update_modified=False,
				)
	from frappe.utils.nestedset import rebuild_tree

	rebuild_tree("Healthcare Service Unit")
	frappe.db.commit()


def apply_visit_mode(doc, method=None):
	"""Normalize Clinic or Video, and fill the consultation room clinic visits require."""
	if not doc.meta.has_field("visit_mode"):
		ensure_telemedicine_fields()
		doc.meta = frappe.get_meta("Patient Appointment")
	if doc.meta.has_field("visit_mode"):
		mode = (doc.get("visit_mode") or "Clinic").strip()
		if mode not in ("Clinic", "Video"):
			mode = "Clinic"
		doc.visit_mode = mode
	if not doc.get("company") and doc.get("patient"):
		doc.company = frappe.db.get_value("Patient", doc.patient, "company")
	if doc.meta.has_field("service_unit") and not doc.get("service_unit"):
		unit = appointment_service_unit(doc.get("company"), doc.get("practitioner"))
		if unit:
			doc.service_unit = unit


def assign_video_room(doc, method=None):
	"""Persist a private room after save so permlevel does not block clinic staff."""
	if not doc.meta.has_field("video_room"):
		ensure_telemedicine_fields()
		doc.meta = frappe.get_meta("Patient Appointment")
	if not doc.meta.has_field("video_room") or not doc.name:
		return
	mode = (doc.get("visit_mode") or "Clinic").strip()
	current = frappe.db.get_value("Patient Appointment", doc.name, "video_room") or ""
	if mode == "Video" and not current:
		room = _new_video_room()
		frappe.db.set_value("Patient Appointment", doc.name, "video_room", room, update_modified=False)
		doc.video_room = room
	elif mode != "Video" and current:
		frappe.db.set_value("Patient Appointment", doc.name, "video_room", "", update_modified=False)
		doc.video_room = ""


def _submitted_visits(names):
	if not names:
		return set()
	return set(
		frappe.get_all(
			"Patient Encounter",
			filters={"appointment": ["in", names], "docstatus": 1},
			pluck="appointment",
		)
	)


def _keep_video_open(appointment):
	"""An encounter save marks the visit Closed. Keep it Checked In until the encounter is submitted."""
	if not appointment:
		return
	if frappe.db.exists("Patient Encounter", {"appointment": appointment, "docstatus": 1}):
		return
	frappe.db.set_value("Patient Appointment", appointment, "status", "Checked In", update_modified=False)


def _fill_video(rows):
	names = [row.get("name") for row in rows if row.get("name")]
	rooms = {}
	if names and frappe.db.has_column("Patient Appointment", "video_room"):
		for item in frappe.db.sql(
			"""select name, ifnull(visit_mode, 'Clinic') as visit_mode, video_room
			from `tabPatient Appointment` where name in %s""",
			(tuple(names),),
			as_dict=True,
		):
			rooms[item.name] = item
	finished = _submitted_visits(names)
	for row in rows:
		extra = rooms.get(row.get("name")) or {}
		mode = extra.get("visit_mode") or row.get("visit_mode") or "Clinic"
		room = extra.get("video_room") or ""
		open_call = (
			mode == "Video"
			and bool(room)
			and row.get("status") not in _VIDEO_CLOSED
			and row.get("name") not in finished
		)
		row["visit_mode"] = mode
		row["video_open"] = 1 if open_call else 0
		row["video_room"] = room if open_call else None
		row["video_host"] = VIDEO_HOST if open_call else None
	return rows


def _appointment_for_view(appointment, patient=None):
	if not appointment:
		return None
	ensure_telemedicine_fields()
	appt = frappe.get_doc("Patient Appointment", appointment)
	_restrict_patient_arg(appt.patient)
	if patient and appt.patient != patient:
		frappe.throw("Appointment does not belong to this patient")
	payload = appt.as_dict()
	_fill_video([payload])
	return payload


# ---------------------------------------------------------------------------
# Patient: register / profile
# ---------------------------------------------------------------------------


@frappe.whitelist(allow_guest=True)
def register_patient(patient=None, password=None, **kwargs):
	"""Self-registration from the Wellscreen mobile app."""
	data = _json(patient) or kwargs
	_require(("name or first_name", data.get("name") or data.get("first_name")))
	if not data.get("email") and not data.get("mobile"):
		frappe.throw("email or mobile is required")

	if not data.get("name") and data.get("first_name"):
		data["name"] = " ".join(
			p for p in [data.get("first_name"), data.get("last_name")] if p
		).strip()

	login_id = (data.get("email") or data.get("mobile") or "").strip()
	if data.get("email"):
		data["email"] = data["email"].strip()
	# A staff login must not be turned into a patient or given a new password.
	if login_id and frappe.db.exists("User", login_id):
		patient_for_user = frappe.db.get_value("Patient", {"user_id": login_id}, "name")
		patient_for_email = (
			frappe.db.get_value("Patient", {"email": data.get("email")}, "name")
			if data.get("email")
			else None
		)
		if not patient_for_user and not patient_for_email:
			frappe.throw("An account already exists for this email. Sign in instead.")
		if patient_for_user and patient_for_email and patient_for_user != patient_for_email:
			frappe.throw("An account already exists for this email. Sign in instead.")

	ensure_patient_frontend_permissions()
	reg = _register_patient(data)
	patient_name = reg["patient"]

	if login_id and password:
		linked = frappe.db.get_value("Patient", patient_name, "user_id")
		if frappe.db.exists("User", login_id):
			user = frappe.get_doc("User", login_id)
			if not linked or linked != user.name:
				frappe.throw("An account already exists for this email. Sign in instead.")
		else:
			parts = data["name"].split(" ", 1)
			user = frappe.new_doc("User")
			user.email = login_id if "@" in str(login_id) else f"{login_id}@wellscreen.local"
			user.first_name = parts[0]
			if len(parts) > 1:
				user.last_name = parts[1]
			# System User matches the patient logins this app already uses.
			user.user_type = "System User"
			user.send_welcome_email = 0
			user.enabled = 1
			gender = _map_sex(data.get("sex"))
			if frappe.db.exists("Gender", gender):
				user.gender = gender
			if data.get("mobile"):
				user.mobile_no = data.get("mobile")
			user.flags.no_welcome_mail = True
			user.insert(ignore_permissions=True)
			user.add_roles("Patient")
			update_password(user.name, password)
			company = frappe.db.get_value("Patient", patient_name, "company")
			if company:
				frappe.defaults.set_user_default("Company", company, user.name)
		if not linked:
			frappe.db.set_value("Patient", patient_name, "user_id", user.name)
			frappe.db.set_value("Patient", patient_name, "email", user.email)
		from healthcare.healthcare.hospital import ensure_patient_user_permission

		ensure_patient_user_permission(user.name, patient_name)

	frappe.db.commit()
	doc = frappe.get_doc("Patient", patient_name)
	return {
		"ok": True,
		"patient": doc.name,
		"uid": doc.uid,
		"patient_name": doc.patient_name,
		"user": doc.user_id,
		"created": reg.get("created"),
	}


@frappe.whitelist()
def update_profile(patient=None, **kwargs):
	name = _restrict_patient_arg((_json(patient) or kwargs).get("patient") or patient)
	_require(("patient", name))
	data = _json(patient) or kwargs
	doc = frappe.get_doc("Patient", name)
	for field in ("mobile", "email", "dob", "blood_group"):
		if data.get(field):
			doc.set(field, data.get(field))
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True, "patient": doc.name}


# ---------------------------------------------------------------------------
# Appointments
# ---------------------------------------------------------------------------


@frappe.whitelist()
def list_practitioners(company=None, department=None):
	filters = {"status": "Active"}
	if company:
		filters["company"] = company
	if department:
		filters["department"] = department
	return frappe.get_all(
		"Healthcare Practitioner",
		filters=filters,
		fields=["name", "practitioner_name", "department", "company", "user_id"],
		order_by="practitioner_name",
	)


@frappe.whitelist()
def list_appointment_types():
	return frappe.get_all("Appointment Type", fields=["name"], order_by="name")


@frappe.whitelist()
def list_lab_templates():
	"""Lab catalog for ordering a test. Callers may not have DocType read."""
	return frappe.get_all(
		"Lab Test Template",
		fields=["name", "lab_test_name", "lab_test_code", "lab_test_group"],
		order_by="lab_test_name asc",
		ignore_permissions=True,
		limit_page_length=200,
	)


def _schedule_rows(practitioner):
	return frappe.get_all(
		"Practitioner Service Unit Schedule",
		filters={"parent": practitioner, "parenttype": "Healthcare Practitioner"},
		fields=["schedule", "service_unit"],
		ignore_permissions=True,
	)


@frappe.whitelist()
def available_slots(practitioner, date):
	"""Free times for a practitioner. No schedule returns an empty list and a message."""
	from healthcare.healthcare.doctype.patient_appointment.patient_appointment import (
		get_availability_data,
	)

	_require(("practitioner", practitioner), ("date", date))
	if not _schedule_rows(practitioner):
		who = (
			frappe.db.get_value("Healthcare Practitioner", practitioner, "practitioner_name")
			or practitioner
		)
		return {
			"slot_details": [],
			"message": f"{who} does not have a Healthcare Practitioner Schedule.",
		}

	dummy = frappe._dict(
		{
			"doctype": "Patient Appointment",
			"practitioner": practitioner,
			"appointment_date": date,
			"duration": 15,
			"appointment_for": "Practitioner",
		}
	)
	try:
		result = get_availability_data(date, practitioner, dummy)
	except frappe.ValidationError as exc:
		return {"slot_details": [], "message": strip_html(str(exc))}

	booked = frappe.get_all(
		"Patient Appointment",
		filters={
			"practitioner": practitioner,
			"appointment_date": date,
			"status": ["not in", ["Cancelled"]],
		},
		fields=["name", "appointment_time", "duration", "status", "appointment_date"],
		ignore_permissions=True,
		limit_page_length=200,
	)
	seen = set()
	for detail in result.get("slot_details") or []:
		rows = list(detail.get("appointments") or [])
		seen.update(row.get("name") for row in rows)
		for row in booked:
			if row.get("name") not in seen:
				rows.append(row)
				seen.add(row.get("name"))
		detail["appointments"] = rows
	return result


@frappe.whitelist()
def book_appointment(
	patient=None,
	practitioner=None,
	appointment_date=None,
	appointment_time=None,
	appointment_type=None,
	company=None,
	duration=15,
	notes=None,
	visit_mode=None,
	**kwargs,
):
	"""Patient books an appointment from the mobile app."""
	patient = _restrict_patient_arg(patient)
	_require(("patient", patient), ("appointment_date", appointment_date))
	ensure_telemedicine_fields()

	company = _default_company(company)
	appointment_type = appointment_type or frappe.db.get_value("Appointment Type", {})
	if not practitioner:
		practitioner = frappe.db.get_value(
			"Healthcare Practitioner", {"status": "Active", "company": company}, "name"
		) or frappe.db.get_value("Healthcare Practitioner", {"status": "Active"}, "name")
	if not practitioner:
		frappe.throw("practitioner is required")
	doc = frappe.new_doc("Patient Appointment")
	doc.patient = patient
	doc.company = company
	doc.appointment_date = appointment_date
	doc.appointment_time = appointment_time or "09:00:00"
	doc.appointment_type = appointment_type
	doc.appointment_for = "Practitioner"
	doc.practitioner = practitioner
	doc.duration = cint(duration) or 15
	doc.status = "Open"
	if notes:
		doc.notes = notes
	if doc.meta.has_field("visit_mode"):
		doc.visit_mode = "Video" if str(visit_mode or "").strip().lower() == "video" else "Clinic"
	if doc.meta.has_field("service_unit") and not doc.service_unit:
		doc.service_unit = appointment_service_unit(doc.company, practitioner)
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	mode = doc.get("visit_mode") or "Clinic"
	return {
		"ok": True,
		"appointment": doc.name,
		"status": _map_appt_status(doc.status),
		"appointment_date": str(doc.appointment_date),
		"appointment_time": str(doc.appointment_time),
		"visit_mode": mode,
		"video_room": doc.get("video_room") if mode == "Video" else None,
		"video_host": VIDEO_HOST if mode == "Video" else None,
	}


@frappe.whitelist()
def list_appointments(patient=None, practitioner=None, date=None, status=None):
	filters = {}
	ensure_telemedicine_fields()
	patient = _restrict_patient_arg(patient)
	if patient:
		filters["patient"] = patient
	if practitioner:
		filters["practitioner"] = practitioner
	if date:
		filters["appointment_date"] = date
	if status:
		reverse = {
			"Requested": ["Open", "Scheduled"],
			"Confirmed": ["Confirmed"],
			"Checked-in": ["Checked In"],
			"Completed": ["Closed", "Checked Out"],
		}
		filters["status"] = ["in", reverse.get(status, [status])]
	rows = frappe.get_all(
		"Patient Appointment",
		filters=filters,
		fields=[
			"name",
			"patient",
			"patient_name",
			"practitioner",
			"practitioner_name",
			"appointment_date",
			"appointment_time",
			"status",
			"appointment_type",
			"company",
			"visit_mode",
		],
		order_by="appointment_date desc, appointment_time desc",
		limit_page_length=100,
	)
	for row in rows:
		row["journey_status"] = _map_appt_status(row.status)
	return _fill_video(rows)


@frappe.whitelist()
def video_join(appointment):
	"""Room for this visit, only for the member on the appointment or for clinic staff."""
	ensure_telemedicine_fields()
	appt = frappe.get_doc("Patient Appointment", appointment)
	_restrict_patient_arg(appt.patient)
	row = {
		"name": appt.name,
		"status": appt.status,
		"visit_mode": appt.get("visit_mode"),
		"video_room": appt.get("video_room"),
	}
	_fill_video([row])
	return {
		"ok": True,
		"appointment": appt.name,
		"visit_mode": row["visit_mode"],
		"video_open": row["video_open"],
		"video_room": row["video_room"],
		"video_host": row["video_host"],
	}


@frappe.whitelist()
def set_appointment_status(appointment, status):
	"""status: Requested, Confirmed, Checked-in, Completed, Cancelled"""
	mapping = {
		"Requested": "Open",
		"Confirmed": "Confirmed",
		"Checked-in": "Checked In",
		"Checked In": "Checked In",
		"Completed": "Closed",
		"Cancelled": "Cancelled",
	}
	frappe_status = mapping.get(status, status)
	doc = frappe.get_doc("Patient Appointment", appointment)
	doc.status = frappe_status
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True, "appointment": doc.name, "status": _map_appt_status(doc.status)}


# ---------------------------------------------------------------------------
# Vitals
# ---------------------------------------------------------------------------


@frappe.whitelist()
def submit_vitals(patient=None, vitals=None, readings=None, source="wellscreen-app"):
	patient = _restrict_patient_arg(patient)
	_require(("patient", patient))
	inserted, skipped = [], []
	if vitals:
		row = _insert_snapshot_vitals(patient, _json(vitals), source=source)
		(inserted if row.get("inserted") else skipped).append(row)
	for reading in _as_list(readings):
		row = _insert_typed_reading(patient, reading, source=source)
		(inserted if row.get("inserted") else skipped).append(row)
	frappe.db.commit()
	return {
		"ok": True,
		"patient": patient,
		"vitals_inserted": len(inserted),
		"vitals_skipped": len(skipped),
		"inserted": inserted,
	}


@frappe.whitelist()
def list_vitals(patient=None, limit=20):
	patient = _restrict_patient_arg(patient)
	_require(("patient", patient))
	return frappe.get_all(
		"Vital Signs",
		filters={"patient": patient, "docstatus": 1},
		fields=[
			"name",
			"signs_date",
			"signs_time",
			"temperature",
			"pulse",
			"bp",
			"bp_systolic",
			"bp_diastolic",
			"weight",
			"bmi",
			"vital_signs_note",
		],
		order_by="signs_date desc, signs_time desc",
		limit_page_length=cint(limit) or 20,
	)


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


@frappe.whitelist()
def doctor_queue(practitioner=None, date=None):
	from healthcare.healthcare.hospital import is_patient_only_user

	date = date or nowdate()
	if is_patient_only_user():
		return list_appointments(patient=_patient_from_user(), date=date)
	if not practitioner:
		practitioner = frappe.db.get_value(
			"Healthcare Practitioner", {"user_id": frappe.session.user}, "name"
		)
	rows = list_appointments(practitioner=practitioner, date=date)
	# vitals ready flag
	for row in rows:
		row["vitals_ready"] = bool(
			frappe.db.exists(
				"Vital Signs",
				{"patient": row.patient, "docstatus": 1, "signs_date": date},
			)
		)
		if row.status == "Checked In" and row.get("vitals_ready"):
			row["queue_label"] = "Vitals Ready"
		elif row.status == "Checked In":
			row["queue_label"] = "Waiting"
		else:
			row["queue_label"] = row.get("journey_status")
	return rows


@frappe.whitelist()
def doctor_patient_view(patient, appointment=None):
	patient = _restrict_patient_arg(patient)
	doc = frappe.get_doc("Patient", patient)
	return {
		"patient": {
			"name": doc.name,
			"patient_name": doc.patient_name,
			"uid": doc.uid,
			"sex": doc.sex,
			"dob": doc.dob,
			"mobile": doc.mobile,
			"email": doc.email,
			"blood_group": doc.blood_group,
			"company": doc.company,
		},
		"appointment": _appointment_for_view(appointment, patient),
		"vitals": list_vitals(patient=patient, limit=10),
		"encounters": frappe.get_all(
			"Patient Encounter",
			filters={"patient": patient, "docstatus": ["!=", 2]},
			fields=[
				"name",
				"encounter_date",
				"practitioner",
				"practitioner_name",
				"appointment",
				"encounter_comment",
				"docstatus",
			],
			order_by="encounter_date desc, creation desc",
			limit_page_length=20,
		),
		"prescriptions": frappe.get_all(
			"Wellscreen Pharmacy Order",
			filters={"patient": patient},
			fields=["name", "medication_name", "pharmacy_status", "creation"],
			order_by="creation desc",
			limit_page_length=10,
		),
		"lab_tests": frappe.get_all(
			"Lab Test",
			filters={"patient": patient, "docstatus": ["!=", 2]},
			fields=[
				"name",
				"template",
				"lab_test_name",
				"status",
				"date",
				"result_date",
				"practitioner_name",
				"lab_test_comment",
			],
			order_by="creation desc",
			limit_page_length=10,
		),
		"files": frappe.get_all(
			"File",
			filters={"attached_to_doctype": "Patient", "attached_to_name": patient},
			fields=["name", "file_name", "file_url", "creation"],
			limit_page_length=20,
		),
		"cgm": _cgm_block(patient),
	}


@frappe.whitelist()
def start_consultation(appointment):
	from healthcare.healthcare.doctype.patient_appointment.patient_appointment import (
		make_encounter,
	)

	practitioner = _require_clinician()
	_require(("appointment", appointment))
	appt = frappe.get_doc("Patient Appointment", appointment)
	_assert_doctor_patient(appt.patient, practitioner, appointment)
	if appt.status in ("Open", "Scheduled", "Confirmed"):
		appt.status = "Checked In"
		appt.save(ignore_permissions=True)

	existing = frappe.db.get_value("Patient Encounter", {"appointment": appointment}, "name")
	if existing:
		enc = frappe.get_doc("Patient Encounter", existing)
	else:
		enc = make_encounter(appointment)
		enc.insert(ignore_permissions=True)
	# Creating the encounter marks the appointment Closed. The video stays available until it is submitted.
	_keep_video_open(appointment)
	frappe.db.commit()
	return {"ok": True, "encounter": enc.name, "appointment": appointment, "patient": appt.patient}


@frappe.whitelist()
def save_examination(
	encounter,
	complaint=None,
	diagnosis=None,
	notes=None,
	advice=None,
):
	practitioner = _require_clinician()
	_require(("encounter", encounter))
	enc = frappe.get_doc("Patient Encounter", encounter)
	if enc.docstatus != 0:
		frappe.throw("This encounter is already completed")
	_assert_doctor_patient(enc.patient, practitioner, enc.appointment)
	lines = []
	if complaint:
		lines.append(f"Complaint: {strip_html(complaint)}")
	if notes:
		lines.append(strip_html(notes))
	if advice:
		lines.append(f"Advice: {strip_html(advice)}")
	if diagnosis and not frappe.db.exists("Diagnosis", diagnosis):
		lines.append(f"Diagnosis: {strip_html(diagnosis)}")
	if lines and enc.meta.has_field("encounter_comment"):
		enc.encounter_comment = "\n".join(lines)
	if diagnosis and frappe.db.exists("Diagnosis", diagnosis):
		already = [row.diagnosis for row in (enc.get("diagnosis") or [])]
		if diagnosis not in already:
			enc.append("diagnosis", {"diagnosis": diagnosis})
	enc.save(ignore_permissions=True)
	_keep_video_open(enc.appointment)
	frappe.db.commit()
	return {"ok": True, "encounter": enc.name}


@frappe.whitelist()
def complete_consultation(appointment=None, encounter=None):
	practitioner = _require_clinician()
	if encounter:
		enc = frappe.get_doc("Patient Encounter", encounter)
		_assert_doctor_patient(enc.patient, practitioner, enc.appointment or appointment)
		if enc.docstatus == 0:
			enc.flags.ignore_permissions = True
			enc.submit()
		appointment = appointment or enc.appointment
	if appointment and frappe.db.get_value("Patient Appointment", appointment, "status") not in _VIDEO_CLOSED:
		# Do not save the appointment document. Its validate turns a finished visit back into Open or Scheduled.
		frappe.db.set_value("Patient Appointment", appointment, "status", "Closed", update_modified=False)
	frappe.db.commit()
	return {"ok": True, "appointment": appointment, "encounter": encounter}


@frappe.whitelist()
def create_prescription(
	patient,
	medication,
	dosage=None,
	period=None,
	quantity=1,
	instructions=None,
	appointment=None,
	encounter=None,
):
	practitioner = _require_clinician()
	_require(("patient", patient), ("medication", medication))
	if not frappe.db.exists("Patient", patient):
		patient = frappe.db.get_value("Patient", {"uid": patient}, "name") or patient
	patient = _assert_doctor_patient(patient, practitioner, appointment)
	if encounter:
		enc_patient, enc_appointment = frappe.db.get_value(
			"Patient Encounter", encounter, ["patient", "appointment"]
		)
		if enc_patient != patient:
			frappe.throw("Encounter does not belong to this patient")
		if appointment and enc_appointment and enc_appointment != appointment:
			frappe.throw("Encounter does not belong to this appointment")
		appointment = appointment or enc_appointment
	med_name = medication
	if frappe.db.exists("Medication", medication):
		med_name = medication
	doc = frappe.new_doc("Wellscreen Pharmacy Order")
	doc.patient = patient
	doc.appointment = appointment
	doc.encounter = encounter
	doc.company = frappe.db.get_value("Patient", patient, "company")
	doc.pharmacy_status = "Prescribed"
	if frappe.db.exists("Medication", medication):
		doc.medication = medication
	doc.medication_name = med_name
	doc.dosage = dosage
	doc.period = period
	doc.quantity = quantity
	doc.instructions = instructions
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True, "prescription": doc.name, "pharmacy_status": doc.pharmacy_status}


@frappe.whitelist()
def update_prescription(
	prescription,
	medication=None,
	dosage=None,
	period=None,
	quantity=None,
	instructions=None,
):
	"""Change a prescription written for this practitioner's patient."""
	practitioner = _require_clinician()
	_require(("prescription", prescription))
	doc = frappe.get_doc("Wellscreen Pharmacy Order", prescription)
	_assert_doctor_patient(doc.patient, practitioner, doc.appointment)
	if medication:
		doc.medication_name = medication
		if frappe.db.exists("Medication", medication):
			doc.medication = medication
	if dosage is not None:
		doc.dosage = dosage
	if period is not None:
		doc.period = period
	if quantity not in (None, ""):
		doc.quantity = quantity
	if instructions is not None:
		doc.instructions = instructions
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {
		"ok": True,
		"prescription": doc.name,
		"pharmacy_status": doc.pharmacy_status,
		"medication_name": doc.medication_name,
	}


@frappe.whitelist()
def create_lab_order(patient, template, appointment=None, practitioner=None, notes=None):
	owner = _require_clinician()
	_require(("patient", patient), ("template", template))
	if not frappe.db.exists("Patient", patient):
		patient = frappe.db.get_value("Patient", {"uid": patient}, "name") or patient
	patient = _assert_doctor_patient(patient, owner, appointment)
	doc = frappe.new_doc("Lab Test")
	doc.patient = patient
	doc.patient_sex = frappe.db.get_value("Patient", patient, "sex")
	doc.template = template
	doc.company = frappe.db.get_value("Patient", patient, "company")
	doc.date = nowdate()
	doc.practitioner = owner or practitioner
	note = strip_html(notes or "")
	if appointment:
		note = f"{note}\nAppointment: {appointment}".strip()
	if note and doc.meta.has_field("lab_test_comment"):
		doc.lab_test_comment = note
	doc.insert(ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True, "lab_test": doc.name, "status": doc.status, "template": template}


# ---------------------------------------------------------------------------
# Pharmacy / Nurse
# ---------------------------------------------------------------------------

PHARMACY_FLOW = ["Prescribed", "Received", "Preparing", "Prepared", "Verified", "Dispensed"]


@frappe.whitelist()
def pharmacy_queue(status=None, company=None):
	from healthcare.healthcare.hospital import is_patient_only_user

	filters = {}
	if is_patient_only_user():
		filters["patient"] = _patient_from_user()
	if status:
		filters["pharmacy_status"] = status
	elif not is_patient_only_user():
		filters["pharmacy_status"] = ["!=", "Dispensed"]
	if company and not is_patient_only_user():
		filters["company"] = company
	return frappe.get_all(
		"Wellscreen Pharmacy Order",
		filters=filters,
		fields=[
			"name",
			"patient",
			"patient_name",
			"medication_name",
			"dosage",
			"quantity",
			"pharmacy_status",
			"appointment",
			"creation",
		],
		order_by="creation desc",
	)


@frappe.whitelist()
def set_pharmacy_status(prescription, status, remarks=None):
	practitioner = _require_clinician(allow_nursing=True)
	if status not in PHARMACY_FLOW:
		frappe.throw(f"Invalid pharmacy status: {status}")
	doc = frappe.get_doc("Wellscreen Pharmacy Order", prescription)
	if practitioner:
		_assert_doctor_patient(doc.patient, practitioner, doc.appointment)
	user = frappe.session.user
	now = now_datetime()
	doc.pharmacy_status = status
	if status == "Prepared":
		doc.prepared_by = user
		doc.prepared_on = now
	elif status == "Verified":
		doc.verified_by = user
		doc.verified_on = now
	elif status == "Dispensed":
		doc.dispensed_by = user
		doc.dispensed_on = now
	if remarks:
		doc.remarks = remarks
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return {"ok": True, "prescription": doc.name, "pharmacy_status": doc.pharmacy_status}


@frappe.whitelist()
def nurse_verify_medication(prescription, verified=1, remarks=None):
	status = "Verified" if cint(verified) else "Prepared"
	return set_pharmacy_status(prescription, status, remarks=remarks)


# ---------------------------------------------------------------------------
# Laboratory
# ---------------------------------------------------------------------------


@frappe.whitelist()
def lab_queue(status=None):
	from healthcare.healthcare.hospital import is_patient_only_user

	filters = {"docstatus": ["!=", 2]}
	if is_patient_only_user():
		filters["patient"] = _patient_from_user()
	if status:
		filters["status"] = status
	return frappe.get_all(
		"Lab Test",
		filters=filters,
		fields=["name", "patient", "patient_name", "template", "lab_test_name", "status", "date"],
		order_by="creation desc",
		limit_page_length=100,
	)


@frappe.whitelist()
def release_lab_result(lab_test):
	practitioner = _require_clinician(allow_lab=True)
	doc = frappe.get_doc("Lab Test", lab_test)
	if practitioner:
		_assert_doctor_patient(doc.patient, practitioner)
	if doc.docstatus == 0:
		doc.submit()
	frappe.db.set_value("Lab Test", lab_test, "status", "Completed")
	frappe.db.commit()
	return {"ok": True, "lab_test": lab_test, "status": "Completed"}


# ---------------------------------------------------------------------------
# Health Passport
# ---------------------------------------------------------------------------


@frappe.whitelist()
def health_passport(patient=None):
	patient = _restrict_patient_arg(patient)
	_require(("patient", patient))
	view = doctor_patient_view(patient)
	view["pharmacy"] = frappe.get_all(
		"Wellscreen Pharmacy Order",
		filters={"patient": patient},
		fields=[
			"name",
			"medication_name",
			"pharmacy_status",
			"dosage",
			"period",
			"quantity",
			"instructions",
			"appointment",
			"encounter",
		],
		order_by="creation desc",
	)
	return {"ok": True, **view}


def _cgm_block(patient):
	if not frappe.db.exists("DocType", "CGM Reading"):
		return None
	try:
		from healthcare.healthcare.cgm import summary

		return summary(patient)
	except Exception:
		frappe.logger("cgm").warning("CGM summary failed", exc_info=True)
		return None


@frappe.whitelist()
def cgm_status(patient=None):
	from healthcare.healthcare.cgm import connection_status

	return connection_status(patient)


@frappe.whitelist()
def cgm_connect(patient=None):
	from healthcare.healthcare.cgm import start_connect

	return start_connect(patient)


@frappe.whitelist()
def cgm_readings(patient=None, limit=50):
	from healthcare.healthcare.cgm import list_readings

	return list_readings(patient, limit)


@frappe.whitelist()
def cgm_events(patient=None, limit=50):
	from healthcare.healthcare.cgm import list_events

	return list_events(patient, limit)


@frappe.whitelist()
def cgm_alerts(patient=None, limit=20):
	from healthcare.healthcare.cgm import list_alerts

	return list_alerts(patient, limit)
