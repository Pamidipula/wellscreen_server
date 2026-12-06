# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cint, getdate, now_datetime

TZ = ZoneInfo("Asia/Bangkok")


def _as_dict(value):
	if value is None or value == "":
		return {}
	if isinstance(value, dict):
		return value
	if isinstance(value, str):
		return json.loads(value)
	return dict(value)


def _as_list(value):
	if value is None or value == "":
		return []
	if isinstance(value, list):
		return value
	if isinstance(value, str):
		parsed = json.loads(value)
		return parsed if isinstance(parsed, list) else [parsed]
	return list(value)


def _default_company(company=None):
	return company or frappe.db.get_single_value("Global Defaults", "default_company") or "BPS"


def _map_sex(value):
	if not value:
		return "Other"
	v = str(value).strip().lower()
	if v in ("m", "male", "ชาย"):
		return "Male"
	if v in ("f", "female", "หญิง"):
		return "Female"
	return "Other"


def _parse_dt(value):
	if not value:
		return now_datetime()
	if isinstance(value, datetime):
		return value
	text = str(value).strip().replace("Z", "+00:00").replace(" ", "T", 1)
	try:
		dt = datetime.fromisoformat(text)
	except ValueError:
		try:
			dt = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
		except ValueError:
			return now_datetime()
	if dt.tzinfo:
		return dt.astimezone(TZ).replace(tzinfo=None)
	return dt


def _patient_uid(data):
	if data.get("uid"):
		return str(data.get("uid")).strip()
	external_id = data.get("external_id") or data.get("profile_id") or data.get("id")
	if external_id in (None, ""):
		return None
	text = str(external_id).strip()
	if text.upper().startswith("COREGRID-"):
		return text
	return f"COREGRID-{text}"


def _register_patient(data):
	data = _as_dict(data)
	if not data:
		frappe.throw("patient data is required")

	company = _default_company(data.get("company"))
	uid = _patient_uid(data)
	name_value = (
		data.get("name")
		or data.get("patient_name")
		or data.get("profile_label")
		or data.get("first_name")
		or ""
	).strip().strip("/")
	if not name_value and not uid:
		frappe.throw("patient.name or patient.external_id is required")
	if not name_value:
		name_value = uid

	sex = _map_sex(data.get("sex") or data.get("gender"))
	existing = None
	if uid:
		existing = frappe.db.get_value("Patient", {"uid": uid}, "name")
	if not existing and data.get("email"):
		existing = frappe.db.get_value("Patient", {"email": data.get("email")}, "name")

	if existing:
		doc = frappe.get_doc("Patient", existing)
		changed = False
		if uid and not doc.uid:
			doc.uid = uid
			changed = True
		if not doc.company:
			doc.company = company
			changed = True
		if data.get("email") and not doc.email:
			doc.email = data.get("email")
			changed = True
		if data.get("mobile") and not doc.mobile:
			doc.mobile = data.get("mobile")
			changed = True
		if data.get("dob") and not doc.dob:
			doc.dob = data.get("dob")
			changed = True
		if changed:
			doc.save(ignore_permissions=True)
		return {"patient": doc.name, "uid": doc.uid, "created": False}

	doc = frappe.new_doc("Patient")
	parts = name_value.split(" ", 1)
	doc.first_name = parts[0][:140]
	if len(parts) > 1:
		doc.last_name = parts[1][:140]
	doc.sex = sex
	doc.uid = uid
	doc.company = company
	doc.status = data.get("status") or "Active"
	doc.invite_user = 0
	doc.customer_group = data.get("customer_group") or "Individual"
	territory = data.get("territory") or "Thailand"
	if frappe.db.exists("Territory", territory):
		doc.territory = territory
	if data.get("email"):
		doc.email = data.get("email")
	if data.get("mobile"):
		doc.mobile = data.get("mobile")
	if data.get("dob"):
		doc.dob = data.get("dob")
	if data.get("blood_group"):
		doc.blood_group = data.get("blood_group")
	doc.insert(ignore_permissions=True)
	return {"patient": doc.name, "uid": doc.uid, "created": True}


