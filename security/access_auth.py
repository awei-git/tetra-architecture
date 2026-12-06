"""Origin-side Cloudflare Access verification with bounded, fail-closed key refresh.

Only operator-configured human subject IDs grant access. Email and other identity
headers are never authority. Reuse one verifier per app process: its refresh
cooldown is shared by every token/key ID, including failed refreshes. Multiple
processes have separate caches. Signature/registered-claim verification uses
PyJWT[crypto]; no token-supplied key or URL is trusted.
"""

import json
import math
import re
import threading
import time
from collections.abc import Collection

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey


_TEAM_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com\Z")
_MAX_TOKEN_BYTES = 16_384
_MAX_JWKS_BYTES = 65_536
_MAX_JWKS_KEYS = 16
_UNTRUSTED_KEY_HEADERS = {"jku", "jwk", "x5u", "x5c", "crit", "b64"}


class AccessDenied(Exception):
    """Stable public failure; do not expose token, identity or upstream details."""

    def __init__(self):
        super().__init__("access_denied")


def _identifier(value, maximum=256):
    return (isinstance(value, str) and 0 < len(value) <= maximum
            and value.isascii() and all(33 <= ord(char) <= 126 for char in value))


def _duration(value, minimum, maximum):
    return (type(value) in (int, float) and minimum <= value <= maximum
            and math.isfinite(value))


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate_json_key")
        result[name] = value
    return result


