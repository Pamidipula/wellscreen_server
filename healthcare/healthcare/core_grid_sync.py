# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import cint

TZ = ZoneInfo("Asia/Bangkok")
UID_PREFIX = "COREGRID-"
NOTE_PREFIX = "core_grid:raw:"
SNAP_PREFIX = "core_grid:snap:"


def _db_config():
	cfg = frappe.conf.get("core_grid_db") or {}
	if not cfg.get("host"):
		frappe.throw("core_grid_db is not set in site_config.json")
	return {
		"host": cfg.get("host"),
		"port": cint(cfg.get("port") or 5432),
		"dbname": cfg.get("database") or cfg.get("dbname"),
		"user": cfg.get("username") or cfg.get("user"),
		"password": cfg.get("password"),
		"connect_timeout": 20,
	}


def _connect():
	import psycopg2

	return psycopg2.connect(**_db_config())


def _map_sex(value):
	if not value:
		return "Other"
	v = str(value).strip().lower()
	if v in ("m", "male", "ชาย"):
		return "Male"
	if v in ("f", "female", "หญิง"):
		return "Female"
	return "Other"


def _map_blood(value):
	if not value:
		return ""
	raw = str(value).strip().upper().replace(" ", "")
	return {
		"A+": "A Positive",
		"A-": "A Negative",
		"B+": "B Positive",
		"B-": "B Negative",
		"O+": "O Positive",
		"O-": "O Negative",
		"AB+": "AB Positive",
		"AB-": "AB Negative",
	}.get(raw, "")


def _default_company():
	return frappe.db.get_single_value("Global Defaults", "default_company") or "BPS"


def _parse_ts(value):
	if value is None:
		return None
	if isinstance(value, datetime):
		return value
	text = str(value).replace("Z", "+00:00")
	if "T" in text and len(text) >= 19:
		try:
			return datetime.fromisoformat(text)
		except ValueError:
			pass
	return None


def _ensure_patient(pid, label, status, med_info, company):
	uid = f"{UID_PREFIX}{pid}"
	existing = frappe.db.get_value("Patient", {"uid": uid}, "name")
	sex = _map_sex(med_info[2] if med_info else None)
	dob = med_info[1] if med_info else None
	blood = _map_blood(med_info[3] if med_info else None)
	first = (label or f"Profile {pid}").strip().strip("/") or f"Profile {pid}"

	if existing:
		doc = frappe.get_doc("Patient", existing)
		changed = False
		if not doc.company:
			doc.company = company
			changed = True
		if dob and not doc.dob:
			doc.dob = dob
			changed = True
		if blood and not doc.blood_group:
			doc.blood_group = blood
			changed = True
		if status == "Active" and doc.status != "Active":
			doc.status = "Active"
			changed = True
		if changed:
			doc.save(ignore_permissions=True)
		return doc.name, False

	doc = frappe.new_doc("Patient")
	doc.first_name = first[:140]
	doc.sex = sex
	doc.uid = uid
	doc.company = company
	doc.status = "Active"
	doc.invite_user = 0
	doc.customer_group = "Individual"
	doc.territory = "Thailand"
	if dob:
		doc.dob = dob
	if blood:
		doc.blood_group = blood
	doc.insert(ignore_permissions=True)
	return doc.name, True


def _snap_marker(profile_id, ts, vtype):
	ts_key = ts.isoformat() if isinstance(ts, datetime) else str(ts)
	return f"{SNAP_PREFIX}{profile_id}:{ts_key}:{vtype}"


def _insert_vital(patient, company, profile_id, observed_at, payload, extra_marker=None):
	if isinstance(payload, str):
		payload = json.loads(payload)
	if not isinstance(payload, dict):
		return False

	vtype = (payload.get("type") or "unknown").lower()
	local_ts = observed_at
	if isinstance(observed_at, datetime):
		local_ts = observed_at.astimezone(TZ) if observed_at.tzinfo else observed_at.replace(tzinfo=TZ)
	else:
		parsed = _parse_ts(observed_at)
		if not parsed:
			return False
		local_ts = parsed.astimezone(TZ) if parsed.tzinfo else parsed.replace(tzinfo=TZ)

	snap = _snap_marker(profile_id, local_ts, vtype)
	markers = [snap]
	if extra_marker:
		markers.append(extra_marker)

	for marker in markers:
		if frappe.db.exists("Vital Signs", {"vital_signs_note": ["like", f"%{marker}%"]}):
			return False

	vs = frappe.new_doc("Vital Signs")
	vs.patient = patient
	vs.company = company
	vs.signs_date = local_ts.date()
	vs.signs_time = local_ts.strftime("%H:%M:%S")

	notes = list(markers)
	notes.append(f"type={vtype}")
	pulse = payload.get("pulse")
	if pulse not in (None, ""):
		vs.pulse = str(pulse)

	if vtype == "bp":
		sys = payload.get("sys")
		dia = payload.get("dia")
		if sys not in (None, ""):
			vs.bp_systolic = sys
		if dia not in (None, ""):
			vs.bp_diastolic = dia
		if sys not in (None, "") and dia not in (None, ""):
			vs.bp = f"{sys}/{dia}"
	elif vtype == "temp":
		celsius = payload.get("celsius") or payload.get("temp") or payload.get("temperature")
		if celsius not in (None, ""):
			vs.temperature = f"{celsius} °C"
	elif vtype == "spo2":
		spo2 = payload.get("spo2")
		if spo2 not in (None, ""):
			notes.append(f"SpO2={spo2}%")
	elif vtype == "weight":
		w = payload.get("kg") or payload.get("weight") or payload.get("weight_kg")
		bmi = payload.get("bmi")
		if w not in (None, ""):
			vs.weight = round(float(w), 2)
		if bmi not in (None, ""):
			vs.bmi = round(float(bmi), 1)
			notes.append(f"BMI={bmi}")
	elif vtype == "glucose":
		mgdl = payload.get("mgdl") or payload.get("glucose")
		if mgdl not in (None, ""):
			notes.append(f"Glucose={mgdl} mg/dL")
	else:
		notes.append(json.dumps(payload, default=str)[:300])

	vs.vital_signs_note = " | ".join(str(n) for n in notes)
	vs.insert(ignore_permissions=True)
	vs.submit()
	return True