def _insert_snapshot_vitals(patient_name, vitals, source="push"):
	vitals = _as_dict(vitals)
	if not vitals:
		return {"inserted": False, "reason": "no vitals"}

	observed = _parse_dt(
		vitals.get("observed_at") or vitals.get("timestamp") or vitals.get("time")
	)
	source_id = vitals.get("source_id") or vitals.get("id") or observed.isoformat(timespec="seconds")
	marker = f"push:{source}:{patient_name}:{source_id}"
	if frappe.db.exists("Vital Signs", {"vital_signs_note": ["like", f"%{marker}%"]}):
		return {"inserted": False, "reason": "duplicate", "marker": marker}

	vs = frappe.new_doc("Vital Signs")
	vs.patient = patient_name
	vs.company = frappe.db.get_value("Patient", patient_name, "company") or _default_company()
	vs.signs_date = observed.date()
	vs.signs_time = observed.strftime("%H:%M:%S")

	notes = [marker]
	pulse = vitals.get("pulse") or vitals.get("heart_rate") or vitals.get("bpm")
	if pulse not in (None, ""):
		vs.pulse = str(pulse)

	sys = vitals.get("bp_systolic") or vitals.get("sys") or vitals.get("systolic")
	dia = vitals.get("bp_diastolic") or vitals.get("dia") or vitals.get("diastolic")
	if sys not in (None, ""):
		vs.bp_systolic = sys
	if dia not in (None, ""):
		vs.bp_diastolic = dia
	if sys not in (None, "") and dia not in (None, ""):
		vs.bp = f"{sys}/{dia}"

	temp = vitals.get("temperature") or vitals.get("temp") or vitals.get("celsius")
	if temp not in (None, ""):
		vs.temperature = f"{temp} °C"

	weight = vitals.get("weight") or vitals.get("kg")
	if weight not in (None, ""):
		vs.weight = weight
	bmi = vitals.get("bmi")
	if bmi not in (None, ""):
		vs.bmi = bmi

	spo2 = vitals.get("spo2") or vitals.get("oxygen")
	if spo2 not in (None, ""):
		notes.append(f"SpO2={spo2}%")
	glucose = vitals.get("glucose") or vitals.get("glucose_mgdl") or vitals.get("mgdl")
	if glucose not in (None, ""):
		notes.append(f"Glucose={glucose} mg/dL")
	if vitals.get("note"):
		notes.append(str(vitals.get("note")))

	vs.vital_signs_note = " | ".join(notes)
	vs.insert(ignore_permissions=True)
	vs.submit()
	return {"inserted": True, "vital_signs": vs.name, "marker": marker}


def _insert_typed_reading(patient_name, reading, source="push"):
	reading = _as_dict(reading)
	vtype = (reading.get("type") or "snapshot").lower()
	payload = dict(reading)
	if vtype == "spo2":
		payload["spo2"] = reading.get("spo2") or reading.get("value")
		payload["pulse"] = reading.get("pulse")
	elif vtype == "bp":
		payload["sys"] = reading.get("sys") or reading.get("systolic")
		payload["dia"] = reading.get("dia") or reading.get("diastolic")
		payload["pulse"] = reading.get("pulse")
	elif vtype == "temp":
		payload["temperature"] = reading.get("celsius") or reading.get("temperature") or reading.get("value")
	elif vtype == "weight":
		payload["weight"] = reading.get("kg") or reading.get("weight") or reading.get("value")
		payload["bmi"] = reading.get("bmi")
	elif vtype == "glucose":
		payload["glucose"] = reading.get("mgdl") or reading.get("glucose") or reading.get("value")
	payload.setdefault("observed_at", reading.get("observed_at") or reading.get("ts"))
	payload.setdefault("source_id", reading.get("id") or f"{vtype}:{payload.get('observed_at')}")
	return _insert_snapshot_vitals(patient_name, payload, source=source)


