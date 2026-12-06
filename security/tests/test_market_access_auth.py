"""Offline signed-token and JWKS fault tests; no live identities or cloud calls."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import threading
import time

from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import jwt
import pytest

from security.access_auth import AccessDenied, AccessVerifier


DOMAIN = "synthetic-team.cloudflareaccess.com"
ISSUER = "https://" + DOMAIN
AUDIENCE = "test-application-audience"
SUBJECT = "synthetic-human-subject"


@pytest.fixture(scope="module")
def signing_keys():
    result = []
    for kid in ("current-key", "rotated-key"):
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
        public.update(kid=kid, alg="RS256", use="sig")
        result.append((private, public))
    return result


class Clock:
    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class KeysEndpoint:
    def __init__(self, public):
        self.document = {"keys": [deepcopy(public)]}
        self.requests = []
        self.error = None
        self.response = None

    def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        if self.response:
            return self.response(request)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(self.document).encode()))


@pytest.fixture
def boundary(signing_keys):
    clock = Clock()
    endpoint = KeysEndpoint(signing_keys[0][1])
    verifier = AccessVerifier(DOMAIN, AUDIENCE, {SUBJECT},
                              transport=httpx.MockTransport(endpoint), monotonic=clock)
    return verifier, endpoint, clock


def signed(signing_keys, *, index=0, claims=None, remove=(), headers=None, algorithm="RS256"):
    now = int(time.time())
    payload = {"iss": ISSUER, "aud": [AUDIENCE], "sub": SUBJECT,
               "iat": now - 30, "exp": now + 3600, "type": "app"}
    payload.update(claims or {})
    for name in remove:
        payload.pop(name, None)
    header = {"kid": signing_keys[index][1]["kid"]}
    header.update(headers or {})
    key = signing_keys[index][0]
    if algorithm == "none":
        key = None
    if algorithm == "HS256":
        key = "synthetic-hmac-test-key-of-at-least-32-bytes"
    # Lower-level library signing allows intentionally malformed registered
    # claim types that the convenience JWT encoder rejects before signing.
    return jwt.api_jws.encode(json.dumps(payload).encode(), key, algorithm=algorithm, headers=header)


def denied(verifier, token):
    with pytest.raises(AccessDenied) as caught:
        verifier.verify(token)
    assert str(caught.value) == "access_denied"
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_signed_human_application_token_and_cache(boundary, signing_keys):
    verifier, endpoint, _ = boundary
    token = signed(signing_keys, claims={"nbf": int(time.time()) - 10})
    assert verifier.verify(token) is None
    assert verifier.verify(token) is None
    assert len(endpoint.requests) == 1
    request = endpoint.requests[0]
    assert str(request.url) == ISSUER + "/cdn-cgi/access/certs"
    assert request.method == "GET"
    assert not request.content
    assert request.headers["accept-encoding"] == "identity"
    assert "authorization" not in request.headers
    assert "cookie" not in request.headers
    assert token not in str(request.headers)


@pytest.mark.parametrize("claims", [
    {"iss": "https://other-team.cloudflareaccess.com"},
    {"iss": ISSUER + "/"}, {"iss": [ISSUER]},
    {"aud": "other-app"}, {"aud": ["other-app"]}, {"aud": []},
    {"sub": "different-human"}, {"sub": ""}, {"sub": None},
    {"sub": 123}, {"sub": True}, {"sub": "x" * 257},
    {"sub": SUBJECT + "\n"}, {"sub": "us\u00e9r"},
    {"sub": "", "email": "owner@example.invalid", "common_name": "service-token"},
])
def test_wrong_issuer_audience_or_subject_denied(boundary, signing_keys, claims):
    denied(boundary[0], signed(signing_keys, claims=claims))


@pytest.mark.parametrize("claim", ["iss", "aud", "sub", "exp", "iat"])
def test_required_claims(boundary, signing_keys, claim):
    denied(boundary[0], signed(signing_keys, remove=[claim]))


@pytest.mark.parametrize("claim", ["exp", "iat", "nbf"])
@pytest.mark.parametrize("value", [True, False, "123", None, 1.5, float("nan"), float("inf"), -1])
def test_date_types_and_ranges_fail_closed(boundary, signing_keys, claim, value):
    denied(boundary[0], signed(signing_keys, claims={claim: value}))


@pytest.mark.parametrize("claims", [
    lambda now: {"exp": now - 1},
    lambda now: {"iat": now + 100},
    lambda now: {"nbf": now + 100},
    lambda now: {"exp": now - 30, "iat": now - 20},
    lambda now: {"exp": 2**53 + 1},
    lambda now: {"nbf": now + 4000},
])
def test_temporal_claims(boundary, signing_keys, claims):
    denied(boundary[0], signed(signing_keys, claims=claims(int(time.time()))))


@pytest.mark.parametrize("algorithm", ["none", "HS256", "RS384"])
def test_algorithm_allowlist_before_fetch(boundary, signing_keys, algorithm):
    verifier, endpoint, _ = boundary
    denied(verifier, signed(signing_keys, algorithm=algorithm))
    assert not endpoint.requests


def test_wrong_rsa_signature(boundary, signing_keys):
    denied(boundary[0], signed(signing_keys, index=1, headers={"kid": "current-key"}))


@pytest.mark.parametrize("headers", [
    {"kid": ""}, {"kid": "x" * 129}, {"kid": "bad\nkid"},
    {"kid": "non-\u00e4scii"}, {"kid": 1}, {"typ": "other"},
    {"crit": ["custom"]}, {"b64": False},
    {"jku": "https://attacker.invalid/keys"},
    {"x5u": "https://attacker.invalid/key"}, {"jwk": {"kty": "RSA"}}, {"x5c": []},
])
def test_unsupported_header_or_key_location_denied_before_fetch(boundary, signing_keys, headers):
    verifier, endpoint, _ = boundary
    if headers.get("kid") == 1:
        # PyJWT encode itself refuses a non-string kid; construct only this
        # malformed header manually. It must fail before signature verification.
        from jwt.utils import base64url_encode
        raw_header = base64url_encode(json.dumps({"alg": "RS256", "kid": 1}).encode()).decode()
        token = raw_header + ".e30.c2lnbmF0dXJl"
    else:
        token = signed(signing_keys, headers=headers)
    denied(verifier, token)
    assert not endpoint.requests


@pytest.mark.parametrize("token", [None, b"abc", "", "not-a-jwt", "x" * 16_385, "non-\u00e4scii"])
def test_token_input_bounds_before_fetch(boundary, token):
    verifier, endpoint, _ = boundary
    denied(verifier, token)
    assert not endpoint.requests


def test_unknown_kid_flood_and_rotation_share_cooldown(boundary, signing_keys):
    verifier, endpoint, clock = boundary
    assert verifier.verify(signed(signing_keys)) is None
    for index in range(40):
        denied(verifier, signed(signing_keys, headers={"kid": f"hostile-{index}"}))
    assert len(endpoint.requests) == 1
    endpoint.document = {"keys": [entry[1] for entry in signing_keys]}
    denied(verifier, signed(signing_keys, index=1))
    clock.advance(30)
    assert verifier.verify(signed(signing_keys, index=1)) is None
    assert verifier.verify(signed(signing_keys)) is None
    assert len(endpoint.requests) == 2


def test_replacement_key_set_drops_removed_key(boundary, signing_keys):
    verifier, endpoint, clock = boundary
    verifier.verify(signed(signing_keys))
    endpoint.document = {"keys": [signing_keys[1][1]]}
    clock.advance(30)
    verifier.verify(signed(signing_keys, index=1))
    denied(verifier, signed(signing_keys))
    assert len(endpoint.requests) == 2


def test_initial_failure_and_unknown_key_fetch_are_rate_limited(boundary, signing_keys):
    verifier, endpoint, clock = boundary
    endpoint.error = httpx.ConnectError("sensitive-upstream-detail")
    for _ in range(10):
        denied(verifier, signed(signing_keys))
    assert len(endpoint.requests) == 1
    endpoint.error = None
    clock.advance(30)
    for index in range(10):
        denied(verifier, signed(signing_keys, headers={"kid": f"unknown-{index}"}))
    assert len(endpoint.requests) == 2
    verifier.verify(signed(signing_keys))
    assert len(endpoint.requests) == 2


def test_failed_refresh_never_extends_expired_cache(boundary, signing_keys):
    verifier, endpoint, clock = boundary
    token = signed(signing_keys)
    verifier.verify(token)
    clock.advance(290)
    endpoint.error = httpx.ReadTimeout("upstream-secret")
    denied(verifier, signed(signing_keys, index=1))
    verifier.verify(token)  # The original successful cache has ten seconds left.
    clock.advance(10)
    denied(verifier, token)  # Expired, even though cooldown prevents a refresh.
    clock.advance(20)
    denied(verifier, token)
    assert len(endpoint.requests) == 3
    endpoint.error = None
    denied(verifier, token)
    clock.advance(30)
    verifier.verify(token)
    assert len(endpoint.requests) == 4


def test_concurrent_verification_fetches_once(boundary, signing_keys):
    verifier, endpoint, _ = boundary
    token = signed(signing_keys)
    rendezvous = threading.Barrier(8)
    def verify():
        rendezvous.wait()
        return verifier.verify(token)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(lambda _: verify(), range(8))) == [None] * 8
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize("kind", ["redirect", "unavailable", "compressed", "large-length", "large-body", "invalid-json", "duplicate-json", "slow"])
def test_fetch_faults_are_closed_and_throttled(boundary, signing_keys, kind):
    verifier, endpoint, clock = boundary
    def response(request):
        if kind == "redirect":
            return httpx.Response(302, headers={"Location": "https://attacker.invalid/keys"})
        if kind == "unavailable":
            return httpx.Response(503, text="private-upstream-message")
        if kind == "compressed":
            return httpx.Response(200, headers={"Content-Encoding": "br"})
        if kind == "large-length":
            return httpx.Response(200, headers={"Content-Length": "65537"})
        if kind == "large-body":
            return httpx.Response(200, stream=httpx.ByteStream(b"x" * 65537))
        if kind == "invalid-json":
            return httpx.Response(200, stream=httpx.ByteStream(b"not-json"))
        if kind == "duplicate-json":
            return httpx.Response(200, stream=httpx.ByteStream(b'{"keys":[],"keys":[]}'))
        clock.advance(3)
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(endpoint.document).encode()))
    endpoint.response = response
    denied(verifier, signed(signing_keys))
    denied(verifier, signed(signing_keys))
    assert len(endpoint.requests) == 1


@pytest.mark.parametrize("mutation", [
    lambda doc: doc.update(keys=[]),
    lambda doc: doc.update(keys=doc["keys"] * 17),
    lambda doc: doc["keys"].append(deepcopy(doc["keys"][0])),
    lambda doc: doc["keys"][0].update(kty="oct"),
    lambda doc: doc["keys"][0].update(alg="HS256"),
    lambda doc: doc["keys"][0].update(use="enc"),
    lambda doc: doc["keys"][0].update(key_ops=["sign"]),
    lambda doc: doc["keys"][0].update(e="AQAC"),
    lambda doc: doc["keys"][0].update(n="x" * 1367),
    lambda doc: doc["keys"][0].update(d="synthetic-private-key-component"),
    lambda doc: doc["keys"][0].update(x5u="https://attacker.invalid/key"),
])
def test_invalid_jwks(boundary, signing_keys, mutation):
    verifier, endpoint, _ = boundary
    mutation(endpoint.document)
    denied(verifier, signed(signing_keys))
    assert len(endpoint.requests) == 1


def test_short_rsa_key_is_rejected(boundary, signing_keys):
    verifier, endpoint, _ = boundary
    weak = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(weak.public_key()))
    public.update(kid="current-key", alg="RS256", use="sig")
    endpoint.document = {"keys": [public]}
    denied(verifier, signed(signing_keys))


def test_http_client_never_uses_proxy_or_redirect_and_has_timeout(boundary, signing_keys, monkeypatch):
    verifier, _, _ = boundary
    original_client = httpx.Client
    options = []
    def recording_client(**kwargs):
        options.append(kwargs)
        return original_client(**kwargs)
    monkeypatch.setattr(httpx, "Client", recording_client)
    verifier.verify(signed(signing_keys))
    assert options[0]["trust_env"] is False
    assert options[0]["follow_redirects"] is False
    assert options[0]["timeout"] == 3


@pytest.mark.parametrize("change", [
    {"team_domain": "https://" + DOMAIN}, {"team_domain": DOMAIN + "/"},
    {"team_domain": DOMAIN + ".attacker.invalid"}, {"team_domain": "localhost"},
    {"team_domain": "a.b.cloudflareaccess.com"}, {"team_domain": DOMAIN + ":443"},
    {"team_domain": "attacker@" + DOMAIN}, {"team_domain": "TEAM.cloudflareaccess.com"},
    {"audience": ""}, {"audience": "x" * 257}, {"audience": "with space"},
    {"allowed_subjects": []}, {"allowed_subjects": SUBJECT},
    {"allowed_subjects": {""}}, {"allowed_subjects": {"private\nsubject"}},
    {"allowed_subjects": ["subject"] * 101},
    {"cache_ttl_seconds": 3601}, {"cache_ttl_seconds": float("nan")},
    {"cache_ttl_seconds": 10**400}, {"refresh_interval_seconds": 0},
    {"cache_ttl_seconds": 30, "refresh_interval_seconds": 31},
    {"timeout_seconds": 0}, {"timeout_seconds": True}, {"monotonic": None},
])
def test_invalid_operator_configuration(change):
    arguments = {"team_domain": DOMAIN, "audience": AUDIENCE, "allowed_subjects": {SUBJECT}}
    arguments.update(change)
    with pytest.raises(ValueError, match="^invalid_access_configuration$"):
        AccessVerifier(**arguments)


def test_slow_tiny_fragments_cannot_delay_deadline_until_buffer_full(boundary, signing_keys):
    verifier, endpoint, clock = boundary
    yielded = []
    closed = []

    class SlowFragments(httpx.SyncByteStream):
        def __iter__(self):
            for index in range(5000):
                clock.advance(1)
                yielded.append(index)
                yield b" "

        def close(self):
            closed.append(True)

    endpoint.response = lambda request: httpx.Response(200, stream=SlowFragments())
    denied(verifier, signed(signing_keys))
    assert len(yielded) == 3
    assert closed
    assert len(endpoint.requests) == 1
