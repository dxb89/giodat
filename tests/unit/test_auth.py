import time
from dataclasses import replace

import pytest

jwt = pytest.importorskip("jwt")

from searchsvc.auth import DevHeaderAuthenticator, JwtAuthenticator, Unauthorized, build_authenticator  # noqa: E402
from searchsvc.config import Settings  # noqa: E402

SECRET = "test-secret-at-least-32-bytes-long!!"
BASE = Settings(auth_mode="jwt", jwt_secret=SECRET, jwt_algorithms="HS256",
                jwt_issuer="https://idp.example", jwt_audience="searchsvc")


def token(claims=None, key=SECRET, alg="HS256", headers=None, **overrides):
    now = int(time.time())
    body = {"sub": "alice", "tenant_id": "acme", "iss": "https://idp.example", "aud": "searchsvc",
            "iat": now, "exp": now + 300}
    body.update(claims or {})
    for k, v in overrides.items():
        if v is None:
            body.pop(k, None)
        else:
            body[k] = v
    return jwt.encode(body, key, algorithm=alg, headers=headers)


def auth(tok, settings=BASE):
    return JwtAuthenticator(settings).authenticate({"authorization": f"Bearer {tok}"})


def test_valid_token():
    user = auth(token())
    assert (user.user_id, user.tenant_id) == ("alice", "acme")


def test_subject_prefix_keeps_a_second_idps_users_apart():
    s = replace(BASE, jwt_subject_prefix="staff-")
    assert auth(token(), s).user_id == "staff-alice"  # never the customer "alice"
    with pytest.raises(Unauthorized):
        auth(token(sub=""), s)  # the prefix alone isn't a user
    with pytest.raises(Unauthorized):
        auth(token(sub="a" * 60), s)  # prefix + sub must still be a valid id (64 chars max)


def test_custom_tenant_claim():
    s = replace(BASE, jwt_tenant_claim="org")
    assert auth(token({"org": "globex"}), s).tenant_id == "globex"


@pytest.mark.parametrize("tok,match", [
    (lambda: token(exp=int(time.time()) - 120), "expired"),
    (lambda: token(aud="other-api"), "invalid"),
    (lambda: token(iss="https://evil.example"), "invalid"),
    (lambda: token(key="wrong-secret-wrong-secret-wrong!!"), "invalid"),
    (lambda: token(exp=None), "invalid"),        # exp is required
    (lambda: token(tenant_id=None), "tenant"),   # no tenant claim
    (lambda: token(sub="bad id with spaces"), "tenant"),
])
def test_rejections(tok, match):
    with pytest.raises(Unauthorized, match=match):
        auth(tok())


def test_leeway_tolerates_small_clock_skew():
    assert auth(token(exp=int(time.time()) - 10)).user_id == "alice"  # leeway 30s


def test_alg_none_rejected():
    unsigned = jwt.encode({"sub": "alice", "tenant_id": "acme", "exp": int(time.time()) + 60,
                           "iss": BASE.jwt_issuer, "aud": BASE.jwt_audience}, key=None, algorithm="none")
    with pytest.raises(Unauthorized):
        auth(unsigned)


def test_missing_or_malformed_header():
    a = JwtAuthenticator(BASE)
    for headers in ({}, {"authorization": "Basic abc"}, {"authorization": "Bearer "}):
        with pytest.raises(Unauthorized):
            a.authenticate(headers)


def test_rs256_with_key_resolver_rejects_hs256_confusion():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private.public_key()
    s = replace(BASE, jwt_algorithms="RS256", jwt_secret="")
    a = JwtAuthenticator(s, key_resolver=lambda tok: public)
    good = token(key=private, alg="RS256", headers={"kid": "k1"})
    assert a.authenticate({"authorization": f"Bearer {good}"}).user_id == "alice"

    # classic attack: sign HS256 with the *public key* as the HMAC secret
    pem = public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    try:
        forged = jwt.encode({"sub": "alice", "tenant_id": "acme", "exp": int(time.time()) + 60,
                             "iss": BASE.jwt_issuer, "aud": BASE.jwt_audience}, pem, algorithm="HS256")
    except jwt.InvalidKeyError:
        return  # PyJWT itself refuses to use a PEM key as an HMAC secret
    with pytest.raises(Unauthorized):
        a.authenticate({"authorization": f"Bearer {forged}"})


def test_config_validation():
    with pytest.raises(ValueError):
        JwtAuthenticator(replace(BASE, jwt_secret=""))  # no key source
    with pytest.raises(ValueError):
        JwtAuthenticator(replace(BASE, jwt_algorithms="none"))
    with pytest.raises(ValueError):
        build_authenticator(replace(BASE, auth_mode="trust-me"))
    assert isinstance(build_authenticator(replace(BASE, auth_mode="dev-headers", allow_insecure_dev_headers=True)),
                      DevHeaderAuthenticator)
    with pytest.raises(ValueError, match="ALLOW_INSECURE_DEV_HEADERS"):  # one stray AUTH_MODE isn't enough
        replace(BASE, auth_mode="dev-headers")


@pytest.mark.parametrize("claims,require,email", [
    ({"email_verified": True}, True, "a@acme.test"),
    ({"email_verified": "true"}, True, "a@acme.test"),  # a string, as some IdPs send it
    ({}, True, None),  # unknown: not trusted by default (sharing finds people by email)
    ({}, False, "a@acme.test"),  # IdPs without the claim (JWT_REQUIRE_EMAIL_VERIFIED=false)
    ({"email_verified": False}, False, None),  # never when the IdP says it's unverified
    ({"email_verified": "false"}, True, None),
])
def test_email_is_trusted_only_when_verified(claims, require, email):
    s = replace(BASE, jwt_require_email_verified=require)
    assert auth(token({"email": "a@acme.test", **claims}), s).email == email


def test_settings_never_print_their_secrets():
    # an error tracker capturing local variables (self.s), a debug print or a pytest failure would
    # otherwise ship every credential at once
    secrets = {"jwt_secret": "jwt-SECRET-1", "anthropic_api_key": "sk-ant-SECRET-2", "s3_secret_key": "s3-SECRET-3",
               "database_url": "postgresql://app:db-SECRET-4@db:5432/search",
               "redis_url": "redis://:redis-SECRET-5@redis:6379/0"}
    text = repr(replace(BASE, **secrets))
    assert not [k for k, v in secrets.items() if v in text]
    assert "jwt_issuer='https://idp.example'" in text  # the rest still shows, for debugging


@pytest.mark.parametrize("claim", ["sub", "tenant_id"])
def test_an_id_with_a_trailing_newline_is_refused(claim):
    # Python's `$` also matches before a final newline: "acme\n" would become its own tenant
    with pytest.raises(Unauthorized):
        auth(token(**{claim: "acme\n"}))


def test_jwks_needs_an_issuer_and_an_audience():
    # one IdP's signing keys can sign for many issuers (Entra's common keys sign every Entra tenant):
    # without both checks, any token those keys signed would be accepted
    jwks = replace(BASE, jwt_jwks_url="https://idp.example/.well-known/jwks.json")
    for missing in ("jwt_issuer", "jwt_audience"):
        with pytest.raises(ValueError, match="JWT_ISSUER and JWT_AUDIENCE"):
            replace(jwks, **{missing: ""})