class AccessVerifier:
    """Verify Access application tokens, returning None and no identity on success.

    team_domain is the bare lowercase TEAM.cloudflareaccess.com hostname, with
    no scheme, path, port, or suffix. NumericDate claims must be integer seconds.
    transport/monotonic are dependency-injection seams for offline tests only.
    A new signing kid may be denied until the global refresh cooldown elapses.
    HTTP operations have a per-phase timeout plus a checked streaming deadline;
    DNS/OS scheduling remains subject to the host's networking behavior.
    """

    def __init__(self, team_domain: str, audience: str,
                 allowed_subjects: Collection[str], *, transport=None,
                 cache_ttl_seconds=300, refresh_interval_seconds=30,
                 timeout_seconds=3, monotonic=time.monotonic):
        if not isinstance(team_domain, str) or not _TEAM_DOMAIN.fullmatch(team_domain):
            raise ValueError("invalid_access_configuration")
        if not _identifier(audience):
            raise ValueError("invalid_access_configuration")
        if (not isinstance(allowed_subjects, Collection)
                or isinstance(allowed_subjects, (str, bytes, dict))
                or not 1 <= len(allowed_subjects) <= 100
                or any(not _identifier(subject) for subject in allowed_subjects)):
            raise ValueError("invalid_access_configuration")
        if (not _duration(cache_ttl_seconds, 30, 3600)
                or not _duration(refresh_interval_seconds, 1, 300)
                or refresh_interval_seconds > cache_ttl_seconds
                or not _duration(timeout_seconds, 0.1, 10)
                or not callable(monotonic)):
            raise ValueError("invalid_access_configuration")
        self._issuer = "https://" + team_domain
        self._url = self._issuer + "/cdn-cgi/access/certs"
        self._audience = audience
        self._subjects = frozenset(allowed_subjects)
        self._transport = transport
        self._ttl = float(cache_ttl_seconds)
        self._refresh_interval = float(refresh_interval_seconds)
        self._timeout = float(timeout_seconds)
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._keys = {}
        self._expires_at = float("-inf")
        self._next_refresh_at = float("-inf")

    def verify(self, token: str) -> None:
        try:
            if (not isinstance(token, str) or not token.isascii()
                    or not 0 < len(token) <= _MAX_TOKEN_BYTES):
                raise ValueError("invalid_token")
            header = jwt.get_unverified_header(token)
            if (header.get("alg") != "RS256" or not _identifier(header.get("kid"), 128)
                    or _UNTRUSTED_KEY_HEADERS.intersection(header)
                    or header.get("typ", "JWT") != "JWT"):
                raise ValueError("invalid_token_header")
            key = self._key_for(header["kid"])
            claims = jwt.decode(
                token, key=key, algorithms=["RS256"], issuer=self._issuer,
                audience=self._audience, leeway=0,
                options={"require": ["iss", "aud", "exp", "iat", "sub"],
                         "verify_signature": True, "verify_exp": True,
                         "verify_iat": True, "verify_nbf": True,
                         "verify_iss": True, "verify_aud": True,
                         "verify_sub": True},
            )
            for name in ("iat", "exp", "nbf"):
                if name in claims and (type(claims[name]) is not int
                                       or not 0 <= claims[name] <= 2**53):
                    raise ValueError("invalid_token_date")
            if (claims["exp"] <= claims["iat"]
                    or claims.get("nbf", claims["iat"]) >= claims["exp"]
                    or not _identifier(claims["sub"])
                    or claims["sub"] not in self._subjects):
                raise ValueError("invalid_token_claims")
        except Exception:
            raise AccessDenied() from None

    def _now(self):
        value = self._monotonic()
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("invalid_clock")
        return float(value)

    def _key_for(self, kid):
        # One in-flight refresh and one cooldown for all kids; do not cache an
        # attacker-controlled set of unknown kids or refresh once for every kid.
        if not self._lock.acquire(timeout=self._timeout):
            raise ValueError("key_refresh_busy")
        try:
            started = self._now()
            if started < self._expires_at and kid in self._keys:
                return self._keys[kid]
            if started < self._next_refresh_at:
                raise ValueError("key_refresh_throttled")
            self._next_refresh_at = started + self._refresh_interval
            keys = self._fetch_keys(started + self._timeout)
            # TTL starts before fetching, conservatively. Failed refreshes never
            # change keys or their expiry; expired keys cannot be a fallback.
            finished = self._now()
            if finished >= started + self._ttl:
                raise ValueError("key_fetch_expired")
            self._keys = keys
            self._expires_at = started + self._ttl
            if kid not in keys:
                raise ValueError("unknown_signing_key")
            return keys[kid]
        finally:
            self._lock.release()

    def _fetch_keys(self, deadline):
        with httpx.Client(transport=self._transport, timeout=self._timeout,
                          trust_env=False, follow_redirects=False) as client:
            with client.stream("GET", self._url, headers={
                "Accept": "application/json", "Accept-Encoding": "identity",
            }) as response:
                if (response.status_code != 200
                        or response.headers.get("content-encoding", "identity") != "identity"):
                    raise ValueError("key_fetch_rejected")
                length = response.headers.get("content-length")
                if length is not None and (not length.isdecimal()
                                           or not 0 < int(length) <= _MAX_JWKS_BYTES):
                    raise ValueError("key_fetch_size")
                data = bytearray()
                # Inspect each transport fragment without application buffering:
                # a slow drip must not defer the deadline check until 4KiB.
                for chunk in response.iter_raw():
                    if self._now() >= deadline or len(data) + len(chunk) > _MAX_JWKS_BYTES:
                        raise ValueError("key_fetch_limit")
                    data.extend(chunk)
        document = json.loads(data, object_pairs_hook=_unique_object)
        if (not isinstance(document, dict) or not isinstance(document.get("keys"), list)
                or not 1 <= len(document["keys"]) <= _MAX_JWKS_KEYS):
            raise ValueError("invalid_key_set")
        keys = {}
        for entry in document["keys"]:
            if (not isinstance(entry, dict) or not _identifier(entry.get("kid"), 128)
                    or entry["kid"] in keys or entry.get("kty") != "RSA"
                    or entry.get("alg") != "RS256" or entry.get("use") != "sig"
                    or entry.get("key_ops", ["verify"]) != ["verify"]
                    or {"d", "p", "q", "dp", "dq", "qi", "oth", "jku", "x5u"}.intersection(entry)
                    or not isinstance(entry.get("n"), str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,1366}", entry["n"])
                    or entry.get("e") not in {"AQAB", "Aw"}):
                raise ValueError("invalid_signing_key")
            key = jwt.PyJWK.from_dict(entry, algorithm="RS256").key
            if not isinstance(key, RSAPublicKey) or not 2048 <= key.key_size <= 8192:
                raise ValueError("invalid_signing_key_size")
            keys[entry["kid"]] = key
        if self._now() >= deadline:
            raise ValueError("key_fetch_deadline")
        return keys
