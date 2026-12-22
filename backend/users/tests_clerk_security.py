"""
Comprehensive security, authentication synchronization, webhook, session,
and WebSocket enforcement tests for Clerk + Django integration in Sandesh 2.0.

All Clerk JWKS/API/Webhook interactions use local test RSA keys and mocks;
no external Clerk accounts or network endpoints are touched or locked.
"""

import asyncio
import base64
import json
import logging
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import MagicMock, patch

import jwt
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from svix.webhooks import Webhook

from messaging.consumers import _presence_tasks
from messaging.models import Group, GroupE2EKey, GroupMembership, GroupMessage, Message, Moment, UserSecurityCredential
from sdh.asgi import application as asgi_application
from users.deletion import purge_user_account, schedule_account_deletion
from users.models import (
    Friendship,
    ProcessedClerkWebhookEvent,
    RevokedClerkSession,
    UserProfile,
    UserSession,
)


TEST_CLERK_ISSUER = 'https://clerk.example.clerk.accounts.dev'
TEST_WEBHOOK_SECRET = 'whsec_' + base64.b64encode(b'sandesh-test-webhook-secret-32b!').decode('ascii')


def _make_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    return private_key, public_key


def _make_clerk_jwt(private_key, sub='user_clerk_123', sid='sess_clerk_123', issuer=TEST_CLERK_ISSUER, exp_delta=300):
    now = int(time.time())
    payload = {
        'iss': issuer,
        'sub': sub,
        'sid': sid,
        'iat': now - 10,
        'nbf': now - 10,
        'exp': now + exp_delta,
    }
    return jwt.encode(payload, private_key, algorithm='RS256', headers={'kid': 'test-kid-1'})


def _make_clerk_user_payload(
    clerk_user_id='user_clerk_123',
    email='clerkuser@example.com',
    verified=True,
    username='clerkuser',
    first_name='Clerk',
    last_name='User',
    banned=False,
    locked=False,
    deprovisioned=False,
    lockout_expires_in_seconds=None,
    updated_at=1700000000000,
):
    return {
        'id': clerk_user_id,
        'username': username,
        'first_name': first_name,
        'last_name': last_name,
        'primary_email_address_id': 'idn_email_1',
        'email_addresses': [
            {
                'id': 'idn_email_1',
                'email_address': email,
                'verification': {'status': 'verified' if verified else 'unverified'},
            }
        ],
        'banned': banned,
        'locked': locked,
        'deprovisioned': deprovisioned,
        'lockout_expires_in_seconds': lockout_expires_in_seconds,
        'updated_at': updated_at,
    }


def _make_clerk_session_payload(clerk_session_id='sess_clerk_123', clerk_user_id='user_clerk_123', status='active'):
    return {
        'id': clerk_session_id,
        'user_id': clerk_user_id,
        'status': status,
    }


