# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

"""Yuwell continuous glucose monitoring for Wellscreen.

Configuration and readings already stored by the Wellscreen CGM server are
copied into these documents. New pushes are accepted at `webhook` once Yuwell
is pointed at that path. The authorize URL uses the redirect URL registered
with Yuwell.
"""

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from urllib.parse import urlencode

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from healthcare.healthcare.cgm_protocol import (
	EVENT_TYPES,
	auth_token_matches,
	authorize_url,
	signature_matches,
)

ENV_PATHS = (
	"/var/www/m2health/CT5/yuwell/.env",
	"/tmp/cgm-yuwell.env",
)


def scheduled_sync():
	if not frappe.db.exists("DocType", "CGM Settings"):
		return
	try:
		settings = _settings()
	except Exception:
		return
	if not cint(settings.sync_enabled):
		return
	try:
		_sync(settings)
	except Exception:
		frappe.log_error(title="CGM sync failed")


@frappe.whitelist()
def sync_from_wellscreen():
	frappe.only_for(("System Manager", "Healthcare Administrator"))
	return _sync(_settings())


@frappe.whitelist()
def load_configuration_from_env(path=None, overwrite=0):
	"""Copy Yuwell and database settings from the Wellscreen server env file."""
	frappe.only_for("System Manager")
	path = path or ENV_PATHS[0]
	if path not in ENV_PATHS:
		frappe.throw("That configuration file is not allowed")
	with open(path, encoding="utf-8") as handle:
		env = _parse_env(handle.read())
	doc = _settings()
	_apply_env(doc, env, overwrite=cint(overwrite))
	doc.save(ignore_permissions=True)
	frappe.db.commit()
	return _public_settings(doc)


@frappe.whitelist()
def connection_status(patient=None):
	patient = _own_patient(patient)
	return summary(patient)


@frappe.whitelist()
def cgm_summary(patient=None):
	return summary(_own_patient(patient))


def summary(patient):
	if not frappe.db.exists("DocType", "CGM Reading"):
		return None
	conn = _connection_for_patient(patient)
	latest = frappe.get_all(
		"CGM Reading",
		filters=_record_filters(patient, conn),
		fields=["name", "glucose_mg", "trend", "glucose_datetime", "emitter_sn"],
		order_by="glucose_datetime desc",
		limit_page_length=1,
	)
	return {
		"ok": True,
		"patient": patient,
		"connection": _public_connection(conn),
		"latest": latest[0] if latest else None,
	}


@frappe.whitelist()
def start_connect(patient=None):
	patient = _own_patient(patient)
	settings = _settings()
	client_id = settings.client_id
	client_secret = _secret(settings, "client_secret")
	redirect_url = settings.redirect_url
	api_base = settings.api_base
	if not (client_id and client_secret and redirect_url and api_base):
		frappe.throw("CGM client credentials are not configured")
	email = _patient_email(patient)
	if not email:
		frappe.throw("The patient needs an email login before Yuwell CGM can be connected")
	state = secrets.token_urlsafe(24)
	verifier = _pkce_verifier()
	user_id = _third_party_id(patient, email)
	frappe.get_doc(
		{
			"doctype": "CGM OAuth State",
			"state": state,
			"patient": patient,
			"user": user_id,
			"email": email,
			"code_verifier": verifier,
			"expires_at": add_to_date(now_datetime(), minutes=30),
		}
	).insert(ignore_permissions=True)
	url = authorize_url(api_base, client_id, client_secret, redirect_url, state, user_id, email, verifier)
	frappe.db.commit()
	return {"ok": True, "patient": patient, "authorize_url": url}


@frappe.whitelist(allow_guest=True)
def oauth_callback(code=None, state=None, error=None):
	error = error or frappe.form_dict.get("error") or ""
	code = code or frappe.form_dict.get("code") or ""
	state = state or frappe.form_dict.get("state") or ""
	if error:
		return _finish_oauth("error", _oauth_error(error))
	if not code or not state:
		return _finish_oauth("error", "Yuwell did not return an authorization code.")
	try:
		_complete_oauth(code, state)
	except Exception as exc:
		frappe.db.rollback()
		message = str(exc)
		if "Authorization" in message or "Yuwell" in message or "expired" in message:
			return _finish_oauth("error", message[:240])
		return _finish_oauth("error", "Yuwell authorization did not complete.")
	return _finish_oauth("connected", "Yuwell account connected. Glucose data will appear after the first sync.")


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook():
	settings = _settings()
	raw = frappe.request.get_data() or b""
	provided = frappe.get_request_header("X-Webhook-Signature") or ""
	authorization = frappe.get_request_header("Authorization") or ""
	secret = _secret(settings, "webhook_secret")
	token = _secret(settings, "webhook_auth_token")
	if not signature_matches(raw, provided, secret) or not auth_token_matches(authorization, token):
		frappe.local.response["http_status_code"] = 401
		return {"ok": False, "error": "invalid_signature"}
	try:
		payload = json.loads(raw.decode("utf-8") or "{}")
	except json.JSONDecodeError:
		frappe.local.response["http_status_code"] = 400
		return {"ok": False, "error": "invalid_json"}
	if not isinstance(payload, dict):
		frappe.local.response["http_status_code"] = 400
		return {"ok": False, "error": "invalid_json"}
	digest = hashlib.sha256(raw).hexdigest()
	if frappe.db.get_value("CGM Webhook Receipt", digest, "processed_at"):
		return {"ok": True, "duplicate": True}
	if not frappe.db.exists("CGM Webhook Receipt", digest):
		try:
			frappe.get_doc(
				{
					"doctype": "CGM Webhook Receipt",
					"body_sha256": digest,
					"event_type": str(payload.get("type") or "unknown")[:64],
					"third_party_user_id": _payload_user(payload),
				}
			).insert(ignore_permissions=True)
		except frappe.DuplicateEntryError:
			if frappe.db.get_value("CGM Webhook Receipt", digest, "processed_at"):
				return {"ok": True, "duplicate": True}
	_handle_webhook(payload)
	frappe.db.set_value("CGM Webhook Receipt", digest, "processed_at", now_datetime(), update_modified=False)
	frappe.db.commit()
	return {"ok": True}