def _iter_daily_samples(metrics):
	if not metrics:
		return
	for sample in metrics.get("samples") or []:
		snap = sample.get("snapshot") or {}
		ts = sample.get("ts")
		if snap and ts:
			yield ts, snap


def _iter_archive_samples(metrics):
	if not metrics:
		return
	for day in metrics.get("days") or []:
		yield from _iter_daily_samples((day or {}).get("metrics") or {})


@frappe.whitelist()
def sync_from_core_grid(days=0, all_patients=1):
	"""Pull patients and vitals from core_grid into Healthcare.

	all_patients=1 registers every Active Patient profile (not only last N days).
	days=0 pulls all vitals from raw + daily + archive.
	days>0 limits raw vitals to that lookback; daily/archive still fill history.
	"""
	days = cint(days)
	all_patients = cint(all_patients)
	company = _default_company()
	created_patients = 0
	updated_patients = 0
	created_vitals = 0
	skipped_vitals = 0

	conn = _connect()
	cur = conn.cursor()
	try:
		if all_patients:
			cur.execute(
				"""
				SELECT id, profile_label, status
				FROM profiles
				WHERE profile_type = 'Patient'
				ORDER BY id
				"""
			)
		else:
			lookback = max(days, 1)
			cur.execute(
				"""
				SELECT DISTINCT p.id, p.profile_label, p.status
				FROM profiles p
				WHERE p.profile_type = 'Patient'
				  AND (
				    p.created_at >= NOW() - (%s * INTERVAL '1 day')
				    OR p.id IN (
				      SELECT DISTINCT profile_id FROM medical_data_raw
				      WHERE observed_at >= NOW() - (%s * INTERVAL '1 day')
				    )
				  )
				ORDER BY p.id
				""",
				(lookback, lookback),
			)
		profiles = cur.fetchall()

		cur.execute(
			"""
			SELECT profile_id, date_of_birth, sex, blood_type, height_cm, weight_kg
			FROM profile_medical_info
			"""
		)
		med = {r[0]: r for r in cur.fetchall()}

		patient_by_profile = {}
		for pid, label, status in profiles:
			name, is_new = _ensure_patient(pid, label, status, med.get(pid), company)
			patient_by_profile[pid] = name
			if is_new:
				created_patients += 1
			else:
				updated_patients += 1

		# raw
		if days and days > 0:
			cur.execute(
				"""
				SELECT id, profile_id, observed_at, payload
				FROM medical_data_raw
				WHERE observed_at >= NOW() - (%s * INTERVAL '1 day')
				ORDER BY observed_at
				""",
				(days,),
			)
		else:
			cur.execute(
				"""
				SELECT id, profile_id, observed_at, payload
				FROM medical_data_raw
				ORDER BY observed_at
				"""
			)
		for raw_id, profile_id, observed_at, payload in cur.fetchall():
			patient = patient_by_profile.get(profile_id)
			if not patient:
				skipped_vitals += 1
				continue
			if _insert_vital(
				patient,
				company,
				profile_id,
				observed_at,
				payload,
				extra_marker=f"{NOTE_PREFIX}{raw_id}",
			):
				created_vitals += 1
			else:
				skipped_vitals += 1

		# daily rollups (covers patients whose raw rows were compacted)
		cur.execute("SELECT profile_id, metrics FROM medical_data_daily")
		for profile_id, metrics in cur.fetchall():
			patient = patient_by_profile.get(profile_id)
			if not patient:
				continue
			for ts, snap in _iter_daily_samples(metrics):
				if _insert_vital(patient, company, profile_id, ts, snap):
					created_vitals += 1
				else:
					skipped_vitals += 1

		# monthly archive
		cur.execute("SELECT profile_id, metrics FROM medical_data_archive")
		for profile_id, metrics in cur.fetchall():
			patient = patient_by_profile.get(profile_id)
			if not patient:
				continue
			for ts, snap in _iter_archive_samples(metrics):
				if _insert_vital(patient, company, profile_id, ts, snap):
					created_vitals += 1
				else:
					skipped_vitals += 1
	finally:
		conn.close()

	frappe.db.commit()
	return {
		"ok": True,
		"days": days,
		"all_patients": bool(all_patients),
		"company": company,
		"patients_registered": created_patients,
		"patients_existing": updated_patients,
		"vitals_inserted": created_vitals,
		"vitals_skipped": skipped_vitals,
		"patients_total": len(patient_by_profile),
	}


def scheduled_sync():
	"""Hourly: register any new patients and pull recent + historical compacted vitals."""
	try:
		sync_from_core_grid(days=2, all_patients=1)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "core_grid_sync.scheduled_sync")
