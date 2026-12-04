from datetime import datetime, timezone
import json
from unittest import TestCase, skipUnless
import _bootstrap
from unicare_scribe.application.errors import ApplicationError
from unicare_scribe.ports.identity import ActorContext

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa, ec
    from unicare_scribe.adapters.http.jwt_auth import JwtAuth, JwtConfig, JwksCache, CompositeAuth
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

NOW = 1790000000
WS = '11111111-1111-4111-8111-111111111111'
DOC = '22222222-2222-4222-8222-222222222222'


@skipUnless(AVAILABLE, 'requires pyjwt[crypto] (web extra)')
class TestJwtAuth(TestCase):
    def setUp(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.jwks = {'keys': [self.public(self.key, 'k1')]}
        self.fetches = 0
        self.clock_now = 0.0
        def fetch():
            self.fetches += 1
            return self.jwks
        self.cache = JwksCache(fetch, min_refresh_seconds=60, clock=lambda: self.clock_now)
        self.config = JwtConfig(issuer='https://id.example', audience='scribe')
        self.auth = JwtAuth(self.config, keys=self.cache, clock=lambda: datetime.fromtimestamp(NOW, timezone.utc))

    def public(self, key, kid, alg='RS256'):
        data = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        data.update(kid=kid, alg=alg, use='sig')
        return data

    def token(self, key=None, kid='k1', alg='RS256', **overrides):
        claims = {'iss': 'https://id.example', 'aud': 'scribe', 'iat': NOW - 10, 'exp': NOW + 600,
                  'unicare:workspace_id': WS, 'unicare:doctor_id': DOC, 'scope': 'openid scribe:read scribe:write'}
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return 'Bearer ' + jwt.encode(claims, key or self.key, algorithm=alg, headers={'kid': kid})

    def reject(self, header, status=401, role='doctor'):
        with self.assertRaises(ApplicationError) as caught:
            self.auth.authenticate(header, role)
        self.assertEqual(caught.exception.status, status)

    def test_valid_token_maps_identity_and_scopes(self):
        principal = self.auth.authenticate(self.token(), 'doctor')
        self.assertEqual(principal.context, ActorContext(WS, DOC, frozenset({'draft:read', 'draft:write'})))
        self.assertEqual(principal.expires_at, datetime.fromtimestamp(NOW + 600, timezone.utc))
        read_only = self.auth.authenticate(self.token(scope=['scribe:read']), 'doctor')
        self.assertEqual(read_only.context.scopes, frozenset({'draft:read'}))

    def test_rejects_bad_signature_issuer_audience_and_time(self):
        self.reject(self.token(key=self.other))
        self.reject(self.token(iss='https://evil.example'))
        self.reject(self.token(aud='other'))
        self.reject(self.token(exp=NOW - 31))
        self.reject(self.token(iat=NOW + 31))
        self.reject(self.token(nbf=NOW + 31))
        self.reject(self.token(exp=None))
        self.reject(self.token(iat=NOW - 10, exp=NOW - 10 + 3601))  # lifetime above policy

    def test_rejects_algorithm_confusion_and_none(self):
        import base64, hashlib, hmac
        from cryptography.hazmat.primitives import serialization
        def b64(raw): return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()
        claims = b64(json.dumps({'iss': 'https://id.example', 'aud': 'scribe', 'iat': NOW, 'exp': NOW + 60,
                                 'unicare:workspace_id': WS, 'unicare:doctor_id': DOC, 'scope': 'scribe:write'}).encode())
        self.reject('Bearer ' + b64(json.dumps({'alg': 'none', 'kid': 'k1'}).encode()) + '.' + claims + '.')
        # HS256 signed with the published RSA public key (classic key-confusion forgery).
        pem = self.key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        signing_input = b64(json.dumps({'alg': 'HS256', 'kid': 'k1'}).encode()) + '.' + claims
        signature = b64(hmac.new(pem, signing_input.encode(), hashlib.sha256).digest())
        self.reject('Bearer ' + signing_input + '.' + signature)

    def test_claims_and_scopes_are_mandatory(self):
        self.reject(self.token(**{'unicare:workspace_id': None}))
        self.reject(self.token(**{'unicare:doctor_id': 'not-a-uuid'}))
        self.reject(self.token(scope=7))
        self.reject(self.token(scope='openid profile'), status=403)
        self.reject(self.token(), status=403, role='gateway')
        self.reject('Bearer abc')
        self.reject(None)

    def test_unknown_kid_refreshes_at_most_once_per_interval(self):
        self.auth.authenticate(self.token(), 'doctor')
        self.assertEqual(self.fetches, 1)
        for _ in range(5):
            self.reject(self.token(kid='rotated'))
        self.assertEqual(self.fetches, 1)
        self.jwks = {'keys': [self.public(self.key, 'k1'), self.public(self.other, 'rotated')]}
        self.clock_now = 61
        self.assertEqual(self.auth.authenticate(self.token(key=self.other, kid='rotated'), 'doctor').context.doctor_id, DOC)
        self.assertEqual(self.fetches, 2)

    def test_jwks_failure_does_not_open_access(self):
        def broken(): raise OSError('down')
        auth = JwtAuth(self.config, keys=JwksCache(broken), clock=lambda: datetime.fromtimestamp(NOW, timezone.utc))
        with self.assertRaises(ApplicationError) as caught:
            auth.authenticate(self.token(), 'doctor')
        self.assertEqual(caught.exception.status, 401)

    def test_jwks_transient_failure_recovers_after_short_backoff_and_logs_safe_reason(self):
        clock_now = 0
        attempts = 0
        jwk = self.public(self.key, 'k1')
        def flaky():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError('transient network error')
            return {'keys': [jwk]}
        cache = JwksCache(flaky, min_refresh_seconds=60, failure_backoff_seconds=5, clock=lambda: clock_now)
        auth = JwtAuth(self.config, keys=cache, clock=lambda: datetime.fromtimestamp(NOW, timezone.utc))
        raw_token = self.token()
        with self.assertLogs('unicare_scribe.adapters.http.jwt_auth', level='WARNING') as cm:
            with self.assertRaises(ApplicationError):
                auth.authenticate(raw_token, 'doctor')
        joined = '\n'.join(cm.output)
        self.assertIn('jwks_fetch_failed', joined)
        self.assertIn('kid_not_found', joined)
        self.assertNotIn(raw_token[7:], joined)  # never log token material
        clock_now = 3  # still inside 5s failure backoff
        with self.assertRaises(ApplicationError):
            auth.authenticate(raw_token, 'doctor')
        self.assertEqual(attempts, 1)
        clock_now = 6  # past 5s failure backoff (well before 60s min_refresh_seconds)
        self.assertEqual(auth.authenticate(raw_token, 'doctor').context.doctor_id, DOC)
        self.assertEqual(attempts, 2)

    def test_composite_routes_by_token_shape_without_fallthrough(self):
        class Opaque:
            gateway_services = frozenset({'asr'})
            def __init__(self): self.calls = 0
            def authenticate(self, authorization, role): self.calls += 1; return 'opaque'
        opaque = Opaque()
        auth = CompositeAuth(self.auth, opaque)
        self.assertEqual(auth.authenticate(self.token(), 'doctor').context.workspace_id, WS)
        self.assertEqual(auth.authenticate('Bearer ' + 'x' * 40, 'gateway'), 'opaque')
        with self.assertRaises(ApplicationError):
            auth.authenticate(self.token(key=self.other), 'doctor')
        self.assertEqual(opaque.calls, 1)
        self.assertEqual(auth.gateway_services, frozenset({'asr'}))
        with self.assertRaises(ApplicationError):
            CompositeAuth(self.auth, None).authenticate('Bearer ' + 'x' * 40, 'doctor')

    def test_config_validation(self):
        for kwargs in ({'issuer': '', 'audience': 'a'}, {'issuer': 'i', 'audience': 'a', 'jwks_uri': 'ftp://x'},
                       {'issuer': 'i', 'audience': 'a', 'max_lifetime_seconds': 10},
                       {'issuer': 'i', 'audience': 'a', 'scope_map': {'x': 'admin'}}):
            with self.assertRaises(ValueError):
                JwtConfig(**kwargs)


@skipUnless(AVAILABLE, 'requires pyjwt[crypto] (web extra)')
class TestJwtOverHttp(TestCase):
    def test_engine_uses_token_identity_and_ignores_identity_headers(self):
        import time
        from pathlib import Path
        from fastapi.testclient import TestClient
        from unicare_scribe.adapters.http.app import create_app
        from unicare_scribe.adapters.http.auth import BearerAuth
        from unicare_scribe.template import resolve
        from unicare_scribe.rendering.policy import compile_policy
        from test_http import FakeRepository, records, TOKEN
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())); jwk.update(kid='k1', alg='RS256', use='sig')
        auth = CompositeAuth(JwtAuth(JwtConfig(issuer='https://id.example', audience='scribe'), keys=JwksCache(lambda: {'keys': [jwk]})),
                             BearerAuth(records()))
        repo = FakeRepository()
        policy = compile_policy(resolve(Path(__file__).resolve().parents[1] / 'templates/base/outpatient_note.western_medicine'))
        client = TestClient(create_app(repo, auth, templates={'t': policy}, allowed_origin='http://testserver'))
        now = int(time.time())
        token = jwt.encode({'iss': 'https://id.example', 'aud': 'scribe', 'iat': now, 'exp': now + 300,
                            'unicare:workspace_id': WS, 'unicare:doctor_id': DOC, 'scope': 'scribe:read'}, key,
                           algorithm='RS256', headers={'kid': 'k1'})
        spoof = {'X-Tenant-ID': '99999999-9999-4999-8999-999999999999', 'X-Subject-ID': 'someone-else'}
        response = client.get('/api/bootstrap', headers={'Authorization': 'Bearer ' + token, **spoof})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['scopes'], ['draft:read'])
        self.assertEqual((repo.actor.workspace_id, repo.actor.doctor_id), (WS, DOC))
        self.assertEqual(client.get('/api/bootstrap', headers={'Authorization': 'Bearer ' + TOKEN}).status_code, 200)
        self.assertEqual(client.get('/api/bootstrap', headers={'Authorization': 'Bearer ' + token[:-4] + 'AAAA'}).status_code, 401)