@frappe.whitelist()
def list_readings(patient=None, limit=50):
	patient = _own_patient(patient)
	limit = min(cint(limit) or 50, 500)
	rows = frappe.get_all(
		"CGM Reading",
		filters=_record_filters(patient),
		fields=["name", "glucose_mg", "trend", "glucose_datetime", "emitter_sn", "wearing_record_id"],
		order_by="glucose_datetime desc",
		limit_page_length=limit,
	)
	return {"ok": True, "patient": patient, "readings": rows}


@frappe.whitelist()
def list_events(patient=None, limit=50):
	patient = _own_patient(patient)
	limit = min(cint(limit) or 50, 200)
	rows = frappe.get_all(
		"CGM Health Event",
		filters={**_record_filters(patient), "deleted": 0},
		fields=[
			"name",
			"event_type",
			"event_type_label",
			"event_datetime",
			"event_note",
			"last_action",
		],
		order_by="event_datetime desc",
		limit_page_length=limit,
	)
	return {"ok": True, "patient": patient, "events": rows}


@frappe.whitelist()
def list_alerts(patient=None, limit=20):
	patient = _own_patient(patient)
	limit = min(cint(limit) or 20, 100)
	rows = frappe.get_all(
		"CGM Alert",
		filters=_record_filters(patient),
		fields=["name", "level", "glucose_mg", "threshold", "glucose_datetime"],
		order_by="glucose_datetime desc",
		limit_page_length=limit,
	)
	return {"ok": True, "patient": patient, "alerts": rows}


@frappe.whitelist()
def dashboard(patient=None):
	"""Glucose screen payload. Readings are matched on the Yuwell user, not only a Patient link."""
	if frappe.session.user in ("Guest", None, ""):
		frappe.throw("Sign in to WellScreen to load glucose data.", frappe.AuthenticationError)
	if patient:
		patient = _own_patient(patient)
		conn = _connection_for_patient(patient)
	else:
		conn = _connection_for_login()
	return _dashboard_payload(conn)


def _finish_oauth(status, message):
	settings = _settings()
	public = (settings.public_url or "").rstrip("/")
	accept = frappe.get_request_header("Accept") or ""
	if public and "text/html" in accept:
		frappe.local.response["type"] = "redirect"
		frappe.local.response["location"] = public + "/?" + urlencode(
			{"yuwell": status, "yuwell_message": message}
		)
		return
	return {"ok": status == "connected", "status": status, "message": message}


def _complete_oauth(code, state):
	if not frappe.db.exists("CGM OAuth State", state):
		frappe.throw("The authorization session expired. Start the connection again.")
	row = frappe.get_doc("CGM OAuth State", state)
	expires = get_datetime(row.expires_at) if row.expires_at else None
	if row.consumed_at or not expires or expires < now_datetime():
		frappe.throw("The authorization session expired. Start the connection again.")
	verifier = _secret(row, "code_verifier")
	if not verifier:
		frappe.throw("The authorization session expired. Start the connection again.")
	row.db_set("consumed_at", now_datetime())
	token = _token_request(
		{
			"grantType": "authorization_code",
			"clientId": _settings().client_id,
			"clientSecret": _secret(_settings(), "client_secret"),
			"code": code,
			"redirectUrl": _settings().redirect_url,
			"codeVerifier": verifier,
		}
	)
	conn = _ensure_connection(row.user, row.patient, row.email)
	_save_token(conn, token)
	conn.db_set("status", "linking")
	conn.db_set("push_enabled", 1)
	conn.db_set("status_reason", None)
	conn.db_set("authorized_at", now_datetime())
	conn.db_set("status_changed_at", now_datetime())
	conn.db_set("account_deleted_at", None)
	conn.reload()
	try:
		_map_user(conn)
	except Exception:
		conn.db_set("status", "mapping_failed")
		conn.db_set("status_reason", "user_mapping_failed")
		raise
	conn.db_set("status", "active")
	conn.db_set("status_reason", None)
	conn.db_set("status_changed_at", now_datetime())
	frappe.db.commit()


def _map_user(conn):
	_refresh(conn)
	response = _mapping_request(conn)
	if response.status_code == 401:
		_refresh(conn, rejected=True)
		response = _mapping_request(conn)
	_envelope(response, "user mapping", require_data=False)


def _mapping_request(conn):
	import requests

	token = _secret(conn, "access_token")
	if not token:
		frappe.throw("Missing Yuwell access token")
	url = _settings().api_base.rstrip("/") + "/api/v1/user_mappings"
	try:
		return requests.post(
			url,
			json={"thirdPartyUserId": conn.third_party_user_id},
			headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
			timeout=20,
		)
	except requests.RequestException:
		frappe.throw("Yuwell did not respond while linking the account")


def _refresh(conn, rejected=False):
	expires = get_datetime(conn.expires_at) if conn.expires_at else None
	due = expires is None or expires <= add_to_date(now_datetime(), minutes=5)
	if not rejected and not due and _secret(conn, "access_token"):
		return
	refresh = _secret(conn, "refresh_token")
	if not refresh:
		_mark_reauth(conn)
		frappe.throw("This CGM connection has no refresh token")
	try:
		data = _token_request(
			{
				"grantType": "refresh_token",
				"clientId": _settings().client_id,
				"clientSecret": _secret(_settings(), "client_secret"),
				"refreshToken": refresh,
			}
		)
	except Exception:
		_mark_reauth(conn)
		raise
	_save_token(conn, data)


def _token_request(form):
	import requests

	url = _settings().api_base.rstrip("/") + "/api/oauth/token"
	try:
		response = requests.post(url, data=form, headers={"Accept": "application/json"}, timeout=20)
	except requests.RequestException:
		frappe.throw("Yuwell did not respond during token exchange")
	body = _envelope(response, "token", require_data=True)
	data = body.get("data") or {}
	if not data.get("accessToken"):
		frappe.throw("Yuwell token response did not include an access token")
	return data


