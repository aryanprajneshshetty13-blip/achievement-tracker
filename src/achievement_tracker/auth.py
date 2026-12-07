"""Offline authentication utilities: email validation, salted scrypt passwords, HMAC cookies, and rate limiting."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlparse

from fastapi import Request

SESSION_COOKIE_NAME = "at_session"
DEFAULT_SESSION_TTL_SECONDS = 12 * 3600
REMEMBER_SESSION_TTL_SECONDS = 7 * 24 * 3600

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
_DUMMY_SALT = b"achievement_tracker_constant_time_dummy_salt"

_LOCAL_PART_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}$")
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_TLD_RE = re.compile(r"^[A-Za-z]{2,24}$")
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{16,96}$")


def validate_email(raw_email: str) -> str:
    """Validate and normalize an email address strictly; raise ValueError on unsafe/invalid input."""
    if not isinstance(raw_email, str):
        raise ValueError("Email must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_email):
        raise ValueError("Email contains invalid control characters.")

    cleaned = raw_email.strip()
    if not cleaned or len(cleaned) > 254 or any(ch.isspace() for ch in cleaned):
        raise ValueError("Enter a valid email address (max 254 characters, no spaces).")
    if cleaned.count("@") != 1:
        raise ValueError("Enter a valid email address.")

    local_part, domain = cleaned.split("@", 1)
    if (
        not _LOCAL_PART_RE.fullmatch(local_part)
        or local_part.startswith(".")
        or local_part.endswith(".")
        or ".." in local_part
    ):
        raise ValueError("Email username portion is invalid.")

    domain_l = domain.lower()
    if len(domain_l) < 3 or len(domain_l) > 253 or "." not in domain_l or ".." in domain_l:
        raise ValueError("Email domain is invalid.")
    try:
        ipaddress.ip_address(domain_l)
        raise ValueError("IP-literal email domains are not allowed.")
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise

    labels = domain_l.split(".")
    if len(labels) < 2 or any(not _DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
        raise ValueError("Email domain contains invalid characters.")
    if not _TLD_RE.fullmatch(labels[-1]):
        raise ValueError("Email domain must end with a valid top-level domain.")

    return f"{local_part.lower()}@{domain_l}"


def validate_display_name(raw_name: str) -> str:
    """Validate and sanitize a player's account display name (2-48 chars, no control chars)."""
    if not isinstance(raw_name, str):
        raise ValueError("Display name must be text.")
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", raw_name).strip()
    if len(cleaned) < 2 or len(cleaned) > 48:
        raise ValueError("Display name must be between 2 and 48 characters.")
    return cleaned


def validate_password_policy(password: str) -> str:
    """Enforce password length (8-128 chars) and reject null bytes/blank inputs."""
    if not isinstance(password, str):
        raise ValueError("Password must be text.")
    if "\x00" in password:
        raise ValueError("Password contains unsupported control characters.")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters long.")
    if len(password) > 128:
        raise ValueError("Password must not exceed 128 characters.")
    if not password.strip() or len(set(password)) < 2:
        raise ValueError("Choose a stronger password with mixed characters.")
    return password


def hash_password(password: str) -> str:
    """Compute a salted scrypt password hash string suitable for SQLite storage."""
    validate_password_policy(password)
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${dk_b64}"


def burn_dummy_scrypt(password: str) -> None:
    """Run scrypt on missing-user login checks to equalize verification timing."""
    candidate = password[:128].encode("utf-8", errors="ignore")
    hashlib.scrypt(
        candidate,
        salt=_DUMMY_SALT,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )


def verify_password(password: str, encoded_hash: str) -> bool:
    """Verify password against an encoded salted scrypt hash in constant time."""
    if not isinstance(password, str) or not encoded_hash or len(password) > 128 or "\x00" in password:
        burn_dummy_scrypt("")
        return False
    parts = encoded_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        burn_dummy_scrypt(password)
        return False
    try:
        n_cost = int(parts[1])
        r_cost = int(parts[2])
        p_cost = int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"), validate=True)
        expected_dk = base64.b64decode(parts[5].encode("ascii"), validate=True)
        computed_dk = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n_cost,
            r=r_cost,
            p=p_cost,
            dklen=len(expected_dk),
        )
    except (ValueError, TypeError, OverflowError):
        burn_dummy_scrypt(password)
        return False
    return hmac.compare_digest(computed_dk, expected_dk)