@frappe.whitelist()
def push_patient(patient=None, **kwargs):
	"""Register a patient from another server. Creates if new, updates if uid exists."""
	data = _as_dict(patient) or kwargs
	result = _register_patient(data)
	frappe.db.commit()
	return {"ok": True, **result}


@frappe.whitelist()
def push_vitals(patient=None, vitals=None, readings=None, source="push", **kwargs):
	"""Insert vitals for an existing patient (uid / external_id / name)."""
	patient_data = _as_dict(patient) or {}
	if kwargs.get("external_id") and not patient_data:
		patient_data = {"external_id": kwargs.get("external_id")}
	if not patient_data:
		frappe.throw("patient is required")

	uid = _patient_uid(patient_data)
	patient_name = None
	if uid:
		patient_name = frappe.db.get_value("Patient", {"uid": uid}, "name")
	if not patient_name and patient_data.get("name"):
		patient_name = frappe.db.exists("Patient", patient_data.get("name"))
	if not patient_name:
		frappe.throw("Patient not found. Push patient first.")

	inserted = []
	skipped = []
	snapshot = _as_dict(vitals)
	if snapshot:
		row = _insert_snapshot_vitals(patient_name, snapshot, source=source)
		(inserted if row.get("inserted") else skipped).append(row)
	for reading in _as_list(readings):
		row = _insert_typed_reading(patient_name, reading, source=source)
		(inserted if row.get("inserted") else skipped).append(row)

	frappe.db.commit()
	return {
		"ok": True,
		"patient": patient_name,
		"vitals_inserted": len(inserted),
		"vitals_skipped": len(skipped),
		"inserted": inserted,
		"skipped": skipped,
	}


@frappe.whitelist()
def push_data(patient=None, vitals=None, readings=None, source="push", **kwargs):
	"""Push from another server: register patient if new, then insert vitals.

	Send JSON:
	{
	  "patient": {"external_id": "66", "name": "Chanya", "sex": "Female"},
	  "vitals": {
	    "observed_at": "2026-09-18 16:22:00",
	    "spo2": 98, "pulse": 109,
	    "sys": 111, "dia": 83,
	    "glucose": 80, "temperature": 36.7,
	    "weight": 53.6, "bmi": 18.5
	  }
	}
	"""
	patient_data = _as_dict(patient) or kwargs
	reg = _register_patient(patient_data)
	patient_name = reg["patient"]

	inserted = []
	skipped = []
	snapshot = _as_dict(vitals)
	if snapshot:
		row = _insert_snapshot_vitals(patient_name, snapshot, source=source)
		(inserted if row.get("inserted") else skipped).append(row)
	for reading in _as_list(readings):
		row = _insert_typed_reading(patient_name, reading, source=source)
		(inserted if row.get("inserted") else skipped).append(row)

	frappe.db.commit()
	return {
		"ok": True,
		"patient": patient_name,
		"uid": reg.get("uid"),
		"patient_created": reg.get("created"),
		"vitals_inserted": len(inserted),
		"vitals_skipped": len(skipped),
		"inserted": inserted,
		"skipped": skipped,
	}


@frappe.whitelist()
def push_batch(records=None, source="push"):
	"""Push a list of patient+vitals records from another server."""
	results = []
	for rec in _as_list(records):
		rec = _as_dict(rec)
		try:
			results.append(
				push_data(
					patient=rec.get("patient") or rec,
					vitals=rec.get("vitals"),
					readings=rec.get("readings"),
					source=source,
				)
			)
		except Exception as e:
			results.append({"ok": False, "error": str(e), "patient": rec.get("patient")})
	return {"ok": True, "count": len(results), "results": results}