def _envelope(response, action, require_data):
	try:
		body = response.json()
	except Exception:
		body = None
	code = body.get("code") if isinstance(body, dict) else None
	if not isinstance(body, dict) or str(code) != "200":
		message = body.get("message") if isinstance(body, dict) else "request failed"
		frappe.throw(f"Yuwell {action} failed: {message}")
	if require_data and not isinstance(body.get("data"), dict):
		frappe.throw(f"Yuwell {action} failed: empty response")
	return body


def _save_token(conn, data):
	days = cint(_settings().refresh_token_ttl_days) or 7
	conn.access_token = data.get("accessToken")
	if data.get("refreshToken"):
		conn.refresh_token = data.get("refreshToken")
	conn.token_type = data.get("tokenType") or "Bearer"
	if data.get("userUID"):
		conn.yuwell_user_uid = data.get("userUID")
	if str(data.get("expiresIn") or "").isdigit() or isinstance(data.get("expiresIn"), int):
		conn.expires_at = add_to_date(now_datetime(), seconds=int(data["expiresIn"]))
	conn.refresh_token_expires_at = add_to_date(now_datetime(), days=max(days, 1))
	conn.save(ignore_permissions=True)


def _mark_reauth(conn):
	conn.db_set("expires_at", None)
	conn.db_set("status", "reauth_required")
	conn.db_set("status_reason", "refresh_token_invalid")
	conn.db_set("status_changed_at", now_datetime())


def _handle_webhook(payload):
	event_type = str(payload.get("type") or "")
	data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
	user_id = _scalar(data.get("third_party_user_id"))
	if event_type in (
		"authorization_revoked",
		"authorization_expired",
		"push_consent_changed",
		"user_deleted",
	):
		_notify(event_type, data, user_id)
		return
	conn = _connection_by_user(user_id) if user_id else None
	if not conn or not _accepts(conn):
		return
	if event_type == "glucose_data":
		_store_glucose(conn, data)
	elif event_type == "event_data":
		action = payload.get("action") if isinstance(payload.get("action"), str) else "CREATE"
		_store_event(conn, data, action)
	elif event_type == "user_info":
		_store_settings(conn, data)


def _notify(event_type, data, user_id):
	if not user_id:
		return
	conn = _connection_by_user(user_id) or _ensure_connection(user_id, None, None)
	if event_type == "authorization_revoked":
		_stop(conn, "revoked", _scalar(data.get("reason")) or "user_revoked")
	elif event_type == "authorization_expired":
		_stop(conn, "expired", _scalar(data.get("reason")) or "authorization_expired")
	elif event_type == "user_deleted":
		_purge(user_id)
		_stop(conn, "deleted", _scalar(data.get("reason")) or "account_deleted")
		conn.db_set("account_deleted_at", now_datetime())
		conn.db_set("email", None)
	elif event_type == "push_consent_changed":
		if conn.status in ("revoked", "expired", "deleted"):
			return
		enabled = bool(data.get("push_enabled"))
		conn.db_set("push_enabled", 1 if enabled else 0)
		conn.db_set("status_reason", None if enabled else "push_disabled")


def _stop(conn, status, reason):
	if conn.status == "deleted" and status != "deleted":
		return
	conn.db_set("status", status)
	conn.db_set("push_enabled", 0)
	conn.db_set("status_reason", reason)
	conn.db_set("status_changed_at", now_datetime())
	conn.db_set("expires_at", None)


def _store_glucose(conn, data, source_id=None):
	ms = data.get("glucoseDate")
	raw = data.get("glucoseDataMg")
	if not _is_number(ms) or not _is_scalar(raw):
		return None
	ms = str(int(float(ms)))
	user_id = conn.third_party_user_id
	dedup = f"{user_id}:{ms}"
	existing = frappe.db.get_value("CGM Reading", {"dedup_key": dedup}, "name")
	if existing:
		return existing
	mg = round(float(raw), 2) if _is_number(raw) else None
	when = _ms_to_system(ms)
	patient, company = _patient_and_company(conn)
	try:
		doc = frappe.get_doc(
			{
				"doctype": "CGM Reading",
				"patient": patient,
				"company": company,
				"connection": conn.name,
				"third_party_user_id": user_id,
				"glucose_mg": mg,
				"glucose_mg_raw": _clip(raw, 32),
				"trend": _clip(data.get("trend"), 16),
				"glucose_datetime": when,
				"glucose_date_ms": ms,
				"dedup_key": dedup,
				"emitter_sn": _clip(data.get("emitterSn"), 64),
				"wearing_record_id": _clip(data.get("wearingRecordId"), 140),
				"email_sha256": _payload_email_hash(data.get("email")),
				"source_id": cint(source_id) or None,
			}
		).insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		return frappe.db.get_value("CGM Reading", {"dedup_key": dedup}, "name")
	_note_device(conn, doc.emitter_sn, when)
	_raise_alerts(conn, doc)
	return doc.name


def _store_event(conn, data, action, source_id=None):
	action = str(action or "CREATE").upper()
	if action not in ("CREATE", "UPDATE", "DELETE"):
		action = "CREATE"
	created = data.get("eventDateCreate")
	if not _is_number(created):
		return None
	created = str(int(float(created)))
	user_id = conn.third_party_user_id
	dedup = f"{user_id}:{created}"
	existing_name = frappe.db.get_value("CGM Health Event", {"dedup_key": dedup}, "name")
	if action == "DELETE":
		if existing_name:
			frappe.db.set_value("CGM Health Event", existing_name, {"deleted": 1, "last_action": "DELETE"})
		return existing_name
	if action == "CREATE" and existing_name:
		return existing_name
	event_ms = data.get("eventDate")
	event_ms = str(int(float(event_ms))) if _is_number(event_ms) else created
	event_type = int(float(data.get("eventType"))) if _is_number(data.get("eventType")) else 0
	patient, company = _patient_and_company(conn)
	values = {
		"patient": patient,
		"company": company,
		"third_party_user_id": user_id,
		"event_type": event_type,
		"event_type_label": EVENT_TYPES.get(event_type, ""),
		"last_action": action,
		"event_datetime": _ms_to_system(event_ms),
		"event_date_ms": event_ms,
		"event_date_create_ms": created,
		"wearing_record_id": _clip(data.get("wearingRecordId"), 140),
		"event_note": _clip(data.get("eventNote"), 2000),
		"deleted": 0,
		"source_id": cint(source_id) or None,
	}
	items = _event_items(data.get("eventItems"))
	if existing_name:
		doc = frappe.get_doc("CGM Health Event", existing_name)
		doc.update(values)
		doc.set("items", [])
		for item in items:
			doc.append("items", item)
		doc.save(ignore_permissions=True)
		return doc.name
	try:
		doc = frappe.get_doc({"doctype": "CGM Health Event", "dedup_key": dedup, "items": items, **values})
		doc.insert(ignore_permissions=True)
		return doc.name
	except frappe.DuplicateEntryError:
		return frappe.db.get_value("CGM Health Event", {"dedup_key": dedup}, "name")