def sign_session_id(session_id: str, secret_key: bytes) -> str:
    """Create `<session_id>.<hmac_sha256>` cookie value."""
    sig = hmac.new(secret_key, session_id.encode("ascii"), "sha256").hexdigest()
    return f"{session_id}.{sig}"


def verify_signed_session_cookie(cookie_value: str | None, secret_key: bytes) -> str | None:
    """Validate HMAC signature and return the verified session_id or None."""
    if not cookie_value or "." not in cookie_value or len(cookie_value) > 256:
        return None
    session_id, _, supplied_sig = cookie_value.partition(".")
    if not _SAFE_SESSION_ID_RE.fullmatch(session_id) or len(supplied_sig) != 64:
        return None
    expected_sig = hmac.new(secret_key, session_id.encode("ascii"), "sha256").hexdigest()
    if not hmac.compare_digest(expected_sig, supplied_sig.lower()):
        return None
    return session_id


def sanitize_public_user(user_row: dict) -> dict:
    """Return a safe user profile dictionary omitting sensitive hashes."""
    return {
        "id": int(user_row["id"]),
        "email": str(user_row["email"]),
        "display_name": str(user_row["display_name"]),
        "role": str(user_row.get("role") or "player"),
        "created_at": str(user_row.get("created_at") or ""),
        "last_login_at": str(user_row.get("last_login_at") or ""),
    }


def is_safe_same_origin(request: Request) -> bool:
    """Validate browser Origin/Sec-Fetch-Site headers on state-changing routes."""
    sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sec_fetch_site == "cross-site":
        return False

    origin = (request.headers.get("origin") or "").strip()
    if not origin or origin.lower() == "null":
        return sec_fetch_site != "cross-site" and origin.lower() != "null"

    parsed_origin = urlparse(origin)
    origin_host = (parsed_origin.hostname or "").lower()
    origin_port = parsed_origin.port
    req_host_header = (request.headers.get("host") or "").strip().lower()
    if not origin_host or not req_host_header:
        return False

    req_hostname, _, req_port_str = req_host_header.partition(":")
    if req_host_header.startswith("[") and "]" in req_host_header:
        req_hostname = req_host_header.split("]", 1)[0].lstrip("[")
        rest = req_host_header.split("]", 1)[1]
        req_port_str = rest.lstrip(":") if rest.startswith(":") else ""

    loopbacks = {"127.0.0.1", "localhost", "::1"}
    host_matches = origin_host == req_hostname or (origin_host in loopbacks and req_hostname in loopbacks)
    if not host_matches:
        return False

    if req_port_str.isdigit() and origin_port is not None:
        return int(req_port_str) == origin_port
    return True


class LoginRateLimiter:
    """Thread-safe sliding-window login failure limiter blocking brute-force attempts."""

    def __init__(
        self,
        *,
        window_seconds: int = 300,
        max_account_failures: int = 6,
        max_ip_failures: int = 20,
    ) -> None:
        self._window = max(10, int(window_seconds))
        self._max_account = max(1, int(max_account_failures))
        self._max_ip = max(1, int(max_ip_failures))
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self._window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()

    def check_blocked_seconds(self, client_ip: str, email: str) -> int:
        now = time.monotonic()
        keys = (f"ip:{client_ip}", f"acct:{client_ip}:{email}")
        limits = (self._max_ip, self._max_account)
        with self._lock:
            wait = 0
            for key, limit in zip(keys, limits):
                bucket = self._failures.get(key)
                if not bucket:
                    continue
                self._prune(bucket, now)
                if len(bucket) >= limit:
                    remaining = int(max(1, round((bucket[0] + self._window) - now)))
                    wait = max(wait, remaining)
            return wait

    def record_failure(self, client_ip: str, email: str) -> None:
        now = time.monotonic()
        with self._lock:
            for key in (f"ip:{client_ip}", f"acct:{client_ip}:{email}"):
                bucket = self._failures[key]
                self._prune(bucket, now)
                bucket.append(now)

    def record_success(self, client_ip: str, email: str) -> None:
        with self._lock:
            self._failures.pop(f"acct:{client_ip}:{email}", None)
