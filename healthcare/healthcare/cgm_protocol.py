# Copyright (c) 2026, healthcare and contributors
# For license information, please see license.txt

"""YuwellCerHub signing. Values are signed decoded, then URL-encoded separately."""

import base64
import hashlib
import hmac
from urllib.parse import quote

EVENT_TYPES = {
	1: "Exercise",
	2: "Diet",
	3: "Oral medication",
	4: "Basal insulin",
	5: "Bolus insulin",
	6: "GLP-1RA",
	7: "Fingertip blood",
	8: "Calibration",
}


def b64url(raw):
	return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def signing_string(client_id, redirect_url, state, third_party_user_id, email=None, code_challenge=None):
	parts = [
		"responseType=code",
		f"clientId={client_id}",
		f"redirectUrl={redirect_url}",
		f"state={state}",
	]
	if email:
		parts.append(f"email={email}")
	parts.append(f"thirdPartyUserId={third_party_user_id}")
	if code_challenge:
		parts.append(f"codeChallenge={code_challenge}")
		parts.append("codeChallengeMethod=S256")
	return "&".join(parts)


def sign(signing, client_secret):
	digest = hmac.new(client_secret.encode("utf-8"), signing.encode("utf-8"), hashlib.sha256).digest()
	return b64url(digest)


def code_challenge(verifier):
	return b64url(hashlib.sha256(verifier.encode("utf-8")).digest())


def authorize_url(api_base, client_id, client_secret, redirect_url, state, third_party_user_id, email, verifier):
	challenge = code_challenge(verifier)
	signing = signing_string(
		client_id, redirect_url, state, third_party_user_id, email=email, code_challenge=challenge
	)
	pairs = [
		("responseType", "code"),
		("clientId", client_id),
		("redirectUrl", redirect_url),
		("state", state),
		("sig", sign(signing, client_secret)),
		("email", email),
		("thirdPartyUserId", third_party_user_id),
		("codeChallenge", challenge),
		("codeChallengeMethod", "S256"),
	]
	query = "&".join(f"{quote(key, safe='')}={quote(value, safe='')}" for key, value in pairs)
	return f"{api_base.rstrip('/')}/#/login?{query}"


def webhook_signature(raw_body, webhook_secret):
	if isinstance(raw_body, str):
		raw_body = raw_body.encode("utf-8")
	return hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def signature_matches(raw_body, provided, webhook_secret):
	if not webhook_secret or not provided:
		return False
	expected = webhook_signature(raw_body, webhook_secret)
	given = provided.strip().lower()
	if len(given) != len(expected):
		return False
	return hmac.compare_digest(expected, given)


def auth_token_matches(authorization, expected):
	if not expected:
		return True
	if not authorization or not authorization.startswith("Bearer "):
		return False
	given = authorization[7:]
	if len(given) != len(expected):
		return False
	return hmac.compare_digest(expected, given)


def self_check():
	signing = signing_string(
		"test_client_dev_002",
		"https://httpbin.org/get",
		"12345",
		"02_01",
		email="droh4386@hotmail.com",
		code_challenge="mUsun_MMJb8zLYxgpdrzKL0nvlly6vJSSQcxTe-y_oI",
	)
	expected = (
		"responseType=code&clientId=test_client_dev_002&redirectUrl=https://httpbin.org/get"
		"&state=12345&email=droh4386@hotmail.com&thirdPartyUserId=02_01"
		"&codeChallenge=mUsun_MMJb8zLYxgpdrzKL0nvlly6vJSSQcxTe-y_oI&codeChallengeMethod=S256"
	)
	if signing != expected:
		raise AssertionError(signing)
	# HMAC of the guide's signing string with the fixed secret "test-secret".
	if sign(signing, "test-secret") != "9DiFgHI7PUaD3w4VsJT6W1lunNFI6JK3ioGDggj_fIs":
		raise AssertionError("signature")
	if code_challenge("verifier-value") != "GPXfFfmq30W8w5PWMLNtzZR2q9pxnxZ4FkY2A8xIsF4":
		raise AssertionError("pkce")
	body = b'{"type":"glucose_data"}'
	digest = webhook_signature(body, "hook-secret")
	if not signature_matches(body, digest, "hook-secret"):
		raise AssertionError("webhook signature")
	if signature_matches(body, digest, "other"):
		raise AssertionError("webhook accepted the wrong secret")
	if not auth_token_matches(None, ""):
		raise AssertionError("empty auth token should pass")
	if auth_token_matches("Bearer no", "yes"):
		raise AssertionError("auth token mismatch")
	url = authorize_url(
		"https://anyapi-sg-test.yuwell-poctech.com/cerhub",
		"test_client_dev_002",
		"test-secret",
		"https://httpbin.org/get",
		"12345",
		"02_01",
		"droh4386@hotmail.com",
		"verifier-value",
	)
	if "/#/login?" not in url or "redirectUrl=https%3A%2F%2Fhttpbin.org%2Fget" not in url:
		raise AssertionError(url)
	if "email=droh4386%40hotmail.com" not in url:
		raise AssertionError(url)
	return True


if __name__ == "__main__":
	self_check()
	print("ok")