def _event_items(raw_items):
	if not isinstance(raw_items, list):
		return []
	known = {"name", "value", "unit", "mealSlot", "intakeUnit", "durationMinutes", "calibration"}
	rows = []
	for item in raw_items:
		if not isinstance(item, dict):
			continue
		extra = {key: value for key, value in item.items() if key not in known}
		rows.append(
			{
				"item_name": _clip(item.get("name"), 140),
				"value": _clip(item.get("value"), 64),
				"unit": _clip(item.get("unit"), 32),
				"meal_slot": _clip(item.get("mealSlot"), 32),
				"intake_unit": int(item["intakeUnit"]) if _is_number(item.get("intakeUnit")) else None,
				"duration_minutes": int(item["durationMinutes"]) if _is_number(item.get("durationMinutes")) else None,
				"calibration": 1 if item.get("calibration") else 0,
				"extra": json.dumps(extra) if extra else None,
			}
		)
	return rows


def _store_settings(conn, data):
	high = _line(data.get("bloodGlucoseHighLine"))
	low = _line(data.get("bloodGlucoseLowLine"))
	changed = (conn.high_line or None) != high or (conn.low_line or None) != low
	conn.db_set("high_line", high)
	conn.db_set("low_line", low)
	email_hash = _payload_email_hash(data.get("email"))
	if email_hash:
		conn.db_set("email_sha256", email_hash)
	if changed:
		_recompute_alerts(conn)


def _raise_alerts(conn, reading):
	if reading.glucose_mg is None:
		return
	mg = float(reading.glucose_mg)
	high = conn.high_line or None
	low = conn.low_line or None
	_one_alert(conn, reading, "high", high, high is not None and mg >= float(high))
	_one_alert(conn, reading, "low", low, low is not None and mg <= float(low))


def _one_alert(conn, reading, level, threshold, active):
	dedup = f"{conn.third_party_user_id}:{reading.glucose_date_ms}:{level}"
	existing = frappe.db.get_value("CGM Alert", {"dedup_key": dedup}, "name")
	if not active or threshold is None:
		if existing:
			frappe.delete_doc("CGM Alert", existing, ignore_permissions=True, force=1)
		return
	patient, company = _patient_and_company(conn)
	values = {
		"patient": patient,
		"company": company,
		"reading": reading.name,
		"level": level,
		"glucose_mg": reading.glucose_mg,
		"threshold": int(threshold),
		"glucose_datetime": reading.glucose_datetime,
		"third_party_user_id": conn.third_party_user_id,
		"glucose_date_ms": reading.glucose_date_ms,
	}
	if existing:
		frappe.db.set_value("CGM Alert", existing, values)
		return
	try:
		frappe.get_doc({"doctype": "CGM Alert", "dedup_key": dedup, **values}).insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		return


def _recompute_alerts(conn):
	frappe.db.delete("CGM Alert", {"third_party_user_id": conn.third_party_user_id})
	names = frappe.get_all(
		"CGM Reading",
		filters={"third_party_user_id": conn.third_party_user_id},
		pluck="name",
		limit_page_length=0,
	)
	for name in names:
		_raise_alerts(conn, frappe.get_doc("CGM Reading", name))


def _note_device(conn, emitter_sn, when):
	if not emitter_sn:
		return
	dedup = f"{conn.third_party_user_id}:{emitter_sn}"
	patient, company = _patient_and_company(conn)
	existing = frappe.db.get_value("CGM Device", {"dedup_key": dedup}, "name")
	if existing:
		frappe.db.set_value(
			"CGM Device",
			existing,
			{"last_seen": when, "patient": patient, "company": company},
		)
		return
	try:
		frappe.get_doc(
			{
				"doctype": "CGM Device",
				"patient": patient,
				"company": company,
				"third_party_user_id": conn.third_party_user_id,
				"emitter_sn": emitter_sn,
				"last_seen": when,
				"dedup_key": dedup,
			}
		).insert(ignore_permissions=True)
	except frappe.DuplicateEntryError:
		return


def _purge(user_id):
	for doctype in ("CGM Alert", "CGM Reading", "CGM Device", "CGM Health Event"):
		for name in frappe.get_all(doctype, filters={"third_party_user_id": user_id}, pluck="name", limit_page_length=0):
			frappe.delete_doc(doctype, name, ignore_permissions=True, force=1)


def _sync(settings):
	if not settings.clinical_db_name or not settings.auth_db_name:
		return {"ok": False, "error": "CGM database settings are empty"}
	clinical = _mysql(settings, "clinical")
	auth = _mysql(settings, "auth")
	app_key = _secret(settings, "laravel_app_key")
	try:
		connections = _sync_connections(auth, app_key)
		settings_rows = _sync_thresholds(clinical)
		readings = _sync_readings(clinical, settings)
		events = _sync_events(clinical, settings)
		devices = _sync_devices(clinical)
	finally:
		clinical.close()
		auth.close()
	settings.db_set("last_synced_on", now_datetime())
	frappe.db.commit()
	return {
		"ok": True,
		"connections": connections,
		"thresholds": settings_rows,
		"readings": readings,
		"events": events,
		"devices": devices,
		"last_reading_id": cint(settings.last_reading_id),
		"last_event_id": cint(settings.last_event_id),
	}