@skipUnless(AVAILABLE, 'requires pyjwt[crypto] (web extra)')
class TestJitMembership(TestCase):
    def test_provision_called_once_per_doctor_and_failure_denies(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())); jwk.update(kid='k1', alg='RS256', use='sig')
        seen = []
        auth = JwtAuth(JwtConfig(issuer='https://id.example', audience='scribe'), keys=JwksCache(lambda: {'keys': [jwk]}),
                       clock=lambda: datetime.fromtimestamp(NOW, timezone.utc), provision=lambda w, d: seen.append((w, d)))
        token = 'Bearer ' + jwt.encode({'iss': 'https://id.example', 'aud': 'scribe', 'iat': NOW, 'exp': NOW + 60,
                                        'unicare:workspace_id': WS, 'unicare:doctor_id': DOC, 'scope': 'scribe:read'}, key,
                                       algorithm='RS256', headers={'kid': 'k1'})
        for _ in range(3): auth.authenticate(token, 'doctor')
        self.assertEqual(seen, [(WS, DOC)])
        def broken(w, d): raise RuntimeError('db down')
        auth2 = JwtAuth(auth.config, keys=auth.keys, clock=auth.clock, provision=broken)
        with self.assertRaises(RuntimeError): auth2.authenticate(token, 'doctor')
        self.assertEqual(auth2.provisioned, set())
        forged = 'Bearer ' + jwt.encode({'iss': 'https://id.example', 'aud': 'scribe', 'iat': NOW, 'exp': NOW + 60,
                                         'unicare:workspace_id': WS, 'unicare:doctor_id': DOC, 'scope': 'scribe:read'},
                                        rsa.generate_private_key(public_exponent=65537, key_size=2048), algorithm='RS256', headers={'kid': 'k1'})
        with self.assertRaises(ApplicationError): auth.authenticate(forged, 'doctor')
        self.assertEqual(len(seen), 1)  # never provisions before verification