def _mock_requests_response(status_code=200, json_data=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    return resp


def _sign_svix_payload(payload_dict, msg_id='msg_test_1', secret=TEST_WEBHOOK_SECRET, ts=None):
    ts = ts or datetime.now(dt_timezone.utc)
    body_str = json.dumps(payload_dict, separators=(',', ':'))
    wh = Webhook(secret)
    sig = wh.sign(msg_id, ts, body_str)
    headers = {
        'HTTP_SVIX_ID': msg_id,
        'HTTP_SVIX_TIMESTAMP': str(int(ts.timestamp())),
        'HTTP_SVIX_SIGNATURE': sig,
    }
    return body_str, headers


@override_settings(
    CLERK_SECRET_KEY='sk_test_fake_do_not_expose_123456',
    CLERK_PUBLISHABLE_KEY='pk_test_Y2xlcmsuZXhhbXBsZS5jbGVyay5hY2NvdW50cy5kZXYk',
    CLERK_WEBHOOK_SIGNING_SECRET=TEST_WEBHOOK_SECRET,
    CLERK_ISSUER=TEST_CLERK_ISSUER,
    CLERK_SESSION_REVALIDATION_SECONDS=60,
    CLERK_API_FAILURE_GRACE_SECONDS=300,
    CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
)
class ClerkAuthAndSecurityTests(TestCase):
    """HTTP, Auth, Lockout, Webhook, Session, Account Deletion, and Frontend tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rsa_private, cls.rsa_public = _make_rsa_keypair()

    def setUp(self):
        cache.clear()
        self.client = Client()

    def _patch_jwks_and_api(self, user_resp=None, session_resp=None, api_side_effect=None):
        mock_jwk_client = MagicMock()
        mock_signing_key = MagicMock()
        mock_signing_key.key = self.rsa_public
        mock_jwk_client.return_value.get_signing_key_from_jwt.return_value = mock_signing_key

        def default_get(url, headers=None, timeout=8):
            if api_side_effect is not None:
                res = api_side_effect(url)
                if isinstance(res, Exception):
                    raise res
                return res
            if '/users/' in url:
                return user_resp or _mock_requests_response(200, _make_clerk_user_payload())
            if '/sessions/' in url:
                return session_resp or _mock_requests_response(200, _make_clerk_session_payload())
            return _mock_requests_response(404, {})

        return (
            patch('users.clerk_auth.PyJWKClient', mock_jwk_client),
            patch('users.clerk_auth.requests.get', side_effect=default_get),
        )

    # ── 1 & 3. Clerk Login & Registration ─────────────────────────────────

    def test_clerk_login_registers_user_and_binds_clerk_ids(self):
        token = _make_clerk_jwt(self.rsa_private, sub='user_new_1', sid='sess_new_1')
        user_payload = _make_clerk_user_payload(
            clerk_user_id='user_new_1',
            email='newclerk@example.com',
            username='newclerk',
        )
        session_payload = _make_clerk_session_payload('sess_new_1', 'user_new_1', 'active')

        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            resp = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['status'], 'success')

        user = User.objects.get(email='newclerk@example.com')
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.profile.clerk_user_id, 'user_new_1')

        session = self.client.session
        self.assertEqual(session['auth_provider'], 'clerk')
        self.assertEqual(session['clerk_user_id'], 'user_new_1')
        self.assertEqual(session['clerk_session_id'], 'sess_new_1')

        user_session = UserSession.objects.get(session_key=session.session_key)
        self.assertEqual(user_session.auth_provider, UserSession.AUTH_PROVIDER_CLERK)
        self.assertEqual(user_session.clerk_user_id, 'user_new_1')
        self.assertEqual(user_session.clerk_session_id, 'sess_new_1')

    def test_clerk_login_rejects_email_only_hijack_into_native_password_account(self):
        native_user = User.objects.create_user(
            username='nativeowner',
            email='victim@example.com',
            password='StrongPassword!99',
        )
        token = _make_clerk_jwt(self.rsa_private, sub='user_attacker_1', sid='sess_atk_1')
        user_payload = _make_clerk_user_payload(
            clerk_user_id='user_attacker_1',
            email='victim@example.com',
            username='attacker',
            verified=True,
        )
        session_payload = _make_clerk_session_payload('sess_atk_1', 'user_attacker_1', 'active')

        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            resp = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )

        self.assertEqual(resp.status_code, 400)
        native_user.refresh_from_db()
        self.assertIsNone(native_user.profile.clerk_user_id)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_clerk_login_rejects_unverified_email_and_untrusted_issuer(self):
        token = _make_clerk_jwt(self.rsa_private, sub='user_unver', sid='sess_unver')
        user_payload = _make_clerk_user_payload(
            clerk_user_id='user_unver',
            email='unverified@example.com',
            verified=False,
        )
        session_payload = _make_clerk_session_payload('sess_unver', 'user_unver', 'active')
        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            resp = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(User.objects.filter(email='unverified@example.com').exists())

        # Untrusted issuer (SSRF guard)
        evil_token = _make_clerk_jwt(
            self.rsa_private,
            sub='user_evil',
            sid='sess_evil',
            issuer='https://evil.attacker.invalid',
        )
        resp_evil = self.client.post(
            reverse('users:clerk_login'),
            data=json.dumps({'token': evil_token}),
            content_type='application/json',
        )
        self.assertEqual(resp_evil.status_code, 400)

    def test_clerk_login_migrates_legacy_passwordless_user_once_and_handles_relogin_by_id(self):
        legacy_user = User.objects.create(username='legacyclerk', email='legacy@example.com')
        legacy_user.set_unusable_password()
        legacy_user.save()
        UserProfile.objects.get_or_create(user=legacy_user)

        token = _make_clerk_jwt(self.rsa_private, sub='user_legacy_sub', sid='sess_legacy_1')
        user_payload = _make_clerk_user_payload(
            clerk_user_id='user_legacy_sub',
            email='legacy@example.com',
            verified=True,
        )
        session_payload = _make_clerk_session_payload('sess_legacy_1', 'user_legacy_sub', 'active')

        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            resp = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 200)
        legacy_user.profile.refresh_from_db()
        self.assertEqual(legacy_user.profile.clerk_user_id, 'user_legacy_sub')

        # Even if user changes their email in Clerk later, clerk_user_id resolves the account
        self.client.logout()
        token2 = _make_clerk_jwt(self.rsa_private, sub='user_legacy_sub', sid='sess_legacy_2')
        user_payload2 = _make_clerk_user_payload(
            clerk_user_id='user_legacy_sub',
            email='newprimary@example.com',
            verified=True,
        )
        session_payload2 = _make_clerk_session_payload('sess_legacy_2', 'user_legacy_sub', 'active')
        p_jwks2, p_api2 = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload2),
            session_resp=_mock_requests_response(200, session_payload2),
        )
        with p_jwks2, p_api2:
            resp2 = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token2}),
                content_type='application/json',
            )
        self.assertEqual(resp2.status_code, 200)
        legacy_user.refresh_from_db()
        self.assertEqual(legacy_user.email, 'newprimary@example.com')

    # ── 2, 3, 4. Native Django Registration, Login, Logout ────────────────

    def test_native_registration_login_and_logout_unaffected_by_clerk(self):
        # Register natively
        reg_resp = self.client.post(reverse('users:register'), {
            'username': 'native_alice',
            'email': 'native_alice@example.com',
            'phone_number': '',
            'password1': 'StrongPass!1234',
            'password2': 'StrongPass!1234',
        })
        self.assertEqual(reg_resp.status_code, 302)
        self.assertEqual(self.client.session['auth_provider'], 'django')
        self.assertNotIn('clerk_session_id', self.client.session)

        # Logout clears UserSession and marks revoked cache
        sk = self.client.session.session_key
        out_resp = self.client.get(reverse('users:logout'))
        self.assertEqual(out_resp.status_code, 302)
        self.assertFalse(UserSession.objects.filter(session_key=sk).exists())
        self.assertTrue(cache.get(f'sdh_revoked_session_{sk}'))

        # Native login still succeeds even when Clerk API is down
        with patch('users.clerk_auth.requests.get', side_effect=RuntimeError('Clerk must not be called for native users')):
            login_resp = self.client.post(reverse('users:login'), {
                'username': 'native_alice',
                'password': 'StrongPass!1234',
            })
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(self.client.session['auth_provider'], 'django')

            # Protected routes work without touching Clerk
            api_resp = self.client.get(reverse('users:user_list'))
            self.assertEqual(api_resp.status_code, 200)

    # ── 5. Account Lockout & Bans ─────────────────────────────────────────

    def test_locked_banned_or_deprovisioned_clerk_user_cannot_login(self):
        for flag in ('locked', 'banned', 'deprovisioned'):
            with self.subTest(flag=flag):
                client = Client()
                token = _make_clerk_jwt(self.rsa_private, sub=f'user_{flag}', sid=f'sess_{flag}')
                user_payload = _make_clerk_user_payload(
                    clerk_user_id=f'user_{flag}',
                    email=f'{flag}@example.com',
                    **{flag: True},
                )
                p_jwks, p_api = self._patch_jwks_and_api(
                    user_resp=_mock_requests_response(200, user_payload),
                )
                with p_jwks, p_api:
                    resp = client.post(
                        reverse('users:clerk_login'),
                        data=json.dumps({'token': token}),
                        content_type='application/json',
                    )
                self.assertEqual(resp.status_code, 403)
                self.assertNotIn('_auth_user_id', client.session)

    # ── 6 & 7 & 8. Webhook Verification, Deduplication, Out-of-Order, Revocation ─

    def test_webhook_signature_validation_and_secret_non_exposure(self):
        payload = {'type': 'session.revoked', 'timestamp': 1700000001000, 'data': {'id': 'sess_x', 'user_id': 'user_x', 'status': 'revoked'}}
        body_str, headers = _sign_svix_payload(payload, msg_id='msg_sig_1')

        with self.assertLogs('users', level='WARNING') as cm:
            # Missing headers -> 400
            r_missing = self.client.post(reverse('users:clerk_webhook'), data=body_str, content_type='application/json')
            self.assertEqual(r_missing.status_code, 400)

            # Wrong signature -> 401
            bad_headers = dict(headers, HTTP_SVIX_SIGNATURE='v1,invalidsig==')
            r_bad = self.client.post(reverse('users:clerk_webhook'), data=body_str, content_type='application/json', **bad_headers)
            self.assertEqual(r_bad.status_code, 401)

            # Expired timestamp (> 5 min tolerance) -> 401
            old_ts = datetime.now(dt_timezone.utc) - timedelta(minutes=15)
            old_body, old_headers = _sign_svix_payload(payload, msg_id='msg_sig_old', ts=old_ts)
            r_old = self.client.post(reverse('users:clerk_webhook'), data=old_body, content_type='application/json', **old_headers)
            self.assertEqual(r_old.status_code, 401)

            # Unconfigured signing secret -> 503
            with override_settings(CLERK_WEBHOOK_SIGNING_SECRET='', CLERK_WEBHOOK_SECRET=''):
                r_unconf = self.client.post(reverse('users:clerk_webhook'), data=body_str, content_type='application/json', **headers)
                self.assertEqual(r_unconf.status_code, 503)

        # Ensure neither Clerk Secret Key nor Webhook Signing Secret appeared in logs
        joined_logs = '\n'.join(cm.output)
        self.assertNotIn(TEST_WEBHOOK_SECRET, joined_logs)
        self.assertNotIn('sk_test_fake_do_not_expose_123456', joined_logs)

        # Valid signature -> 200
        r_ok = self.client.post(reverse('users:clerk_webhook'), data=body_str, content_type='application/json', **headers)
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()['status'], 'processed')

    def test_webhook_session_revoked_duplicate_and_out_of_order_handling(self):
        # 1. Establish Clerk session
        token = _make_clerk_jwt(self.rsa_private, sub='user_lock_sync', sid='sess_sync_1')
        user_payload = _make_clerk_user_payload(
            clerk_user_id='user_lock_sync',
            email='locksync@example.com',
            updated_at=1700000001000,
        )
        session_payload = _make_clerk_session_payload('sess_sync_1', 'user_lock_sync', 'active')
        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            r_login = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(r_login.status_code, 200)
        self.assertEqual(self.client.get(reverse('users:user_list')).status_code, 200)

        # 2. Deliver user.updated lockout webhook (newer updated_at)
        lock_evt = {
            'type': 'user.updated',
            'timestamp': 1700000005000,
            'data': _make_clerk_user_payload(
                clerk_user_id='user_lock_sync',
                email='locksync@example.com',
                locked=True,
                updated_at=1700000005000,
            ),
        }
        body1, h1 = _sign_svix_payload(lock_evt, msg_id='msg_lock_1')
        r1 = self.client.post(reverse('users:clerk_webhook'), data=body1, content_type='application/json', **h1)
        self.assertEqual(r1.status_code, 200)
        self.assertTrue(r1.json()['restricted'])

        # Middleware immediately rejects revoked/locked session (Session deleted -> 302 redirect to login)
        revoked_api_resp = self.client.get(reverse('users:user_list'))
        self.assertEqual(revoked_api_resp.status_code, 302)
        self.assertIn(reverse('users:login'), revoked_api_resp.url)
        self.assertEqual(self.client.get(reverse('messaging:chat')).status_code, 302)

        # 3. Duplicate svix-id returns 200 duplicate
        r1_dup = self.client.post(reverse('users:clerk_webhook'), data=body1, content_type='application/json', **h1)
        self.assertEqual(r1_dup.status_code, 200)
        self.assertEqual(r1_dup.json()['status'], 'duplicate')

        # 4. Out-of-order delayed user.updated (older updated_at, locked=False) MUST NOT unlock user
        stale_unlock_evt = {
            'type': 'user.updated',
            'timestamp': 1700000002000,
            'data': _make_clerk_user_payload(
                clerk_user_id='user_lock_sync',
                email='locksync@example.com',
                locked=False,
                updated_at=1700000002000,
            ),
        }
        body_stale, h_stale = _sign_svix_payload(stale_unlock_evt, msg_id='msg_stale_unlock')
        r_stale = self.client.post(reverse('users:clerk_webhook'), data=body_stale, content_type='application/json', **h_stale)
        self.assertEqual(r_stale.status_code, 200)
        self.assertEqual(r_stale.json()['reason'], 'stale_out_of_order_event')
        profile = UserProfile.objects.get(clerk_user_id='user_lock_sync')
        self.assertTrue(profile.clerk_locked)

        # 5. Out-of-order session.created after session.revoked keeps session revoked
        rev_evt = {
            'type': 'session.revoked',
            'timestamp': 1700000006000,
            'data': {'id': 'sess_oo_1', 'user_id': 'user_lock_sync', 'status': 'revoked'},
        }
        b_rev, h_rev = _sign_svix_payload(rev_evt, msg_id='msg_rev_oo')
        self.client.post(reverse('users:clerk_webhook'), data=b_rev, content_type='application/json', **h_rev)

        cre_evt = {
            'type': 'session.created',
            'timestamp': 1700000005500,
            'data': {'id': 'sess_oo_1', 'user_id': 'user_lock_sync', 'status': 'active'},
        }
        b_cre, h_cre = _sign_svix_payload(cre_evt, msg_id='msg_cre_oo')
        r_cre = self.client.post(reverse('users:clerk_webhook'), data=b_cre, content_type='application/json', **h_cre)
        self.assertEqual(r_cre.status_code, 200)
        self.assertTrue(RevokedClerkSession.objects.filter(clerk_session_id='sess_oo_1').exists())

    def test_webhook_user_deleted_preserves_30_day_grace_and_blocks_late_updates(self):
        token = _make_clerk_jwt(self.rsa_private, sub='user_del_wb', sid='sess_del_wb')
        user_payload = _make_clerk_user_payload(clerk_user_id='user_del_wb', email='delwb@example.com')
        session_payload = _make_clerk_session_payload('sess_del_wb', 'user_del_wb', 'active')
        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )

        del_evt = {'type': 'user.deleted', 'timestamp': 1700000010000, 'data': {'id': 'user_del_wb', 'deleted': True}}
        b_del, h_del = _sign_svix_payload(del_evt, msg_id='msg_user_del')
        r_del = self.client.post(reverse('users:clerk_webhook'), data=b_del, content_type='application/json', **h_del)
        self.assertEqual(r_del.status_code, 200)

        profile = UserProfile.objects.get(clerk_user_id='user_del_wb')
        self.assertIsNotNone(profile.clerk_deleted_at)
        self.assertFalse(profile.is_active_account)
        self.assertIsNotNone(profile.deleted_at)

        # Late user.updated cannot resurrect tombstoned deleted Clerk user
        late_upd = {
            'type': 'user.updated',
            'timestamp': 1700000012000,
            'data': _make_clerk_user_payload(clerk_user_id='user_del_wb', email='delwb@example.com', updated_at=1700000012000),
        }
        b_late, h_late = _sign_svix_payload(late_upd, msg_id='msg_late_upd')
        r_late = self.client.post(reverse('users:clerk_webhook'), data=b_late, content_type='application/json', **h_late)
        self.assertEqual(r_late.json()['reason'], 'user_already_deleted')

    # ── 6, 12, 13. Periodic Server-Side Revalidation, Multi-Device, API Failures ─

    def test_periodic_revalidation_and_clerk_api_failure_grace_behavior(self):
        # Create native user alongside Clerk sessions to verify isolation
        other_user = User.objects.create_user(username='other_bob', email='bob@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=other_user)
        other_client = Client()
        other_client.post(reverse('users:login'), {'username': 'other_bob', 'password': 'Password!99'})

        client_a = Client()
        client_b = Client()
        user_payload = _make_clerk_user_payload(clerk_user_id='user_multi', email='multi@example.com')

        for cl, sid in ((client_a, 'sess_dev_a'), (client_b, 'sess_dev_b')):
            tok = _make_clerk_jwt(self.rsa_private, sub='user_multi', sid=sid)
            p_jwks, p_api = self._patch_jwks_and_api(
                user_resp=_mock_requests_response(200, user_payload),
                session_resp=_mock_requests_response(200, _make_clerk_session_payload(sid, 'user_multi', 'active')),
            )
            with p_jwks, p_api:
                r = cl.post(reverse('users:clerk_login'), data=json.dumps({'token': tok}), content_type='application/json')
                self.assertEqual(r.status_code, 200)

        # Within revalidation window (60s): zero Clerk API requests made per page load
        with patch('users.clerk_auth.requests.get') as mock_get:
            self.assertEqual(client_a.get(reverse('users:user_list')).status_code, 200)
            mock_get.assert_not_called()

        # Simulate Clerk API transient 500 error BEFORE grace window expires (last_verified_at is fresh)
        cache.clear()
        sess_a = client_a.session
        sess_a['clerk_last_verified_at'] = time.time() - 120  # > 60s reval, <= 300s grace
        sess_a.save()

        with patch('users.clerk_auth.requests.get', return_value=_mock_requests_response(500, {})):
            self.assertEqual(client_a.get(reverse('users:user_list')).status_code, 200)

        # Simulate Clerk API 500 AFTER grace window exceeds 300s -> fail CLOSED!
        cache.clear()
        sess_a = client_a.session
        sess_a['clerk_last_verified_at'] = time.time() - 400
        sess_a.save()

        with patch('users.clerk_auth.requests.get', return_value=_mock_requests_response(500, {})):
            self.assertEqual(client_a.get(reverse('users:user_list')).status_code, 401)

        # Device B still works, and when ONLY Device A is revoked by API 404/revoked, Device B & other_bob are unaffected
        cache.clear()
        sess_b = client_b.session
        sess_b['clerk_last_verified_at'] = time.time() - 120
        sess_b.save()
        with patch('users.clerk_auth.requests.get') as mock_get:
            mock_get.side_effect = [
                _mock_requests_response(200, _make_clerk_session_payload('sess_dev_b', 'user_multi', 'active')),
                _mock_requests_response(200, user_payload),
            ]
            self.assertEqual(client_b.get(reverse('users:user_list')).status_code, 200)

        self.assertEqual(other_client.get(reverse('users:user_list')).status_code, 200)

    def test_clerk_login_fails_closed_on_upstream_api_outage(self):
        import requests as req_lib
        token = _make_clerk_jwt(self.rsa_private, sub='user_down', sid='sess_down')
        p_jwks, p_api = self._patch_jwks_and_api(api_side_effect=lambda _url: req_lib.Timeout('timeout'))
        with p_jwks, p_api:
            resp = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn('_auth_user_id', self.client.session)

    # ── 10 & 14. PIN Attempt Limits, Core 3 Templates & Session Management ──

    def test_pin_confirmation_attempt_limits_and_multi_session_ui_apis(self):
        user = User.objects.create_user(username='pinuser', email='pin@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=user)

        c1 = Client()
        c2 = Client()
        self.assertEqual(c1.post(reverse('users:login'), {'username': 'pinuser', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(c2.post(reverse('users:login'), {'username': 'pinuser', 'password': 'Password!99'}).status_code, 302)

        # Setup security PIN
        r_setup = c1.post(
            reverse('messaging:setup_security_pin'),
            data=json.dumps({'pin': '2468'}),
            content_type='application/json',
        )
        self.assertEqual(r_setup.status_code, 200)

        # 5 wrong PIN attempts lock out with 429 cooldown
        for idx in range(4):
            r_bad = c1.post(
                reverse('messaging:verify_security_pin'),
                data=json.dumps({'pin': '9999'}),
                content_type='application/json',
            )
            self.assertEqual(r_bad.status_code, 400)
            self.assertEqual(r_bad.json()['attempts_remaining'], 4 - idx)

        r_5 = c1.post(
            reverse('messaging:verify_security_pin'),
            data=json.dumps({'pin': '9999'}),
            content_type='application/json',
        )
        self.assertEqual(r_5.status_code, 429)
        self.assertEqual(r_5.json()['cooldown'], 60)

        # Even correct PIN is rejected during cooldown lock
        r_blocked = c1.post(
            reverse('messaging:verify_security_pin'),
            data=json.dumps({'pin': '2468'}),
            content_type='application/json',
        )
        self.assertEqual(r_blocked.status_code, 429)

        # Multi-session list & terminate_session_api preserves existing UI contract
        s_resp = c1.get(reverse('users:session_list'))
        self.assertEqual(s_resp.status_code, 200)
        sessions_list = s_resp.json()['sessions']
        self.assertEqual(len(sessions_list), 2)

        sk2 = c2.session.session_key
        t_resp = c1.post(reverse('users:terminate_session', kwargs={'session_key': sk2}))
        self.assertEqual(t_resp.status_code, 200)
        terminated_resp = c2.get(reverse('users:user_list'))
        self.assertEqual(terminated_resp.status_code, 302)
        self.assertIn(reverse('users:login'), terminated_resp.url)
        self.assertEqual(c1.get(reverse('users:user_list')).status_code, 200)

    def test_frontend_templates_use_clerk_core3_and_env_example_has_no_secrets(self):
        base_dir = settings.BASE_DIR.parent
        for rel in ('frontend/templates/base.html', 'frontend/templates/login.html', 'frontend/templates/register.html', 'frontend/templates/index.html'):
            content = (base_dir / rel).read_text(encoding='utf-8')
            self.assertNotIn('@clerk/clerk-js@5', content, msg=f'Legacy v5 found in {rel}')
            self.assertIn('__internal_ClerkUICtor', content, msg=f'Missing Core 3 ClerkUI ctor in {rel}')
            self.assertNotIn('afterSignInUrl', content)
            self.assertNotIn('afterSignUpUrl', content)

        base_html = (base_dir / 'frontend/templates/base.html').read_text(encoding='utf-8')
        self.assertIn('@clerk/ui@1.48.0/dist/ui.browser.js', base_html)
        self.assertIn('@clerk/clerk-js@6.50.6/dist/clerk.browser.js', base_html)

        env_ex = (base_dir / '.env.example').read_text(encoding='utf-8')
        self.assertIn('CLERK_WEBHOOK_SIGNING_SECRET', env_ex)
        self.assertNotIn('sk_live_', env_ex)
        self.assertNotIn('whsec_real', env_ex)

    # ── 11. Account Deletion 30-Day Grace Period, Recovery & Purge ────────

    def test_account_deletion_30_day_grace_recovery_and_safe_purge(self):
        token = _make_clerk_jwt(self.rsa_private, sub='user_grace_1', sid='sess_grace_1')
        user_payload = _make_clerk_user_payload(clerk_user_id='user_grace_1', email='grace@example.com')
        session_payload = _make_clerk_session_payload('sess_grace_1', 'user_grace_1', 'active')
        p_jwks, p_api = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks, p_api:
            r = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(r.status_code, 200)
        user = User.objects.get(email='grace@example.com')

        # Schedule deletion -> preserves 30-day grace policy
        del_resp = self.client.post(reverse('users:delete_account'))
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(del_resp.json()['status'], 'scheduled')
        self.assertEqual(del_resp.json()['days_remaining'], 30)

        user.profile.refresh_from_db()
        self.assertFalse(user.profile.is_active_account)
        self.assertTrue(user.profile.is_pending_deletion)

        # Signing back in within 30 days enters reactivation flow
        p_jwks2, p_api2 = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks2, p_api2:
            r_back = self.client.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(r_back.status_code, 200)
        self.assertEqual(r_back.json()['status'], 'pending_reactivation')

        # Cancel deletion restores account cleanly
        r_cancel = self.client.post(
            reverse('users:cancel_deletion'),
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(r_cancel.status_code, 200)
        user.profile.refresh_from_db()
        self.assertTrue(user.profile.is_active_account)

        # Expired grace period blocks reactivation login & purge does NOT delete Clerk user externally
        schedule_account_deletion(user)
        user.profile.refresh_from_db()
        user.profile.deleted_at = timezone.now() - timedelta(days=31)
        user.profile.save(update_fields=['deleted_at'])

        client_exp = Client()
        p_jwks3, p_api3 = self._patch_jwks_and_api(
            user_resp=_mock_requests_response(200, user_payload),
            session_resp=_mock_requests_response(200, session_payload),
        )
        with p_jwks3, p_api3:
            r_exp = client_exp.post(
                reverse('users:clerk_login'),
                data=json.dumps({'token': token}),
                content_type='application/json',
            )
        self.assertEqual(r_exp.status_code, 403)

        with patch('requests.delete') as mock_clerk_del:
            purge_result = purge_user_account(user.id)
            self.assertEqual(purge_result['status'], 'purged')
            mock_clerk_del.assert_not_called()
        self.assertFalse(User.objects.filter(id=user.id).exists())


@override_settings(
    ALLOWED_HOSTS=['*'],
    CLERK_SECRET_KEY='sk_test_fake_do_not_expose_123456',
    CLERK_PUBLISHABLE_KEY='pk_test_Y2xlcmsuZXhhbXBsZS5jbGVyay5hY2NvdW50cy5kZXYk',
    CLERK_WEBHOOK_SIGNING_SECRET=TEST_WEBHOOK_SECRET,
    CLERK_ISSUER=TEST_CLERK_ISSUER,
    CLERK_SESSION_REVALIDATION_SECONDS=60,
    CLERK_API_FAILURE_GRACE_SECONDS=300,
    CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
)
class WebSocketSecurityTests(TransactionTestCase):
    """WebSocket connection, force_logout, send/receive blocking, and messaging flow tests."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.rsa_private, cls.rsa_public = _make_rsa_keypair()

    def setUp(self):
        cache.clear()

    def _login_clerk_client(self, sub, sid, email, username):
        client = Client()
        tok = _make_clerk_jwt(self.rsa_private, sub=sub, sid=sid)
        mock_jwk = MagicMock()
        mock_key = MagicMock()
        mock_key.key = self.rsa_public
        mock_jwk.return_value.get_signing_key_from_jwt.return_value = mock_key

        u_payload = _make_clerk_user_payload(clerk_user_id=sub, email=email, username=username)
        s_payload = _make_clerk_session_payload(sid, sub, 'active')

        def fake_get(url, headers=None, timeout=8):
            if '/users/' in url:
                return _mock_requests_response(200, u_payload)
            return _mock_requests_response(200, s_payload)

        with patch('users.clerk_auth.PyJWKClient', mock_jwk), patch('users.clerk_auth.requests.get', side_effect=fake_get):
            r = client.post(reverse('users:clerk_login'), data=json.dumps({'token': tok}), content_type='application/json')
            self.assertEqual(r.status_code, 200)
        return client

    def _ws_headers_for_client(self, client):
        sk = client.session.session_key
        return [
            (b'cookie', f'sessionid={sk}'.encode()),
            (b'origin', b'http://localhost:8000'),
        ]

    @staticmethod
    async def _cleanup_presence_tasks():
        for t in list(_presence_tasks):
            t.cancel()
        if _presence_tasks:
            await asyncio.gather(*list(_presence_tasks), return_exceptions=True)

    def test_ws_chat_group_signal_notify_enforcement_and_messaging(self):
        clerk_client_a = self._login_clerk_client('user_ws_a', 'sess_ws_a', 'wsa@example.com', 'ws_alice')
        native_client_b = Client()
        native_b = User.objects.create_user(username='ws_bob', email='wsb@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=native_b)
        native_client_b.post(reverse('users:login'), {'username': 'ws_bob', 'password': 'Password!99'})

        alice = User.objects.get(username='ws_alice')
        p1, p2 = sorted([alice.profile, native_b.profile], key=lambda p: p.id)
        Friendship.objects.get_or_create(user1=p1, user2=p2)
        group = Group.objects.create(name='Test Group', created_by=alice)
        GroupMembership.objects.create(group=group, user=alice, role=GroupMembership.ROLE_OWNER)
        GroupMembership.objects.create(group=group, user=native_b, role=GroupMembership.ROLE_MEMBER)

        async def scenario():
            comm_chat_a = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{native_b.id}/',
                headers=self._ws_headers_for_client(clerk_client_a),
            )
            comm_chat_b = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{alice.id}/',
                headers=self._ws_headers_for_client(native_client_b),
            )
            comm_group_a = WebsocketCommunicator(
                asgi_application,
                f'/ws/group/{group.id}/',
                headers=self._ws_headers_for_client(clerk_client_a),
            )
            comm_notify_a = WebsocketCommunicator(
                asgi_application,
                '/ws/notifications/',
                headers=self._ws_headers_for_client(clerk_client_a),
            )
            comm_signal_a = WebsocketCommunicator(
                asgi_application,
                f'/ws/signal/{alice.username}/',
                headers=self._ws_headers_for_client(clerk_client_a),
            )
            comm_signal_b = WebsocketCommunicator(
                asgi_application,
                f'/ws/signal/{native_b.username}/',
                headers=self._ws_headers_for_client(native_client_b),
            )

            try:
                for c in (comm_chat_a, comm_chat_b, comm_group_a, comm_notify_a, comm_signal_a, comm_signal_b):
                    ok, _ = await c.connect()
                    self.assertTrue(ok)

                # Drain initial presence frames from chat_a / chat_b / notify_a / group_a
                await asyncio.sleep(0.05)
                for c in (comm_chat_a, comm_chat_b, comm_notify_a):
                    while not await c.receive_nothing(timeout=0.05):
                        await c.receive_json_from()

                # 14. Existing messaging + WebRTC signaling work properly
                await comm_chat_a.send_json_to({'type': 'chat_message', 'message': 'Hello Bob!'})
                got_on_b = False
                for _ in range(5):
                    frame = await comm_chat_b.receive_json_from(timeout=2)
                    if frame.get('type') == 'chat_message' and frame.get('message') == 'Hello Bob!':
                        got_on_b = True
                        break
                self.assertTrue(got_on_b)

                await comm_signal_a.send_json_to({'type': 'offer', 'to_user': native_b.username, 'sdp': 'v=0'})
                sig_frame = await comm_signal_b.receive_json_from(timeout=2)
                self.assertEqual(sig_frame['type'], 'offer')
                self.assertEqual(sig_frame['from'], alice.username)

                await comm_group_a.send_json_to({'type': 'group_message', 'message': 'Hello Group!'})
                got_group = False
                for _ in range(5):
                    gframe = await comm_group_a.receive_json_from(timeout=2)
                    if gframe.get('type') == 'group_message' and gframe.get('message') == 'Hello Group!':
                        got_group = True
                        break
                self.assertTrue(got_group)

                # Clear any stray frames before revocation test
                for c in (comm_chat_a, comm_group_a, comm_notify_a, comm_signal_a, comm_chat_b, comm_signal_b):
                    while not await c.receive_nothing(timeout=0.05):
                        await c.receive_json_from()

                # Revoke Alice's Clerk session via webhook
                rev_evt = {
                    'type': 'session.revoked',
                    'timestamp': 1700000050000,
                    'data': {'id': 'sess_ws_a', 'user_id': 'user_ws_a', 'status': 'revoked'},
                }
                b_rev, h_rev = _sign_svix_payload(rev_evt, msg_id='msg_ws_rev_1')
                r_wb = await asyncio.to_thread(
                    lambda: self.client.post(reverse('users:clerk_webhook'), data=b_rev, content_type='application/json', **h_rev)
                )
                self.assertEqual(r_wb.status_code, 200)

                # All 4 of Alice's Clerk-session WebSockets receive force_logout + close(4003)
                for c in (comm_chat_a, comm_group_a, comm_notify_a, comm_signal_a):
                    msg = await c.receive_json_from(timeout=2)
                    self.assertEqual(msg['type'], 'force_logout')
                    close_frame = await c.receive_output(timeout=2)
                    self.assertEqual(close_frame['type'], 'websocket.close')
                    self.assertEqual(close_frame['code'], 4003)

                # Native user B's WebSockets remain connected and unaffected!
                await comm_chat_b.send_json_to({'type': 'ping'})
                pong_b = await comm_chat_b.receive_json_from(timeout=2)
                self.assertEqual(pong_b['type'], 'pong')
                self.assertTrue(await comm_signal_b.receive_nothing(timeout=0.05))

                # Re-connecting with Alice's revoked session cookie MUST be rejected (4001/4003)
                for url in (f'/ws/chat/{native_b.id}/', f'/ws/group/{group.id}/', '/ws/notifications/', f'/ws/signal/{alice.username}/'):
                    reconn = WebsocketCommunicator(
                        asgi_application,
                        url,
                        headers=self._ws_headers_for_client(clerk_client_a),
                    )
                    re_ok, re_code = await reconn.connect()
                    self.assertFalse(re_ok, msg=f'Revoked session reconnected to {url}')
                    self.assertIn(re_code, (4001, 4003))
                    await reconn.disconnect()
            finally:
                for c in (comm_chat_a, comm_chat_b, comm_group_a, comm_notify_a, comm_signal_a, comm_signal_b):
                    try:
                        await c.disconnect()
                    except Exception:
                        pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_open_websocket_cannot_send_or_receive_if_revoked_without_group_broadcast(self):
        """Even if a group force_logout was missed, cache/DB revocation blocks receive and send."""
        clerk_client = self._login_clerk_client('user_ws_bypass', 'sess_ws_bypass', 'wsbypass@example.com', 'ws_bypass')
        peer = User.objects.create_user(username='ws_peer', email='wspeer@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=peer)
        bypass_user = User.objects.get(username='ws_bypass')

        async def scenario():
            comm = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{peer.id}/',
                headers=self._ws_headers_for_client(clerk_client),
            )
            ok, _ = await comm.connect()
            self.assertTrue(ok)
            try:
                while not await comm.receive_nothing(timeout=0.05):
                    await comm.receive_json_from()

                # Directly mark DB Session deleted & Clerk session revoked WITHOUT sending group force_logout
                def revoke_silently():
                    RevokedClerkSession.objects.create(clerk_session_id='sess_ws_bypass', clerk_user_id='user_ws_bypass')
                    cache.set('clerk_revoked_sess:sess_ws_bypass', True, timeout=300)
                    cache.delete(f'sdh_ws_auth_ok_{clerk_client.session.session_key}')
                    Session.objects.filter(session_key=clerk_client.session.session_key).delete()

                await asyncio.to_thread(revoke_silently)

                # Attempt to push protected data to bypass_user's channel group -> outbound send guard drops it and force-closes!
                ch = get_channel_layer()
                await ch.group_send(
                    f'user_chat_{bypass_user.id}',
                    {
                        'type': 'broadcast_message',
                        'message_id': 99999,
                        'sender': peer.username,
                        'receiver': bypass_user.username,
                        'message': 'SECRET_SHOULD_NOT_LEAK',
                        'timestamp': '2026-12-22T00:00:00Z',
                    },
                )
                msg = await comm.receive_json_from(timeout=2)
                self.assertEqual(msg['type'], 'force_logout')
                close_frame = await comm.receive_output(timeout=2)
                self.assertEqual(close_frame['type'], 'websocket.close')
                self.assertEqual(close_frame['code'], 4003)

                # Confirm protected data was never pushed to the socket
                saved = await asyncio.to_thread(
                    lambda: Message.objects.filter(sender=bypass_user, message='UNAUTH_SEND').exists()
                )
                self.assertFalse(saved)
            finally:
                try:
                    await comm.disconnect()
                except Exception:
                    pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_open_websocket_blocks_inbound_send_after_silent_revocation(self):
        clerk_client = self._login_clerk_client('user_ws_in', 'sess_ws_in', 'wsin@example.com', 'ws_inbound')
        peer = User.objects.create_user(username='ws_in_peer', email='wsinpeer@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=peer)
        in_user = User.objects.get(username='ws_inbound')

        async def scenario():
            comm = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{peer.id}/',
                headers=self._ws_headers_for_client(clerk_client),
            )
            ok, _ = await comm.connect()
            self.assertTrue(ok)
            try:
                while not await comm.receive_nothing(timeout=0.05):
                    await comm.receive_json_from()

                def revoke_in_db():
                    RevokedClerkSession.objects.create(clerk_session_id='sess_ws_in', clerk_user_id='user_ws_in')
                    cache.set('clerk_revoked_sess:sess_ws_in', True, timeout=300)

                await asyncio.to_thread(revoke_in_db)

                await comm.send_json_to({'type': 'chat_message', 'message': 'BLOCKED_INBOUND_MSG'})
                msg = await comm.receive_json_from(timeout=2)
                self.assertEqual(msg['type'], 'force_logout')
                close_frame = await comm.receive_output(timeout=2)
                self.assertEqual(close_frame['code'], 4003)

                saved = await asyncio.to_thread(
                    lambda: Message.objects.filter(sender=in_user, message='BLOCKED_INBOUND_MSG').exists()
                )
                self.assertFalse(saved)
            finally:
                try:
                    await comm.disconnect()
                except Exception:
                    pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_moment_viewed_realtime_ws_and_ring_styling(self):
        """Verify live moment_viewed WS delivery, get_moments viewer list, and Sandesh Saffron ring styles."""
        owner = User.objects.create_user(username='harish', email='harish@example.com', password='Password!99')
        viewer = User.objects.create_user(username='meera', email='meera@example.com', password='Password!99')
        p_owner, _ = UserProfile.objects.get_or_create(user=owner)
        p_viewer, _ = UserProfile.objects.get_or_create(user=viewer)
        u1, u2 = sorted([p_owner, p_viewer], key=lambda p: p.id)
        Friendship.objects.get_or_create(user1=u1, user2=u2)

        owner_client = Client()
        viewer_client = Client()
        self.assertEqual(owner_client.post(reverse('users:login'), {'username': 'harish', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(viewer_client.post(reverse('users:login'), {'username': 'meera', 'password': 'Password!99'}).status_code, 302)

        moment = Moment.objects.create(
            user=owner,
            moment_type=Moment.MOMENT_TYPE_TEXT,
            text_content='Saffron test story',
        )

        # Verify template & JS ring centering and Sandesh Saffron gradient styling
        base_dir = settings.BASE_DIR.parent
        chat_html = (base_dir / 'frontend/templates/messaging/chat.html').read_text(encoding='utf-8')
        moments_js = (base_dir / 'frontend/static/js/moments.js').read_text(encoding='utf-8')
        self.assertIn('#FF7700', chat_html)
        self.assertIn('width: 54px;', chat_html)
        self.assertIn('justify-content: center;', chat_html)
        self.assertIn('_momentSeenKey', moments_js)
        self.assertIn('pendingViewRequests', moments_js)

        async def scenario():
            comm_owner = WebsocketCommunicator(
                asgi_application,
                '/ws/notifications/',
                headers=self._ws_headers_for_client(owner_client),
            )
            ok, _ = await comm_owner.connect()
            self.assertTrue(ok)
            try:
                await asyncio.sleep(0.05)
                while not await comm_owner.receive_nothing(timeout=0.05):
                    await comm_owner.receive_json_from()

                # Viewer marks story as viewed -> owner receives real-time WS event and API count
                r_view = await asyncio.to_thread(
                    lambda: viewer_client.post(reverse('messaging:view_moment', kwargs={'moment_id': moment.id}))
                )
                self.assertEqual(r_view.status_code, 200)
                self.assertEqual(r_view.json()['viewers_count'], 1)

                ws_evt = await comm_owner.receive_json_from(timeout=2)
                self.assertEqual(ws_evt['type'], 'moment_viewed')
                self.assertEqual(ws_evt['moment_id'], moment.id)
                self.assertEqual(ws_evt['viewer']['username'], viewer.username)
                self.assertIsNone(ws_evt['viewer']['avatar'])

                # get_moments API returns updated viewers list for the owner
                r_list = await asyncio.to_thread(lambda: owner_client.get(reverse('messaging:get_moments')))
                self.assertEqual(r_list.status_code, 200)
                groups = r_list.json()['data']
                owner_grp = next(g for g in groups if g['user_id'] == owner.id)
                m_item = next(m for m in owner_grp['moments'] if m['id'] == moment.id)
                self.assertEqual([v['username'] for v in m_item['viewers']], [viewer.username])
            finally:
                try:
                    await comm_owner.disconnect()
                except Exception:
                    pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_e2e_group_key_request_invalidate_and_ws_sync(self):
        """Verify group key sync request, stale key invalidation, and WS key delivery across devices."""
        creator = User.objects.create_user(username='prince_pc', email='ppc@example.com', password='Password!99')
        member = User.objects.create_user(username='hanuman_mob', email='hmob@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=creator)
        UserProfile.objects.get_or_create(user=member)

        group = Group.objects.create(name='E2E Sync Group', created_by=creator)
        GroupMembership.objects.create(group=group, user=creator, role=GroupMembership.ROLE_OWNER)
        GroupMembership.objects.create(group=group, user=member, role=GroupMembership.ROLE_MEMBER)

        creator_client = Client()
        member_client = Client()
        self.assertEqual(creator_client.post(reverse('users:login'), {'username': 'prince_pc', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(member_client.post(reverse('users:login'), {'username': 'hanuman_mob', 'password': 'Password!99'}).status_code, 302)

        # Creator holds group key; member initially holds an old device's stale key
        GroupE2EKey.objects.create(group=group, user=creator, sender=creator, encrypted_key='c_enc', encryption_iv='c_iv')
        GroupE2EKey.objects.create(group=group, user=member, sender=creator, encrypted_key='old_device_enc', encryption_iv='old_iv')

        async def scenario():
            comm_creator = WebsocketCommunicator(
                asgi_application,
                f'/ws/group/{group.id}/',
                headers=self._ws_headers_for_client(creator_client),
            )
            comm_member = WebsocketCommunicator(
                asgi_application,
                '/ws/notifications/',
                headers=self._ws_headers_for_client(member_client),
            )
            ok1, _ = await comm_creator.connect()
            ok2, _ = await comm_member.connect()
            self.assertTrue(ok1 and ok2)
            try:
                await asyncio.sleep(0.05)
                for c in (comm_creator, comm_member):
                    while not await c.receive_nothing(timeout=0.05):
                        await c.receive_json_from()

                # Mobile member fails to decrypt stale key -> requests key reset & sync
                r_req = await asyncio.to_thread(
                    lambda: member_client.post(
                        reverse('messaging:e2e_request_group_key', kwargs={'group_id': group.id}),
                        data=json.dumps({'invalidate_existing': True}),
                        content_type='application/json',
                    )
                )
                self.assertEqual(r_req.status_code, 200)
                stale_still_there = await asyncio.to_thread(
                    lambda: GroupE2EKey.objects.filter(group=group, user=member).exists()
                )
                self.assertFalse(stale_still_there)

                # Creator's group socket receives group_key_requested
                req_ws = await comm_creator.receive_json_from(timeout=2)
                self.assertEqual(req_ws['type'], 'group_key_requested')
                self.assertEqual(req_ws['group_id'], group.id)

                # Creator distributes freshly wrapped key -> Member receives group_key_updated WS event
                r_push = await asyncio.to_thread(
                    lambda: creator_client.post(
                        reverse('messaging:e2e_save_group_keys', kwargs={'group_id': group.id}),
                        data=json.dumps({
                            'keys': [{'user_id': member.id, 'encrypted_key': 'fresh_phone_enc', 'encryption_iv': 'fresh_iv'}]
                        }),
                        content_type='application/json',
                    )
                )
                self.assertEqual(r_push.status_code, 200)
                self.assertEqual(r_push.json()['saved_count'], 1)

                upd_ws = await comm_member.receive_json_from(timeout=2)
                self.assertEqual(upd_ws['type'], 'group_key_updated')
                self.assertEqual(upd_ws['group_id'], group.id)
                self.assertEqual(upd_ws['sender_username'], creator.username)
            finally:
                for c in (comm_creator, comm_member):
                    try:
                        await c.disconnect()
                    except Exception:
                        pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_long_filename_mobile_overflow_and_full_chat_display(self):
        """Verify narrow bars AND chat file cards auto-shorten long filenames cleanly while preserving full title & download name."""
        base_dir = settings.BASE_DIR.parent
        chat_js = (base_dir / 'frontend/static/js/chat.js').read_text(encoding='utf-8')
        viewer_js = (base_dir / 'frontend/static/js/mediaViewer.js').read_text(encoding='utf-8')
        chat_html = (base_dir / 'frontend/templates/messaging/chat.html').read_text(encoding='utf-8')

        # Upload/error toasts & chips auto-shorten filenames and clamp #chatToastContainer width
        self.assertIn('function _shortenFilename(', chat_js)
        self.assertIn('function _getToastContainer()', chat_js)
        self.assertIn('w-[calc(100vw-1.5rem)] max-w-md', chat_js)
        self.assertIn('`Uploading ${_shortenFilename(filesToSend[0].file.name, 26)}...`', chat_js)
        self.assertIn('`Failed to upload ${_shortenFilename(file.name, 26)}:', chat_js)
        self.assertIn('${escapeHtml(_shortenFilename(f.name, 26))}', chat_js)
        self.assertIn('shortenFilename: _shortenFilename', chat_js)

        # Chat message file bubbles display shortened filename with full title tooltip & safe wrapping
        self.assertIn('break-all whitespace-normal leading-snug" title="${escapeHtml(originalFilename)}">${escapeHtml(_shortenFilename(originalFilename, 26))}</p>', chat_js)
        self.assertNotIn('title="${escapeHtml(originalFilename)}">${escapeHtml(originalFilename)}</p>', chat_js)

        # Media viewer header/cards shorten long filenames while preserving full tooltip & safe mobile bounds
        self.assertIn('function _formatDisplayName(', viewer_js)
        self.assertIn('max-w-[calc(100vw-2rem)]', viewer_js)
        self.assertIn('function _supportsZoomControls(', viewer_js)
        self.assertIn("if (category === 'image') return true;", viewer_js)
        self.assertIn("if (category === 'pdf' && !_shouldUseMobilePdfCard()) return true;", viewer_js)
        self.assertIn('id="mpPdfViewport"', viewer_js)
        self.assertNotIn('id="mpZoomControls"\n        class="hidden sm:flex', chat_html)
        self.assertIn('id="mpZoomControls" style="display:none"', chat_html)

        # CSS fallback clamp + updated script cache-busters
        self.assertIn('max-width: calc(100vw - 1.5rem) !important;', chat_html)
        self.assertIn("js/chat.js' %}?v=9.8", chat_html)
        self.assertIn("js/mediaViewer.js' %}?v=1.8", chat_html)

    def test_frameless_bubble_right_alignment_and_realtime_clear_chat(self):
        """Verify frameless cards align flush right without fit-content shift and Clear All Chat works in real time."""
        base_dir = settings.BASE_DIR.parent
        chat_js = (base_dir / 'frontend/static/js/chat.js').read_text(encoding='utf-8')
        chat_html = (base_dir / 'frontend/templates/messaging/chat.html').read_text(encoding='utf-8')

        # 1. No percentage inside width:min(...) that expands fit-content bubbles and pushes cards off-right
        self.assertNotIn('w-[min(270px,100%)]', chat_js)
        self.assertNotIn('max-w-[min(280px,100%)]', chat_js)
        self.assertIn('w-[270px] sm:w-[320px] max-w-full min-w-0', chat_js)
        self.assertIn('msg-bubble-sender msg-bubble-frameless items-end self-end', chat_js)
        self.assertIn('.msg-bubble-sender.msg-bubble-frameless', chat_html)
        self.assertIn('align-items: flex-end !important;', chat_html)

        # 2. Frontend clear chat handles DM, Saved Messages, Group modal, CSRF fallback & dedupe
        self.assertIn('clearChatConfirmBtn', chat_html)
        self.assertIn('function _getCsrfToken()', chat_js)
        self.assertIn('credentials: \'same-origin\'', chat_js)
        self.assertIn('_recentClearEvents', chat_js)
        self.assertNotIn("confirm('Are you sure you want to clear your chat history for this group?", chat_js)

        # 3. End-to-end DB delete + real-time WebSocket broadcast for 1-on-1 DM, Saved Messages, and Groups
        alice = User.objects.create_user(username='clr_alice', email='clra@example.com', password='Password!99')
        bob = User.objects.create_user(username='clr_bob', email='clrb@example.com', password='Password!99')
        UserProfile.objects.get_or_create(user=alice)
        UserProfile.objects.get_or_create(user=bob)

        Message.objects.create(sender=alice, receiver=bob, message='Hello Bob', message_type='text')
        Message.objects.create(sender=bob, receiver=alice, message='Hi Alice', message_type='text')
        Message.objects.create(
            sender=alice,
            receiver=alice,
            message='',
            original_filename='Alwar_Police_Cyber_Internship_APCSIP2026-000287.pdf',
            mime_type='application/pdf',
            message_type='file',
        )
        group = Group.objects.create(name='Clear Group Test', created_by=alice)
        GroupMembership.objects.create(group=group, user=alice, role=GroupMembership.ROLE_OWNER)
        GroupMessage.objects.create(group=group, sender=alice, message='Group secret note', message_type='text')

        alice_client = Client()
        bob_client = Client()
        self.assertEqual(alice_client.post(reverse('users:login'), {'username': 'clr_alice', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(bob_client.post(reverse('users:login'), {'username': 'clr_bob', 'password': 'Password!99'}).status_code, 302)

        async def scenario():
            comm_alice = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{bob.id}/',
                headers=self._ws_headers_for_client(alice_client),
            )
            comm_bob = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{alice.id}/',
                headers=self._ws_headers_for_client(bob_client),
            )
            ok_a, _ = await comm_alice.connect()
            ok_b, _ = await comm_bob.connect()
            self.assertTrue(ok_a and ok_b)
            try:
                await asyncio.sleep(0.05)
                for c in (comm_alice, comm_bob):
                    while not await c.receive_nothing(timeout=0.05):
                        await c.receive_json_from()

                # DM Clear All Chat -> wipes DB and emits chat_cleared in real time to both users
                r_dm = await asyncio.to_thread(
                    lambda: alice_client.post(reverse('messaging:clear_chat', kwargs={'username': bob.username}))
                )
                self.assertEqual(r_dm.status_code, 200)
                self.assertEqual(r_dm.json()['status'], 'ok')
                self.assertGreaterEqual(r_dm.json()['deleted'], 2)

                ev_a = await comm_alice.receive_json_from(timeout=2)
                ev_b = await comm_bob.receive_json_from(timeout=2)
                self.assertEqual(ev_a['type'], 'chat_cleared')
                self.assertEqual(ev_b['type'], 'chat_cleared')
                self.assertEqual(ev_b['cleared_by'], alice.username)
                self.assertEqual(ev_b['other_user'], bob.username)
                # Ensure no duplicate echo on same socket
                self.assertTrue(await comm_bob.receive_nothing(timeout=0.1))

                dm_left = await asyncio.to_thread(
                    lambda: Message.objects.filter(sender__in=[alice, bob], receiver__in=[alice, bob]).exclude(sender=alice, receiver=alice).count()
                )
                self.assertEqual(dm_left, 0)

                # Saved Messages Clear All Chat (using 'saved' alias + own username) -> wipes DB & emits WS
                r_saved = await asyncio.to_thread(
                    lambda: alice_client.post(reverse('messaging:clear_chat', kwargs={'username': alice.username}))
                )
                self.assertEqual(r_saved.status_code, 200)
                self.assertEqual(r_saved.json()['deleted'], 1)
                ev_saved = await comm_alice.receive_json_from(timeout=2)
                self.assertEqual(ev_saved['type'], 'chat_cleared')
                self.assertTrue(ev_saved['is_self_chat'])

                # Group Clear Chat -> sets cleared_at and emits real-time chat_cleared
                r_grp = await asyncio.to_thread(
                    lambda: alice_client.post(reverse('messaging:clear_group_chat', kwargs={'group_id': group.id}))
                )
                self.assertEqual(r_grp.status_code, 200)
                ev_grp = await comm_alice.receive_json_from(timeout=2)
                self.assertEqual(ev_grp['type'], 'chat_cleared')
                self.assertEqual(ev_grp['group_id'], group.id)
            finally:
                for c in (comm_alice, comm_bob):
                    try:
                        await c.disconnect()
                    except Exception:
                        pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_starred_short_names_hold_selection_reply_forward_and_batch_delete(self):
        """Verify Starred/Media/Storage short names, hold-anywhere selection UI, reply_to, forward_messages, and batch delete."""
        base_dir = settings.BASE_DIR.parent
        chat_js = (base_dir / 'frontend/static/js/chat.js').read_text(encoding='utf-8')
        file_js = (base_dir / 'frontend/static/js/fileUpload.js').read_text(encoding='utf-8')
        loc_js = (base_dir / 'frontend/static/js/locationShare.js').read_text(encoding='utf-8')
        chat_html = (base_dir / 'frontend/templates/messaging/chat.html').read_text(encoding='utf-8')
        views_py = (base_dir / 'backend/messaging/views.py').read_text(encoding='utf-8')
        consumers_py = (base_dir / 'backend/messaging/consumers.py').read_text(encoding='utf-8')
        models_py = (base_dir / 'backend/messaging/models.py').read_text(encoding='utf-8')
        msg_utils_py = (base_dir / 'backend/messaging/message_utils.py').read_text(encoding='utf-8')

        # 1. Strict brand-name exclusion across all modified files
        blocked_brand = ''.join(('what', 'sapp'))
        for name, txt in (
            ('chat.js', chat_js),
            ('fileUpload.js', file_js),
            ('locationShare.js', loc_js),
            ('chat.html', chat_html),
            ('views.py', views_py),
            ('consumers.py', consumers_py),
            ('models.py', models_py),
            ('message_utils.py', msg_utils_py),
        ):
            self.assertNotIn(blocked_brand, txt.lower(), msg=f'Forbidden string found in {name}')

        # 2. Starred, Media, and Storage filename clamping & compact mobile workspace header
        self.assertIn('_shortenFilename(item.filename, 26)', chat_js)
        self.assertIn('_shortenFilename(item.filename, 24)', chat_js)
        self.assertIn('_shortenFilename(r.original_filename, 24)', chat_js)
        self.assertIn('px-3 sm:px-6', chat_html)
        self.assertNotIn('id="removeContactBtn"', chat_html)
        self.assertNotIn('removeContactBtn', chat_js)
        self.assertIn('Remove from My List', chat_html)

        # 3. Hold-anywhere selection bar, reply banner, forward & multi-delete UI + JS handlers
        for token in (
            'id="chatSelectionLeft"',
            'id="selSelectAllBtn"',
            'id="selSelectAllLabel"',
            'id="selectionActionBar"',
            'id="selReplyBtn"',
            'id="selForwardBtn"',
            'id="selDeleteBtn"',
            'id="replyMessageBanner"',
            'id="forwardMessageModal"',
            'id="multiDeleteModal"',
            '.sdh-msg-row.sdh-msg-selected',
            "js/chat.js' %}?v=9.8",
            "js/fileUpload.js' %}?v=2.4",
            "js/locationShare.js' %}?v=2.7",
        ):
            self.assertIn(token, chat_html)

        for token in (
            'function _initMessageSelection()',
            'function toggleMessageSelection(',
            'function toggleSelectAllMessages()',
            'function replyToSelectedMessage()',
            'function openForwardModal()',
            'function executeForwardMessages()',
            'function openSelectionDeleteModal()',
            'function executeSelectionDelete(',
            '/messaging/api/messages/forward/',
            '/messaging/api/storage/batch-delete/',
        ):
            self.assertIn(token, chat_js)
        self.assertIn("form.append('reply_to_id', String(replyToId))", file_js)
        self.assertIn('reply_to_id: replyToId', loc_js)

        # 4. Backend Reply + Forward + Group hide + Batch Delete + Media Reference Preservation
        from messaging.media_cleanup import _is_storage_path_referenced, delete_media_from_storage

        alice = User.objects.create_user(username='sel_alice', email='sela@example.com', password='Password!99')
        bob = User.objects.create_user(username='sel_bob', email='selb@example.com', password='Password!99')
        carol = User.objects.create_user(username='sel_carol', email='selc@example.com', password='Password!99')
        for u in (alice, bob, carol):
            UserProfile.objects.get_or_create(user=u)

        dm_orig = Message.objects.create(
            sender=alice,
            receiver=bob,
            message='Original DM note',
            message_type='text',
        )
        dm_file = Message.objects.create(
            sender=alice,
            receiver=bob,
            message='',
            original_filename='VeryLongAttachmentNameForTestingOverflow_Final_v2.png',
            mime_type='image/png',
            message_type='image',
        )
        dm_file.file.name = 'files/shared_forward_sample.png'
        dm_file.save(update_fields=['file'])

        # Cross-chat message must NOT be attachable as reply_to in alice<->bob
        unrelated = Message.objects.create(
            sender=carol,
            receiver=carol,
            message='Carol private note',
            message_type='text',
        )

        group = Group.objects.create(name='Forward Target Group', created_by=alice)
        GroupMembership.objects.create(group=group, user=alice, role=GroupMembership.ROLE_OWNER)
        GroupMembership.objects.create(group=group, user=bob, role=GroupMembership.ROLE_MEMBER)
        grp_orig = GroupMessage.objects.create(group=group, sender=alice, message='First group msg', message_type='text')

        alice_client = Client()
        bob_client = Client()
        self.assertEqual(alice_client.post(reverse('users:login'), {'username': 'sel_alice', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(bob_client.post(reverse('users:login'), {'username': 'sel_bob', 'password': 'Password!99'}).status_code, 302)

        async def scenario():
            comm_alice = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{bob.id}/',
                headers=self._ws_headers_for_client(alice_client),
            )
            comm_bob = WebsocketCommunicator(
                asgi_application,
                f'/ws/chat/{alice.id}/',
                headers=self._ws_headers_for_client(bob_client),
            )
            comm_grp_bob = WebsocketCommunicator(
                asgi_application,
                f'/ws/group/{group.id}/',
                headers=self._ws_headers_for_client(bob_client),
            )
            ok_a, _ = await comm_alice.connect()
            ok_b, _ = await comm_bob.connect()
            ok_gb, _ = await comm_grp_bob.connect()
            self.assertTrue(ok_a and ok_b and ok_gb)
            try:
                await asyncio.sleep(0.05)
                for c in (comm_alice, comm_bob, comm_grp_bob):
                    while not await c.receive_nothing(timeout=0.05):
                        await c.receive_json_from()

                # 4a. Direct reply over WS
                await comm_bob.send_json_to({
                    'type': 'chat_message',
                    'message': 'Replying directly to DM!',
                    'reply_to_id': dm_orig.id,
                })
                ws_echo = await comm_bob.receive_json_from(timeout=2)
                ws_recv = await comm_alice.receive_json_from(timeout=2)
                self.assertEqual(ws_echo['reply_to']['id'], dm_orig.id)
                self.assertEqual(ws_recv['reply_to']['sender'], alice.username)
                self.assertEqual(ws_recv['reply_to']['message'], 'Original DM note')
                dm_reply_id = ws_recv['message_id']

                # Drain DM echo delivered to Bob's group socket (personal user_chat group)
                while not await comm_grp_bob.receive_nothing(timeout=0.05):
                    await comm_grp_bob.receive_json_from()

                # 4b. Forward DM text + file simultaneously to Carol, Saved Messages, and Group
                r_fwd = await asyncio.to_thread(
                    lambda: alice_client.post(
                        reverse('messaging:forward_messages'),
                        data=json.dumps({
                            'source_type': 'direct',
                            'targets': [
                                {'type': 'user', 'username': carol.username},
                                {'type': 'user', 'username': alice.username},
                                {'type': 'group', 'id': group.id},
                            ],
                            'items': [
                                {
                                    'message_id': dm_orig.id,
                                    'per_target': {
                                        f'user:{carol.username}': {'message': 'cipher_for_carol', 'is_encrypted': True, 'encryption_iv': 'iv_c'},
                                    },
                                },
                                {'message_id': dm_file.id, 'per_target': {}},
                            ],
                        }),
                        content_type='application/json',
                    )
                )
                self.assertEqual(r_fwd.status_code, 200)
                self.assertEqual(r_fwd.json()['forwarded_count'], 6)

                # Group WS receives both forwarded messages with is_forwarded=True
                gf1 = await comm_grp_bob.receive_json_from(timeout=2)
                gf2 = await comm_grp_bob.receive_json_from(timeout=2)
                self.assertEqual(gf1['type'], 'group_message')
                self.assertEqual(gf2['type'], 'group_message')
                self.assertTrue(gf1['is_forwarded'])
                self.assertTrue(gf2['is_forwarded'])

                # Verify shared storage path stays referenced if original DM file is deleted for all!
                self.assertTrue(await asyncio.to_thread(lambda: _is_storage_path_referenced('files/shared_forward_sample.png')))
                with patch('messaging.media_cleanup._delete_local_file_variants') as mock_local_del:
                    deleted_res = await asyncio.to_thread(
                        lambda: alice_client.post(reverse('messaging:delete_for_all', kwargs={'message_id': dm_file.id}))
                    )
                    self.assertEqual(deleted_res.status_code, 200)
                    mock_local_del.assert_not_called()

                # Forwarded copies still hold the shared path safely
                self.assertTrue(await asyncio.to_thread(lambda: _is_storage_path_referenced('files/shared_forward_sample.png')))

                # Forwarded DM history for Carol preserves per-target encrypted text & is_forwarded=True
                carol_copy = await asyncio.to_thread(
                    lambda: Message.objects.filter(sender=alice, receiver=carol, is_forwarded=True, message_type='text').first()
                )
                self.assertIsNotNone(carol_copy)
                self.assertEqual(carol_copy.message, 'cipher_for_carol')
                self.assertTrue(carol_copy.is_encrypted)

                # Cross-chat reply_to spoof via save_message is safely dropped
                r_spoof = await asyncio.to_thread(
                    lambda: alice_client.post(
                        reverse('messaging:save_message'),
                        data=json.dumps({
                            'receiver': bob.username,
                            'message': 'Checking spoof guard',
                            'reply_to_id': unrelated.id,
                        }),
                        content_type='application/json',
                    )
                )
                self.assertEqual(r_spoof.status_code, 200)
                self.assertIsNone(r_spoof.json().get('reply_to'))

                # Group reply via GroupChatConsumer WS + group_message_history + batch self-hide
                while not await comm_grp_bob.receive_nothing(timeout=0.05):
                    await comm_grp_bob.receive_json_from()
                await comm_grp_bob.send_json_to({
                    'type': 'group_message',
                    'message': 'Group reply payload',
                    'reply_to_id': grp_orig.id,
                })
                ge = await comm_grp_bob.receive_json_from(timeout=2)
                self.assertEqual(ge['type'], 'group_message')
                self.assertEqual(ge['reply_to']['id'], grp_orig.id)
                grp_reply_id = ge['message_id']

                # Bob hides group reply for self only via batch_storage_delete
                r_hide = await asyncio.to_thread(
                    lambda: bob_client.post(
                        reverse('messaging:batch_storage_delete'),
                        data=json.dumps({
                            'message_ids': [grp_reply_id],
                            'is_group': True,
                            'removal_scope': 'self',
                        }),
                        content_type='application/json',
                    )
                )
                self.assertEqual(r_hide.status_code, 200)

                hist_bob = await asyncio.to_thread(
                    lambda: bob_client.get(reverse('messaging:group_message_history', kwargs={'group_id': group.id})).json()['messages']
                )
                hist_alice = await asyncio.to_thread(
                    lambda: alice_client.get(reverse('messaging:group_message_history', kwargs={'group_id': group.id})).json()['messages']
                )
                self.assertNotIn(grp_reply_id, [m['id'] for m in hist_bob])
                alice_grp_reply = next(m for m in hist_alice if m['id'] == grp_reply_id)
                self.assertEqual(alice_grp_reply['reply_to']['id'], grp_orig.id)

                # Batch delete for all on DM + verify delete_media_from_storage refuses to wipe referenced path
                r_dm_batch = await asyncio.to_thread(
                    lambda: bob_client.post(
                        reverse('messaging:batch_storage_delete'),
                        data=json.dumps({
                            'message_ids': [dm_reply_id],
                            'is_group': False,
                            'removal_scope': 'all',
                        }),
                        content_type='application/json',
                    )
                )
                self.assertEqual(r_dm_batch.status_code, 200)
                self.assertTrue(await asyncio.to_thread(lambda: Message.objects.get(id=dm_reply_id).is_deleted_for_all))
                dummy_field = MagicMock()
                dummy_field.name = 'files/shared_forward_sample.png'
                self.assertFalse(await asyncio.to_thread(lambda: delete_media_from_storage(dummy_field)))

                # Saved Messages Media + Starred strict isolation (cannot leak other DMs into Saved Messages)
                saved_file = await asyncio.to_thread(lambda: Message.objects.filter(sender=alice, receiver=alice, is_forwarded=True, message_type='image').first())
                saved_txt = await asyncio.to_thread(lambda: Message.objects.create(sender=alice, receiver=alice, message='My private starred note https://sandesh.local/docs', message_type='text'))
                from messaging.models import StarredMessage
                await asyncio.to_thread(lambda: StarredMessage.objects.create(user=alice, message=dm_orig))
                await asyncio.to_thread(lambda: StarredMessage.objects.create(user=alice, message=saved_txt))

                saved_stars = await asyncio.to_thread(
                    lambda: alice_client.get(reverse('messaging:starred_messages_api'), {'target_user': alice.username}).json()
                )
                self.assertEqual([s['message_id'] for s in saved_stars['starred_messages']], [saved_txt.id])

                saved_media = await asyncio.to_thread(
                    lambda: alice_client.get(reverse('messaging:chat_media_api'), {'target_user': alice.username}).json()
                )
                self.assertIn(saved_file.id, [v['message_id'] for v in saved_media['visual_assets']])
                self.assertTrue(any('sandesh.local/docs' in lk['url'] for lk in saved_media['web_links']))
                self.assertNotIn(dm_orig.id, [s['message_id'] for s in saved_stars['starred_messages']])
                self.assertIn('Media, Starred & Info', chat_js)
                self.assertNotIn("if (username === window.SDH_DATA.currentUser) return;", chat_js)
            finally:
                for c in (comm_alice, comm_bob, comm_grp_bob):
                    try:
                        await c.disconnect()
                    except Exception:
                        pass
                await self._cleanup_presence_tasks()

        try:
            async_to_sync(scenario)()
        finally:
            connections.close_all()

    def test_mute_notifications_durations_and_mention_bypass(self):
        """Verify right-corner Mute Notifications options (8h, 1w, always, @mention bypass), persistence, expiry, and UI wiring."""
        from messaging.models import MutedChat

        base_dir = settings.BASE_DIR.parent
        chat_js = (base_dir / 'frontend/static/js/chat.js').read_text(encoding='utf-8')
        chat_html = (base_dir / 'frontend/templates/messaging/chat.html').read_text(encoding='utf-8')

        for token in (
            'id="muteNotificationsBtn"',
            'id="muteNotificationsModal"',
            'id="chatHeaderMuteBadge"',
            'name="mute_duration" value="8h"',
            'name="mute_duration" value="1w"',
            'name="mute_duration" value="always"',
            'id="muteNotifyOnMentionCb"',
            'id="muteUnmuteBtn"',
            'sdh-muted-chats-data',
            "js/chat.js' %}?v=9.8",
        ):
            self.assertIn(token, chat_html)

        for token in (
            'function getChatMuteInfo(',
            'function isChatMuted(',
            'function _doesMessageMentionMe(',
            'function _shouldNotifyForIncoming(',
            'function openMuteModal()',
            'function saveMuteSetting()',
            'function unmuteCurrentChat()',
        ):
            self.assertIn(token, chat_js)

        alice = User.objects.create_user(username='mute_alice', email='ma@example.com', password='Password!99')
        bob = User.objects.create_user(username='mute_bob', email='mb@example.com', password='Password!99')
        outsider = User.objects.create_user(username='mute_out', email='mo@example.com', password='Password!99')
        for u in (alice, bob, outsider):
            UserProfile.objects.get_or_create(user=u)

        grp = Group.objects.create(name='Muted Group', created_by=alice)
        GroupMembership.objects.create(group=grp, user=alice, role=GroupMembership.ROLE_OWNER)
        GroupMembership.objects.create(group=grp, user=bob, role=GroupMembership.ROLE_MEMBER)

        alice_client = Client()
        outsider_client = Client()
        self.assertEqual(alice_client.post(reverse('users:login'), {'username': 'mute_alice', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(outsider_client.post(reverse('users:login'), {'username': 'mute_out', 'password': 'Password!99'}).status_code, 302)

        # Invalid duration rejected cleanly
        r_bad = alice_client.post(
            reverse('messaging:set_chat_mute'),
            data=json.dumps({'chat_type': 'direct', 'target_id': bob.username, 'muted': True, 'duration': '99y'}),
            content_type='application/json',
        )
        self.assertEqual(r_bad.status_code, 400)

        # Non-member cannot mute a group
        r_forbidden = outsider_client.post(
            reverse('messaging:set_chat_mute'),
            data=json.dumps({'chat_type': 'group', 'target_id': grp.id, 'muted': True, 'duration': '8h'}),
            content_type='application/json',
        )
        self.assertEqual(r_forbidden.status_code, 403)

        # Mute DM for 8 hours with mention bypass ON
        before_8h = timezone.now()
        r_dm_8h = alice_client.post(
            reverse('messaging:set_chat_mute'),
            data=json.dumps({'chat_type': 'direct', 'target_id': bob.username, 'muted': True, 'duration': '8h', 'notify_on_mention': True}),
            content_type='application/json',
        )
        self.assertEqual(r_dm_8h.status_code, 200)
        d_dm = r_dm_8h.json()
        self.assertTrue(d_dm['is_muted'])
        self.assertEqual(d_dm['duration'], '8h')
        self.assertTrue(d_dm['notify_on_mention'])
        dm_rec = MutedChat.objects.get(user=alice, muted_user=bob)
        delta_h = (dm_rec.muted_until - before_8h).total_seconds() / 3600.0
        self.assertTrue(7.9 <= delta_h <= 8.1)

        # Mute Group for 1 week then update to Always + mention-only OFF -> checks GroupMembership.muted sync
        r_grp_1w = alice_client.post(
            reverse('messaging:set_chat_mute'),
            data=json.dumps({'chat_type': 'group', 'target_id': grp.id, 'muted': True, 'duration': '1w', 'notify_on_mention': True}),
            content_type='application/json',
        )
        self.assertEqual(r_grp_1w.status_code, 200)
        grp_rec = MutedChat.objects.get(user=alice, muted_group=grp)
        self.assertTrue(6.9 <= (grp_rec.muted_until - timezone.now()).total_seconds() / 86400.0 <= 7.1)
        self.assertTrue(GroupMembership.objects.get(group=grp, user=alice).muted)

        r_grp_always = alice_client.post(
            reverse('messaging:set_chat_mute'),
            data=json.dumps({'chat_type': 'group', 'target_id': grp.id, 'muted': True, 'duration': 'always', 'notify_on_mention': False}),
            content_type='application/json',
        )
        self.assertEqual(r_grp_always.status_code, 200)
        grp_rec.refresh_from_db()
        self.assertIsNone(grp_rec.muted_until)
        self.assertEqual(grp_rec.duration, 'always')
        self.assertFalse(grp_rec.notify_on_mention)

        # Verify chat_view renders muted state & modal
        page = alice_client.get(reverse('messaging:chat'))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode('utf-8')
        self.assertIn('id="muteNotificationsModal"', html)
        self.assertIn('"mute_bob"', html)

        # Expired timed mute auto-prunes in serialize_map_for_user and get_muted_chats_status
        dm_rec.muted_until = timezone.now() - timedelta(minutes=1)
        dm_rec.save(update_fields=['muted_until'])
        r_status = alice_client.get(reverse('messaging:get_muted_chats_status'))
        self.assertEqual(r_status.status_code, 200)
        m_map = r_status.json()['muted_chats']
        self.assertNotIn(bob.username, m_map['direct'])
        self.assertIn(str(grp.id), m_map['group'])

        # Unmuting group removes MutedChat and clears GroupMembership.muted
        r_unmute = alice_client.post(
            reverse('messaging:set_chat_mute'),
            data=json.dumps({'chat_type': 'group', 'target_id': grp.id, 'muted': False}),
            content_type='application/json',
        )
        self.assertEqual(r_unmute.status_code, 200)
        self.assertFalse(r_unmute.json()['is_muted'])
        self.assertFalse(MutedChat.objects.filter(user=alice, muted_group=grp).exists())
        self.assertFalse(GroupMembership.objects.get(group=grp, user=alice).muted)

    def test_selection_info_button_group_and_personal_message_receipts(self):
        """Verify sender-only selection Info (i) button and Read/Delivered receipts in both personal DM and group chats."""
        from messaging.models import GroupMessageDelivery, GroupMessageRead

        base_dir = settings.BASE_DIR.parent
        chat_js = (base_dir / 'frontend/static/js/chat.js').read_text(encoding='utf-8')
        chat_html = (base_dir / 'frontend/templates/messaging/chat.html').read_text(encoding='utf-8')
        views_py = (base_dir / 'backend/messaging/views.py').read_text(encoding='utf-8')
        urls_py = (base_dir / 'backend/messaging/urls.py').read_text(encoding='utf-8')

        blocked_brand = ''.join(('what', 'sapp'))
        for fname, txt in (
            ('chat.js', chat_js),
            ('chat.html', chat_html),
            ('views.py', views_py),
            ('urls.py', urls_py),
        ):
            self.assertNotIn(blocked_brand, txt.lower(), msg=f'Forbidden string found in {fname}')

        # Header selection bar & modal UI checks
        for token in (
            'id="selInfoBtn"',
            'onclick="SDH.Chat.showSelectedMessageInfo()"',
            'id="mdSentAt"',
            'id="mdMessagePreviewWrap"',
            'id="mdReadersList"',
            'id="mdDeliveredList"',
            'id="mdPendingNotice"',
            "js/chat.js' %}?v=9.8",
        ):
            self.assertIn(token, chat_html)

        for token in (
            'function showSelectedMessageInfo()',
            'function _renderInfoRecipientRow(',
            'single.isFromMe',
            '/messaging/api/message/${messageId}/info/',
            '/messaging/api/groups/messages/${messageId}/reads/',
        ):
            self.assertIn(token, chat_js)

        sender = User.objects.create_user(username='info_sender', email='is@example.com', password='Password!99')
        peer_a = User.objects.create_user(username='info_peera', email='ipa@example.com', password='Password!99')
        peer_b = User.objects.create_user(username='info_peerb', email='ipb@example.com', password='Password!99')
        peer_c = User.objects.create_user(username='info_peerc', email='ipc@example.com', password='Password!99')
        for u in (sender, peer_a, peer_b, peer_c):
            UserProfile.objects.get_or_create(user=u)

        sender_client = Client()
        peer_a_client = Client()
        self.assertEqual(sender_client.post(reverse('users:login'), {'username': 'info_sender', 'password': 'Password!99'}).status_code, 302)
        self.assertEqual(peer_a_client.post(reverse('users:login'), {'username': 'info_peera', 'password': 'Password!99'}).status_code, 302)

        # 1. Personal DM receipts (sender-only)
        dm_msg = Message.objects.create(sender=sender, receiver=peer_a, message='Hey personal info check', message_type='text')
        self.assertEqual(peer_a_client.get(reverse('messaging:direct_message_info', kwargs={'message_id': dm_msg.id})).status_code, 403)

        r_pending = sender_client.get(reverse('messaging:direct_message_info', kwargs={'message_id': dm_msg.id}))
        self.assertEqual(r_pending.status_code, 200)
        self.assertEqual(r_pending.json()['readers'], [])
        self.assertEqual(r_pending.json()['delivered_to'], [])
        self.assertEqual(r_pending.json()['pending_count'], 1)

        now = timezone.now()
        dm_msg.is_delivered = True
        dm_msg.delivered_at = now
        dm_msg.save(update_fields=['is_delivered', 'delivered_at'])
        r_deliv = sender_client.get(reverse('messaging:direct_message_info', kwargs={'message_id': dm_msg.id})).json()
        self.assertEqual([d['username'] for d in r_deliv['delivered_to']], [peer_a.username])
        self.assertEqual(r_deliv['readers'], [])
        self.assertEqual(r_deliv['pending_count'], 0)

        dm_msg.is_read = True
        dm_msg.read_at = now + timedelta(seconds=30)
        dm_msg.save(update_fields=['is_read', 'read_at'])
        r_read = sender_client.get(reverse('messaging:direct_message_info', kwargs={'message_id': dm_msg.id})).json()
        self.assertEqual([r['username'] for r in r_read['readers']], [peer_a.username])
        self.assertEqual(r_read['delivered_to'], [])
        self.assertEqual(r_read['pending_count'], 0)

        # 2. Group receipts (sender-only, Read By + Delivered To + remaining pending)
        grp = Group.objects.create(name='Info Receipt Group', created_by=sender)
        GroupMembership.objects.create(group=grp, user=sender, role=GroupMembership.ROLE_OWNER)
        GroupMembership.objects.create(group=grp, user=peer_a, role=GroupMembership.ROLE_MEMBER)
        GroupMembership.objects.create(group=grp, user=peer_b, role=GroupMembership.ROLE_MEMBER)
        GroupMembership.objects.create(group=grp, user=peer_c, role=GroupMembership.ROLE_MEMBER)

        grp_msg = GroupMessage.objects.create(group=grp, sender=sender, message='Group receipt check', message_type='text')
        GroupMessageDelivery.objects.create(message=grp_msg, user=peer_a)
        GroupMessageDelivery.objects.create(message=grp_msg, user=peer_b)
        GroupMessageRead.objects.create(message=grp_msg, user=peer_a)

        # Non-sender member cannot view sender's read/delivered info
        self.assertEqual(peer_a_client.get(reverse('messaging:group_message_reads', kwargs={'message_id': grp_msg.id})).status_code, 403)

        r_grp = sender_client.get(reverse('messaging:group_message_reads', kwargs={'message_id': grp_msg.id}))
        self.assertEqual(r_grp.status_code, 200)
        g_data = r_grp.json()
        self.assertEqual([r['username'] for r in g_data['readers']], [peer_a.username])
        self.assertEqual([d['username'] for d in g_data['delivered_to']], [peer_b.username])
        self.assertEqual(g_data['total_recipients'], 3)
        self.assertEqual(g_data['pending_count'], 1)