def _sync_connections(auth, app_key):
	count = 0
	with auth.cursor() as cursor:
		cursor.execute(
			"""
			select wellscreen_user_id, third_party_user_id, email, email_sha256, yuwell_user_uid,
			       access_token, refresh_token, token_type, expires_at, refresh_token_expires_at,
			       status, push_enabled, status_reason, authorized_at, status_changed_at, account_deleted_at
			from yuwell_connections
			"""
		)
		rows = cursor.fetchall()
	for row in rows:
		login_user = row.get("wellscreen_user_id")
		user_id = row.get("third_party_user_id") or login_user
		if not user_id:
			continue
		patient = _patient_for_user(login_user) or _patient_for_user(user_id)
		conn = _ensure_connection(user_id, patient, row.get("email"), login_user)
		conn.db_set("email_sha256", row.get("email_sha256"))
		conn.db_set("yuwell_user_uid", row.get("yuwell_user_uid"))
		conn.db_set("status", row.get("status") or "pending")
		conn.db_set("push_enabled", 1 if row.get("push_enabled") else 0)
		conn.db_set("status_reason", row.get("status_reason"))
		conn.db_set("token_type", row.get("token_type") or "Bearer")
		conn.db_set("expires_at", row.get("expires_at"))
		conn.db_set("refresh_token_expires_at", row.get("refresh_token_expires_at"))
		conn.db_set("authorized_at", row.get("authorized_at"))
		conn.db_set("status_changed_at", row.get("status_changed_at"))
		conn.db_set("account_deleted_at", row.get("account_deleted_at"))
		access = _laravel_decrypt(row.get("access_token"), app_key)
		refresh = _laravel_decrypt(row.get("refresh_token"), app_key)
		if access or refresh:
			conn.reload()
			if access:
				conn.access_token = access
			if refresh:
				conn.refresh_token = refresh
			conn.save(ignore_permissions=True)
		count += 1
	return count


def _sync_thresholds(clinical):
	count = 0
	with clinical.cursor() as cursor:
		cursor.execute(
			"select third_party_user_id, wellscreen_user_id, email_sha256, high_line, low_line from user_settings"
		)
		rows = cursor.fetchall()
	for row in rows:
		user_id = row.get("third_party_user_id")
		conn = _connection_by_user(user_id) if user_id else None
		if not conn:
			conn = _ensure_connection(user_id, _patient_for_user(row.get("wellscreen_user_id")), None)
		_store_settings(
			conn,
			{
				"bloodGlucoseHighLine": row.get("high_line"),
				"bloodGlucoseLowLine": row.get("low_line"),
				"email": row.get("email_sha256"),
			},
		)
		count += 1
	return count


def _sync_readings(clinical, settings):
	last_id = cint(settings.last_reading_id)
	imported = 0
	with clinical.cursor() as cursor:
		cursor.execute(
			"""
			select id, third_party_user_id, wellscreen_user_id, email_sha256, wearing_record_id,
			       emitter_sn, glucose_mg, glucose_mg_raw, trend, glucose_date
			from glucose_readings
			where id > %s
			order by id
			limit 500
			""",
			(last_id,),
		)
		rows = cursor.fetchall()
	max_id = last_id
	for row in rows:
		max_id = max(max_id, int(row["id"]))
		user_id = row.get("third_party_user_id") or row.get("wellscreen_user_id")
		conn = _connection_by_user(user_id) if user_id else None
		if not conn:
			conn = _ensure_connection(user_id, _patient_for_user(row.get("wellscreen_user_id")), None)
		raw = row.get("glucose_mg_raw")
		if raw in (None, ""):
			raw = row.get("glucose_mg")
		_store_glucose(
			conn,
			{
				"glucoseDate": row.get("glucose_date"),
				"glucoseDataMg": raw,
				"trend": row.get("trend"),
				"emitterSn": row.get("emitter_sn"),
				"wearingRecordId": row.get("wearing_record_id"),
				"email": row.get("email_sha256"),
			},
			source_id=row.get("id"),
		)
		imported += 1
	if max_id != last_id:
		settings.db_set("last_reading_id", max_id)
	return imported


def _sync_events(clinical, settings):
	last_id = cint(settings.last_event_id)
	with clinical.cursor() as cursor:
		cursor.execute(
			"""
			select id, third_party_user_id, wellscreen_user_id, wearing_record_id, event_type,
			       event_date, event_date_create, event_note, last_action, deleted_at
			from health_events
			where id > %s
			order by id
			limit 300
			""",
			(last_id,),
		)
		rows = cursor.fetchall()
		event_ids = [row["id"] for row in rows]
		items_by_event = {}
		if event_ids:
			marks = ", ".join(["%s"] * len(event_ids))
			cursor.execute(
				f"""
				select health_event_id, name, value, unit, meal_slot, intake_unit,
				       duration_minutes, calibration, extra
				from health_event_items
				where health_event_id in ({marks})
				""",
				event_ids,
			)
			for item in cursor.fetchall():
				items_by_event.setdefault(item["health_event_id"], []).append(item)
	max_id = last_id
	count = 0
	for row in rows:
		max_id = max(max_id, int(row["id"]))
		user_id = row.get("third_party_user_id") or row.get("wellscreen_user_id")
		conn = _connection_by_user(user_id) if user_id else None
		if not conn:
			conn = _ensure_connection(user_id, _patient_for_user(row.get("wellscreen_user_id")), None)
		action = "DELETE" if row.get("deleted_at") else (row.get("last_action") or "CREATE")
		payload_items = []
		for item in items_by_event.get(row["id"], []):
			extra = item.get("extra")
			if isinstance(extra, str):
				try:
					extra = json.loads(extra)
				except json.JSONDecodeError:
					extra = {}
			if not isinstance(extra, dict):
				extra = {}
			payload_items.append(
				{
					"name": item.get("name"),
					"value": item.get("value"),
					"unit": item.get("unit"),
					"mealSlot": item.get("meal_slot"),
					"intakeUnit": item.get("intake_unit"),
					"durationMinutes": item.get("duration_minutes"),
					"calibration": item.get("calibration"),
					**extra,
				}
			)
		_store_event(
			conn,
			{
				"eventType": row.get("event_type"),
				"eventDate": row.get("event_date"),
				"eventDateCreate": row.get("event_date_create"),
				"eventNote": row.get("event_note"),
				"wearingRecordId": row.get("wearing_record_id"),
				"eventItems": payload_items,
			},
			action,
			source_id=row.get("id"),
		)
		count += 1
	if max_id != last_id:
		settings.db_set("last_event_id", max_id)
	return count


def _sync_devices(clinical):
	with clinical.cursor() as cursor:
		cursor.execute(
			"select third_party_user_id, wellscreen_user_id, emitter_sn, last_seen_at from glucose_devices"
		)
		rows = cursor.fetchall()
	count = 0
	for row in rows:
		user_id = row.get("third_party_user_id") or row.get("wellscreen_user_id")
		emitter = row.get("emitter_sn")
		if not user_id or not emitter:
			continue
		conn = _connection_by_user(user_id) or _ensure_connection(
			user_id, _patient_for_user(row.get("wellscreen_user_id")), None
		)
		when = row.get("last_seen_at") or now_datetime()
		_note_device(conn, emitter, when)
		count += 1
	return count


def _mysql(settings, prefix):
	import pymysql

	return pymysql.connect(
		host=settings.get(f"{prefix}_db_host") or "127.0.0.1",
		port=cint(settings.get(f"{prefix}_db_port")) or 3306,
		user=settings.get(f"{prefix}_db_user") or "",
		password=_secret(settings, f"{prefix}_db_password"),
		database=settings.get(f"{prefix}_db_name") or "",
		charset="utf8mb4",
		cursorclass=pymysql.cursors.DictCursor,
		connect_timeout=8,
		read_timeout=60,
	)


def _apply_env(doc, env, overwrite):
	mapping = {
		"api_base": "YUWELL_API_BASE",
		"client_id": "YUWELL_CLIENT_ID",
		"client_secret": "YUWELL_CLIENT_SECRET",
		"redirect_url": "YUWELL_REDIRECT_URL",
		"callback_url": "YUWELL_CALLBACK_URL",
		"public_url": "YUWELL_PUBLIC_URL",
		"webhook_secret": "YUWELL_WEBHOOK_SECRET",
		"webhook_auth_token": "YUWELL_WEBHOOK_AUTH_TOKEN",
		"refresh_token_ttl_days": "YUWELL_REFRESH_TOKEN_TTL_DAYS",
		"clinical_db_host": "YUWELL_CLINICAL_DB_HOST",
		"clinical_db_port": "YUWELL_CLINICAL_DB_PORT",
		"clinical_db_name": "YUWELL_CLINICAL_DB_DATABASE",
		"clinical_db_user": "YUWELL_CLINICAL_DB_USERNAME",
		"clinical_db_password": "YUWELL_CLINICAL_DB_PASSWORD",
		"auth_db_host": "YUWELL_AUTH_DB_HOST",
		"auth_db_port": "YUWELL_AUTH_DB_PORT",
		"auth_db_name": "YUWELL_AUTH_DB_DATABASE",
		"auth_db_user": "YUWELL_AUTH_DB_USERNAME",
		"auth_db_password": "YUWELL_AUTH_DB_PASSWORD",
		"laravel_app_key": "APP_KEY",
	}
	for field, key in mapping.items():
		value = env.get(key)
		if value in (None, ""):
			continue
		if doc.get(field) and not cint(overwrite):
			continue
		doc.set(field, value)
	if not doc.clinical_db_host:
		doc.clinical_db_host = "127.0.0.1"
	if not doc.auth_db_host:
		doc.auth_db_host = "127.0.0.1"
	doc.enabled = 1
	doc.sync_enabled = 1


def _parse_env(text):
	parsed = {}
	for line in text.splitlines():
		line = line.strip()
		if not line or line.startswith("#"):
			continue
		if line.startswith("export "):
			line = line[7:]
		if "=" not in line:
			continue
		key, value = line.split("=", 1)
		value = value.strip()
		if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
			value = value[1:-1]
		parsed[key.strip()] = value
	return parsed


def _laravel_decrypt(payload, app_key):
	if not payload or not app_key or not isinstance(payload, str):
		return None
	try:
		key = app_key[7:] if app_key.startswith("base64:") else app_key
		key = base64.b64decode(key) if app_key.startswith("base64:") else key.encode("utf-8")
		data = json.loads(base64.b64decode(payload))
		iv = base64.b64decode(data["iv"])
		value = base64.b64decode(data["value"])
		mac = hmac.new(key, (data["iv"] + data["value"]).encode("utf-8"), hashlib.sha256).hexdigest()
		if not hmac.compare_digest(mac, data.get("mac") or ""):
			return None
		from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

		decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
		plain = decryptor.update(value) + decryptor.finalize()
		pad = plain[-1]
		if pad < 1 or pad > 16:
			return None
		plain = plain[:-pad]
		return _php_string(plain)
	except Exception:
		return None


def _php_string(raw):
	if raw.startswith(b"s:"):
		header, _, rest = raw.partition(b':"')
		length = int(header[2:])
		return rest[:length].decode("utf-8")
	if raw.startswith(b"N;"):
		return None
	return raw.decode("utf-8")


def _settings():
	try:
		return frappe.get_doc("CGM Settings")
	except frappe.DoesNotExistError:
		doc = frappe.new_doc("CGM Settings")
		doc.insert(ignore_permissions=True)
		return doc


def _secret(doc, field):
	if not doc or not doc.get(field):
		return ""
	try:
		return doc.get_password(field, raise_exception=False) or ""
	except Exception:
		return ""


def _public_settings(doc):
	return {
		"ok": True,
		"enabled": cint(doc.enabled),
		"api_base": doc.api_base,
		"client_id": doc.client_id,
		"redirect_url": doc.redirect_url,
		"callback_url": doc.callback_url,
		"public_url": doc.public_url,
		"has_client_secret": bool(_secret(doc, "client_secret")),
		"has_webhook_secret": bool(_secret(doc, "webhook_secret")),
		"clinical_db_name": doc.clinical_db_name,
		"auth_db_name": doc.auth_db_name,
		"frappe_webhook_path": doc.frappe_webhook_path,
		"frappe_oauth_callback": doc.frappe_oauth_callback,
	}


def _record_filters(patient, conn=None):
	conn = conn if conn is not None else _connection_for_patient(patient)
	if conn and conn.third_party_user_id:
		return {"third_party_user_id": conn.third_party_user_id}
	return {"patient": patient}


def _dashboard_payload(conn):
	user_id = conn.third_party_user_id if conn else None
	readings = []
	if user_id:
		newest = frappe.get_all(
			"CGM Reading",
			filters={"third_party_user_id": user_id},
			fields=["glucose_datetime"],
			order_by="glucose_datetime desc",
			limit_page_length=1,
			ignore_permissions=True,
		)
		if newest and newest[0].glucose_datetime:
			since = add_to_date(get_datetime(newest[0].glucose_datetime), days=-7)
			readings = frappe.get_all(
				"CGM Reading",
				filters={"third_party_user_id": user_id, "glucose_datetime": [">=", since]},
				fields=["glucose_mg", "trend", "glucose_datetime", "emitter_sn"],
				order_by="glucose_datetime asc",
				limit_page_length=3500,
				ignore_permissions=True,
			)
	events = []
	alerts = []
	devices = []
	if user_id:
		events = frappe.get_all(
			"CGM Health Event",
			filters={"third_party_user_id": user_id, "deleted": 0},
			fields=["name", "event_type", "event_type_label", "event_datetime", "event_note"],
			order_by="event_datetime desc",
			limit_page_length=40,
			ignore_permissions=True,
		)
		alerts = frappe.get_all(
			"CGM Alert",
			filters={"third_party_user_id": user_id},
			fields=["level", "glucose_mg", "threshold", "glucose_datetime"],
			order_by="glucose_datetime desc",
			limit_page_length=20,
			ignore_permissions=True,
		)
		devices = frappe.get_all(
			"CGM Device",
			filters={"third_party_user_id": user_id},
			fields=["emitter_sn", "last_seen"],
			order_by="last_seen desc",
			ignore_permissions=True,
		)
	high = _line(conn.high_line) if conn else None
	low = _line(conn.low_line) if conn else None
	shaped = [_reading_point(row) for row in readings]
	return {
		"connection": None
		if not conn
		else {
			"status": conn.status,
			"pushEnabled": bool(cint(conn.push_enabled)),
			"yuwellUserUid": conn.yuwell_user_uid or None,
			"connectedAt": _iso(conn.authorized_at),
			"statusReason": conn.status_reason,
			"reconnectRequired": conn.status == "reauth_required",
			"refreshTokenExpiresAt": _iso(conn.refresh_token_expires_at),
		},
		"settings": None if not conn else {"high": high, "low": low},
		"latest": shaped[-1] if shaped else None,
		"readings": shaped,
		"events": [_event_point(row) for row in events],
		"alerts": [
			{
				"level": row.level,
				"mgDl": float(row.glucose_mg) if row.glucose_mg is not None else None,
				"threshold": row.threshold,
				"measuredAt": _iso(row.glucose_datetime),
			}
			for row in alerts
		],
		"devices": [
			{"emitterSn": row.emitter_sn, "lastSeenAt": _iso(row.last_seen)} for row in devices
		],
	}


def _reading_point(row):
	mg = float(row.glucose_mg) if row.glucose_mg is not None else None
	return {
		"mgDl": mg,
		"mmol": None if mg is None else round(mg / 18.0182, 1),
		"trend": row.trend,
		"measuredAt": _iso(row.glucose_datetime),
		"emitterSn": row.emitter_sn,
	}


def _event_point(row):
	items = frappe.get_all(
		"CGM Health Event Item",
		filters={"parent": row.name, "parenttype": "CGM Health Event"},
		fields=["item_name", "value", "unit", "meal_slot", "intake_unit", "duration_minutes", "calibration"],
		ignore_permissions=True,
	)
	try:
		type_label = row.event_type_label or EVENT_TYPES.get(int(row.event_type))
	except (TypeError, ValueError):
		type_label = row.event_type_label
	return {
		"type": row.event_type,
		"typeLabel": type_label,
		"occurredAt": _iso(row.event_datetime),
		"note": row.event_note,
		"items": [
			{
				"name": item.item_name,
				"value": item.value,
				"unit": item.unit,
				"mealSlot": item.meal_slot,
				"intakeUnit": item.intake_unit,
				"durationMinutes": item.duration_minutes,
				"calibration": item.calibration,
			}
			for item in items
		],
	}


def _iso(value):
	if not value:
		return None
	moment = get_datetime(value)
	from frappe.utils import get_system_timezone
	from zoneinfo import ZoneInfo

	zone = ZoneInfo(get_system_timezone() or "UTC")
	return moment.replace(tzinfo=zone).isoformat()


def _public_connection(conn):
	if not conn:
		return None
	return {
		"name": conn.name,
		"status": conn.status,
		"push_enabled": cint(conn.push_enabled),
		"high_line": conn.high_line,
		"low_line": conn.low_line,
		"authorized_at": conn.authorized_at,
		"status_reason": conn.status_reason,
	}


def _own_patient(patient):
	from healthcare.healthcare.wellscreen import _require, _restrict_patient_arg

	patient = _restrict_patient_arg(patient)
	_require(("patient", patient))
	return patient


def _patient_email(patient):
	user_id, email = frappe.db.get_value("Patient", patient, ["user_id", "email"]) or (None, None)
	for value in (user_id, email):
		if value and "@" in str(value):
			return str(value).strip()
	return None


def _third_party_id(patient, email):
	user_id = frappe.db.get_value("Patient", patient, "user_id")
	return user_id or email


def _patient_for_user(user_id):
	if not user_id:
		return None
	return (
		frappe.db.get_value("Patient", {"user_id": user_id}, "name")
		or frappe.db.get_value("Patient", {"email": user_id}, "name")
		or (user_id if frappe.db.exists("Patient", user_id) else None)
	)


def _patient_and_company(conn):
	patient = conn.patient or _patient_for_user(conn.third_party_user_id) or _patient_for_user(conn.user)
	company = conn.company
	if patient and not company:
		company = frappe.db.get_value("Patient", patient, "company")
	if patient and patient != conn.patient:
		conn.db_set("patient", patient)
	if company and company != conn.company:
		conn.db_set("company", company)
	return patient, company


def _connection_for_patient(patient):
	if not patient:
		return None
	name = frappe.db.get_value("CGM Connection", {"patient": patient}, "name")
	if name:
		return frappe.get_doc("CGM Connection", name)
	user_id, email = frappe.db.get_value("Patient", patient, ["user_id", "email"]) or (None, None)
	for field, value in (
		("user", user_id),
		("email", email),
		("email", user_id),
		("third_party_user_id", user_id),
		("third_party_user_id", email),
	):
		if not value:
			continue
		name = frappe.db.get_value("CGM Connection", {field: value}, "name")
		if name:
			return frappe.get_doc("CGM Connection", name)
	return None


def _connection_for_login(user=None):
	user = user or frappe.session.user
	if not user or user in ("Guest", "Administrator"):
		return None
	for field in ("user", "email", "third_party_user_id"):
		name = frappe.db.get_value("CGM Connection", {field: user}, "name")
		if name:
			return frappe.get_doc("CGM Connection", name)
	patient = _patient_for_user(user)
	return _connection_for_patient(patient) if patient else None


def _connection_by_user(user_id):
	if not user_id:
		return None
	name = frappe.db.get_value("CGM Connection", {"third_party_user_id": user_id}, "name")
	return frappe.get_doc("CGM Connection", name) if name else None


def _login_user(login_user, user_id):
	for value in (login_user, user_id):
		if value and frappe.db.exists("User", value):
			return value
	return None


def _ensure_connection(user_id, patient, email, login_user=None):
	conn = _connection_by_user(user_id)
	login = _login_user(login_user, user_id)
	if conn:
		if patient and not conn.patient:
			conn.db_set("patient", patient)
		if email and not conn.email:
			conn.db_set("email", email)
		if login and conn.user != login:
			conn.db_set("user", login)
		if patient and not conn.company:
			company = frappe.db.get_value("Patient", patient, "company")
			if company:
				conn.db_set("company", company)
		if patient:
			assign_patient_records(conn)
		return conn
	company = frappe.db.get_value("Patient", patient, "company") if patient else None
	doc = frappe.get_doc(
		{
			"doctype": "CGM Connection",
			"patient": patient,
			"company": company,
			"user": login,
			"email": email,
			"email_sha256": hashlib.sha256(email.strip().encode("utf-8")).hexdigest() if email else None,
			"third_party_user_id": user_id,
			"status": "pending",
			"push_enabled": 1,
		}
	)
	doc.insert(ignore_permissions=True)
	if patient:
		assign_patient_records(doc)
	return doc


def assign_patient_records(conn):
	"""Copy the connection's patient onto readings, devices, events, and alerts."""
	patient = conn.patient
	user_id = conn.third_party_user_id
	if not patient or not user_id:
		return 0
	company = conn.company or frappe.db.get_value("Patient", patient, "company")
	updated = 0
	for doctype in ("CGM Reading", "CGM Device", "CGM Health Event", "CGM Alert"):
		meta = frappe.get_meta(doctype)
		values = {"patient": patient}
		if company and meta.has_field("company"):
			values["company"] = company
		if conn.name and meta.has_field("connection"):
			values["connection"] = conn.name
		frappe.db.set_value(
			doctype,
			{"third_party_user_id": user_id},
			values,
			update_modified=False,
		)
		updated += 1
	return updated


def _accepts(conn):
	return (
		cint(conn.push_enabled)
		and not conn.account_deleted_at
		and conn.status in ("active", "linking", "reauth_required")
	)


def _payload_user(payload):
	data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
	return _scalar(data.get("third_party_user_id"))


def _payload_email_hash(value):
	if not isinstance(value, str):
		return None
	value = value.strip().lower()
	if len(value) == 64 and all(char in "0123456789abcdef" for char in value):
		return value
	return None


def _oauth_error(error):
	return {
		"access_denied": "Authorization was cancelled.",
		"invalid_signature": "Yuwell rejected the authorization signature. Check the client secret and the registered redirect URL.",
		"invalid_grant": "The authorization code was rejected. Start the connection again.",
		"invalid_client": "Yuwell does not recognize this application.",
		"pkce_required": "Yuwell rejected the PKCE check. Start the connection again.",
		"invalid_pkce_method": "Yuwell rejected the PKCE check. Start the connection again.",
	}.get(error, "Yuwell authorization did not complete.")


def _pkce_verifier():
	alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
	return "".join(secrets.choice(alphabet) for _ in range(64))


def _ms_to_system(ms):
	from frappe.utils.data import convert_utc_to_system_timezone

	utc = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).replace(tzinfo=None)
	local = convert_utc_to_system_timezone(utc)
	return local.replace(tzinfo=None)


def _clip(value, length):
	if value is None:
		return None
	text = str(value).strip()
	return text[:length] if text else None


def _line(value):
	if not _is_number(value):
		return None
	number = int(float(value))
	return number or None


def _is_number(value):
	if isinstance(value, bool) or value is None or value == "":
		return False
	try:
		float(value)
	except (TypeError, ValueError):
		return False
	return True


def _is_scalar(value):
	return isinstance(value, (str, int, float)) and not isinstance(value, bool)


def _scalar(value):
	if _is_scalar(value) and str(value).strip():
		return str(value).strip()
	return None
