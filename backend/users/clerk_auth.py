"""
Clerk Authentication, Session Synchronization, Lockout Enforcement,
and Webhook Verification Services for Sandesh 2.0.
"""

import base64
import json
import logging
import time
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlparse

import jwt
import requests
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from jwt import PyJWKClient

from .models import (
    ProcessedClerkWebhookEvent,
    RevokedClerkSession,
    UserProfile,
    UserSession,
)

logger = logging.getLogger(__name__)

CLERK_API_BASE = 'https://api.clerk.com/v1'
ALLOWED_JWT_ALGORITHMS = ('RS256', 'RS384', 'RS512', 'ES256', 'ES384', 'ES512')

# Cache key templates (TTL-bound, no secrets stored)
REVOKED_CLERK_SESS_CACHE_KEY = 'clerk_revoked_sess:{sid}'
REVOKED_DJANGO_SESS_CACHE_KEY = 'sdh_revoked_session_{sk}'
WS_AUTH_OK_CACHE_KEY = 'sdh_ws_auth_ok_{sk}'
CLERK_SESSION_REVAL_CACHE_KEY = 'clerk_reval_ok:{sid}'
CLERK_USER_REVAL_CACHE_KEY = 'clerk_user_ok:{uid}'


class ClerkAuthError(ValueError):
    """Base error for Clerk verification/authentication failures."""


class ClerkAccountRestrictedError(ClerkAuthError):
    """Raised when a Clerk user is locked, banned, deprovisioned, or deleted."""


class ClerkSessionRevokedError(ClerkAuthError):
    """Raised when a Clerk session is revoked, ended, removed, or inactive."""


class ClerkServiceUnavailableError(ClerkAuthError):
    """Raised when Clerk Backend API fails transiently."""


def is_valid_clerk_issuer(issuer: str) -> bool:
    """Validate that the token issuer domain is an authorized Clerk instance to prevent SSRF and forgery."""
    if not issuer or not isinstance(issuer, str):
        return False
    parsed = urlparse(issuer)
    if parsed.scheme != 'https' or not parsed.hostname:
        return False
    host = parsed.hostname.lower()

    # 1. Official Clerk domains
    if host.endswith('.clerk.accounts.dev') or host.endswith('.clerk.com') or host == 'clerk.accounts.dev':
        return True

    # 2. Configured custom issuer
    clerk_issuer = getattr(settings, 'CLERK_ISSUER', '')
    if clerk_issuer:
        expected = urlparse(clerk_issuer).hostname or clerk_issuer
        if host == expected.lower():
            return True

    # 3. Derive instance host from CLERK_PUBLISHABLE_KEY
    clerk_pk = getattr(settings, 'CLERK_PUBLISHABLE_KEY', '')
    if clerk_pk and '_' in clerk_pk:
        parts = clerk_pk.split('_')
        if len(parts) >= 3:
            raw_b64 = parts[2]
            pad = len(raw_b64) % 4
            if pad:
                raw_b64 += '=' * (4 - pad)
            try:
                decoded_host = base64.b64decode(raw_b64).decode('utf-8').rstrip('$').lower()
                if host == decoded_host:
                    return True
            except Exception:
                pass

    return False


def verify_clerk_jwt(token: str) -> dict:
    """
    Verify a Clerk session JWT using JWKS and return decoded claims.
    Requires valid issuer, asymmetric algorithm, signature, exp/nbf, sub, and sid.
    """
    if not token or not isinstance(token, str):
        raise ClerkAuthError('token is required')

    try:
        unverified_claims = jwt.decode(
            token,
            options={
                'verify_signature': False,
                'verify_exp': False,
                'verify_nbf': False,
                'verify_iat': False,
                'verify_aud': False,
            },
        )
    except Exception as exc:
        raise ClerkAuthError('Malformed authentication token.') from exc

    issuer = unverified_claims.get('iss')
    if not issuer:
        raise ClerkAuthError('Token missing issuer (iss)')

    if not is_valid_clerk_issuer(issuer):
        raise ClerkAuthError('Untrusted or invalid token issuer')

    try:
        header = jwt.get_unverified_header(token)
    except Exception as exc:
        raise ClerkAuthError('Invalid token header.') from exc

    alg = header.get('alg', 'RS256')
    if alg not in ALLOWED_JWT_ALGORITHMS:
        raise ClerkAuthError('Unsupported token signing algorithm.')

    jwks_url = f"{issuer.rstrip('/')}/.well-known/jwks.json"
    try:
        jwks_client = PyJWKClient(jwks_url, timeout=10)
        signing_key = jwks_client.get_signing_key_from_jwt(token)
        decoded_token = jwt.decode(
            token,
            signing_key.key,
            algorithms=[alg],
            issuer=issuer,
            options={'verify_aud': False},
            leeway=120,
        )
    except jwt.ExpiredSignatureError as exc:
        raise ClerkSessionRevokedError('Clerk token has expired.') from exc
    except jwt.InvalidTokenError as exc:
        raise ClerkAuthError('Invalid Clerk authentication token.') from exc

    clerk_user_id = decoded_token.get('sub')
    clerk_session_id = decoded_token.get('sid')
    if not clerk_user_id:
        raise ClerkAuthError('Token missing subject (sub)')
    if not clerk_session_id:
        raise ClerkAuthError('Token missing session ID (sid)')

    return decoded_token


def _clerk_api_get(path: str, timeout: int = 8) -> requests.Response:
    """Perform an authenticated GET request to Clerk Backend API without logging secrets."""
    clerk_secret = getattr(settings, 'CLERK_SECRET_KEY', '') or ''
    if not clerk_secret:
        raise ClerkAuthError('Server is missing Clerk Secret Key')

    headers = {
        'Authorization': f'Bearer {clerk_secret}',
        'Accept': 'application/json',
    }
    url = f"{CLERK_API_BASE}{path}"
    return requests.get(url, headers=headers, timeout=timeout)


def fetch_clerk_user(clerk_user_id: str, timeout: int = 8) -> dict:
    """Fetch Clerk user object from Backend API. Raises specialized errors on 404/failure."""
    try:
        resp = _clerk_api_get(f'/users/{clerk_user_id}', timeout=timeout)
    except requests.RequestException as exc:
        raise ClerkServiceUnavailableError('Clerk user verification service unavailable.') from exc

    if resp.status_code == 404:
        raise ClerkAccountRestrictedError('Clerk user account no longer exists.')
    if resp.status_code in (401, 403):
        raise ClerkAuthError(f'Clerk API authorization error (HTTP {resp.status_code}).')
    if resp.status_code == 429 or resp.status_code >= 500:
        raise ClerkServiceUnavailableError(f'Clerk API temporary failure (HTTP {resp.status_code}).')
    if resp.status_code != 200:
        raise ClerkAuthError(f'Failed to fetch user details from Clerk (HTTP {resp.status_code}).')

    try:
        return resp.json()
    except ValueError as exc:
        raise ClerkServiceUnavailableError('Invalid response from Clerk user API.') from exc


def fetch_clerk_session(clerk_session_id: str, timeout: int = 8) -> dict:
    """Fetch Clerk session object from Backend API. Raises specialized errors on 404/failure."""
    try:
        resp = _clerk_api_get(f'/sessions/{clerk_session_id}', timeout=timeout)
    except requests.RequestException as exc:
        raise ClerkServiceUnavailableError('Clerk session verification service unavailable.') from exc

    if resp.status_code == 404:
        raise ClerkSessionRevokedError('Clerk session not found or revoked.')
    if resp.status_code in (401, 403):
        raise ClerkAuthError(f'Clerk API authorization error (HTTP {resp.status_code}).')
    if resp.status_code == 429 or resp.status_code >= 500:
        raise ClerkServiceUnavailableError(f'Clerk API temporary failure (HTTP {resp.status_code}).')
    if resp.status_code != 200:
        raise ClerkAuthError(f'Failed to verify session with Clerk (HTTP {resp.status_code}).')

    try:
        return resp.json()
    except ValueError as exc:
        raise ClerkServiceUnavailableError('Invalid response from Clerk session API.') from exc


def extract_verified_primary_email(user_data: dict) -> tuple[str | None, bool]:
    """
    Extract primary email address and whether Clerk marks it verified.
    Only trusts verified email addresses for account association.
    """
    email_entries = user_data.get('email_addresses') or []
    primary_id = user_data.get('primary_email_address_id')

    selected = None
    if primary_id:
        for entry in email_entries:
            if entry.get('id') == primary_id:
                selected = entry
                break

    if not selected and email_entries:
        for entry in email_entries:
            if (entry.get('verification') or {}).get('status') == 'verified':
                selected = entry
                break
        if not selected:
            selected = email_entries[0]

    if not selected:
        return None, False

    email = (selected.get('email_address') or '').strip().lower()
    verification = selected.get('verification') or {}
    is_verified = verification.get('status') == 'verified'
    return (email or None), is_verified


def is_clerk_user_data_restricted(user_data: dict) -> tuple[bool, str | None]:
    """Determine if a Clerk user payload represents a banned, locked, deprovisioned, or deleted account."""
    if not isinstance(user_data, dict):
        return True, 'Invalid Clerk user payload.'
    if user_data.get('deleted'):
        return True, 'This account has been deleted.'
    if user_data.get('banned'):
        return True, 'This account has been suspended or banned.'
    if user_data.get('locked'):
        return True, 'This account is temporarily locked due to security restrictions.'
    if user_data.get('deprovisioned'):
        return True, 'This account has been deprovisioned.'
    return False, None


def is_clerk_session_revoked_locally(clerk_session_id: str) -> bool:
    """Check cache and database for a locally recorded Clerk session revocation."""
    if not clerk_session_id:
        return False
    cache_key = REVOKED_CLERK_SESS_CACHE_KEY.format(sid=clerk_session_id)
    cached = cache.get(cache_key)
    if cached is True:
        return True
    exists = RevokedClerkSession.objects.filter(clerk_session_id=clerk_session_id).exists()
    if exists:
        cache.set(cache_key, True, timeout=86400)
    return exists


def mark_clerk_session_revoked(
    clerk_session_id: str,
    clerk_user_id: str | None = None,
    reason: str = 'revoked',
    event_timestamp: int | None = None,
) -> None:
    """Record a revoked Clerk session ID durably and in cache."""
    if not clerk_session_id:
        return
    obj, created = RevokedClerkSession.objects.get_or_create(
        clerk_session_id=clerk_session_id,
        defaults={
            'clerk_user_id': clerk_user_id,
            'reason': reason[:64],
            'event_timestamp': event_timestamp,
        },
    )
    if not created:
        updated_fields = []
        if clerk_user_id and not obj.clerk_user_id:
            obj.clerk_user_id = clerk_user_id
            updated_fields.append('clerk_user_id')
        if event_timestamp and (obj.event_timestamp is None or event_timestamp > obj.event_timestamp):
            obj.event_timestamp = event_timestamp
            obj.reason = reason[:64]
            updated_fields.extend(['event_timestamp', 'reason'])
        if updated_fields:
            obj.save(update_fields=updated_fields)

    cache.set(REVOKED_CLERK_SESS_CACHE_KEY.format(sid=clerk_session_id), True, timeout=86400)
    cache.delete(CLERK_SESSION_REVAL_CACHE_KEY.format(sid=clerk_session_id))


def _broadcast_force_logout_sessions(session_keys: list[str], user_ids: list[int] | None = None) -> None:
    """Notify active WebSocket connections to force logout and purge WS auth cache."""
    for sk in session_keys:
        if not sk:
            continue
        cache.set(REVOKED_DJANGO_SESS_CACHE_KEY.format(sk=sk), True, timeout=86400)
        cache.delete(WS_AUTH_OK_CACHE_KEY.format(sk=sk))

    channel_layer = get_channel_layer()
    if not channel_layer:
        return

    for sk in session_keys:
        if not sk:
            continue
        try:
            async_to_sync(channel_layer.group_send)(
                f'session_{sk}',
                {'type': 'force_logout'},
            )
        except Exception as exc:
            logger.warning('Failed to send WebSocket force_logout for session %s: %s', sk[:8], exc)

    if user_ids:
        for uid in user_ids:
            try:
                async_to_sync(channel_layer.group_send)(
                    f'user_control_{uid}',
                    {'type': 'force_logout'},
                )
            except Exception as exc:
                logger.warning('Failed to send WebSocket force_logout for user_control_%s: %s', uid, exc)


def invalidate_django_session_keys(session_keys: list[str], notify_ws: bool = True, user_ids: list[int] | None = None) -> int:
    """Delete Django Session + UserSession rows for given session keys and force-close WebSockets."""
    keys = [sk for sk in set(session_keys or []) if sk]
    if not keys and not user_ids:
        return 0

    deleted_count = 0
    if keys:
        deleted_count, _ = Session.objects.filter(session_key__in=keys).delete()
        UserSession.objects.filter(session_key__in=keys).delete()

    if notify_ws:
        _broadcast_force_logout_sessions(keys, user_ids=user_ids)

    return deleted_count


def invalidate_clerk_session(
    clerk_session_id: str,
    clerk_user_id: str | None = None,
    reason: str = 'revoked',
    event_timestamp: int | None = None,
) -> int:
    """
    Revoke a single Clerk session ID and invalidate all associated Django sessions
    without affecting unrelated sessions (other devices or native Django logins).
    """
    if not clerk_session_id:
        return 0

    mark_clerk_session_revoked(
        clerk_session_id=clerk_session_id,
        clerk_user_id=clerk_user_id,
        reason=reason,
        event_timestamp=event_timestamp,
    )

    qs = UserSession.objects.filter(clerk_session_id=clerk_session_id)
    if clerk_user_id:
        qs = qs.filter(Q(clerk_user_id=clerk_user_id) | Q(clerk_user_id__isnull=True) | Q(clerk_user_id=''))

    session_keys = list(qs.values_list('session_key', flat=True))
    return invalidate_django_session_keys(session_keys, notify_ws=True)


def invalidate_all_clerk_sessions_for_user(
    user: User,
    reason: str = 'account_restricted',
    event_timestamp: int | None = None,
) -> int:
    """
    Invalidate all Clerk-associated Django sessions for a user while preserving
    independent native Django sessions (auth_provider='django').
    """
    if not user:
        return 0

    qs = UserSession.objects.filter(user=user).filter(
        Q(auth_provider=UserSession.AUTH_PROVIDER_CLERK)
        | Q(clerk_session_id__isnull=False)
    )
    # Also sweep legacy sessions for Clerk-only accounts that lack a usable password
    if not user.has_usable_password():
        qs = UserSession.objects.filter(user=user)

    rows = list(qs.values('session_key', 'clerk_session_id', 'clerk_user_id'))
    session_keys = [r['session_key'] for r in rows if r['session_key']]

    for r in rows:
        if r['clerk_session_id']:
            mark_clerk_session_revoked(
                clerk_session_id=r['clerk_session_id'],
                clerk_user_id=r['clerk_user_id'],
                reason=reason,
                event_timestamp=event_timestamp,
            )

    profile = UserProfile.objects.filter(user=user).first()
    if profile and profile.clerk_user_id:
        cache.delete(CLERK_USER_REVAL_CACHE_KEY.format(uid=profile.clerk_user_id))

    # Only send user_control force_logout if user has no native usable-password sessions left
    has_native_sessions = UserSession.objects.filter(
        user=user,
        auth_provider=UserSession.AUTH_PROVIDER_DJANGO,
        clerk_session_id__isnull=True,
    ).exclude(session_key__in=session_keys).exists()

    user_ids = None if has_native_sessions else [user.id]
    return invalidate_django_session_keys(session_keys, notify_ws=True, user_ids=user_ids)


def sync_profile_lock_state_from_user_data(
    profile: UserProfile,
    user_data: dict,
    event_timestamp_ms: int | None = None,
) -> bool:
    """
    Synchronize Clerk banned/locked/lockout state onto UserProfile.
    Returns True if the account is now restricted.
    """
    banned = bool(user_data.get('banned', False))
    locked = bool(user_data.get('locked', False))
    deprovisioned = bool(user_data.get('deprovisioned', False))
    lockout_seconds = user_data.get('lockout_expires_in_seconds')

    lockout_expires_at = None
    if locked and isinstance(lockout_seconds, (int, float)) and lockout_seconds > 0:
        base_dt = timezone.now()
        if event_timestamp_ms:
            try:
                base_dt = datetime.fromtimestamp(event_timestamp_ms / 1000.0, tz=dt_timezone.utc)
            except Exception:
                base_dt = timezone.now()
        lockout_expires_at = base_dt + timedelta(seconds=int(lockout_seconds))

    profile.clerk_banned = banned or deprovisioned
    profile.clerk_locked = locked
    profile.clerk_lockout_expires_at = lockout_expires_at
    update_fields = ['clerk_banned', 'clerk_locked', 'clerk_lockout_expires_at']

    updated_at_ms = user_data.get('updated_at')
    if isinstance(updated_at_ms, int):
        profile.clerk_last_event_updated_at = updated_at_ms
        update_fields.append('clerk_last_event_updated_at')
    if isinstance(event_timestamp_ms, int):
        profile.clerk_last_event_timestamp = event_timestamp_ms
        update_fields.append('clerk_last_event_timestamp')

    profile.save(update_fields=update_fields)

    if profile.clerk_user_id:
        if profile.is_clerk_restricted:
            cache.delete(CLERK_USER_REVAL_CACHE_KEY.format(uid=profile.clerk_user_id))
        else:
            cache.set(CLERK_USER_REVAL_CACHE_KEY.format(uid=profile.clerk_user_id), True, timeout=60)

    return profile.is_clerk_restricted


def resolve_or_create_django_user_for_clerk(clerk_user_id: str, user_data: dict) -> tuple[User, UserProfile]:
    """
    Resolve an existing Django user by verified Clerk user ID (`clerk_user_id`),
    safely migrating legacy passwordless Clerk accounts when verified email matches,
    or create a new passwordless Django user.
    Never identifies or merges into native password accounts by email alone.
    """
    email, is_email_verified = extract_verified_primary_email(user_data)

    with transaction.atomic():
        # 1. Primary authoritative lookup by verified Clerk user ID
        profile = (
            UserProfile.objects
            .select_for_update()
            .select_related('user')
            .filter(clerk_user_id=clerk_user_id)
            .first()
        )

        if profile:
            if profile.clerk_deleted_at is not None:
                raise ClerkAccountRestrictedError('This Clerk account has been deleted.')

            user = profile.user
            updated_fields = []
            if not user.first_name and user_data.get('first_name'):
                user.first_name = user_data['first_name']
                updated_fields.append('first_name')
            if not user.last_name and user_data.get('last_name'):
                user.last_name = user_data['last_name']
                updated_fields.append('last_name')
            if email and is_email_verified and user.email.lower() != email:
                if not User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                    user.email = email
                    updated_fields.append('email')
            if updated_fields:
                user.save(update_fields=updated_fields)

            sync_profile_lock_state_from_user_data(profile, user_data)
            return user, profile

        # 2. Not yet linked to clerk_user_id: require verified email
        if not email:
            raise ClerkAuthError('Clerk account does not have an email address.')
        if not is_email_verified:
            raise ClerkAuthError('Clerk account primary email must be verified.')

        # 3. Check if an unlinked legacy account exists with this verified email
        existing_user = User.objects.select_for_update().filter(email__iexact=email).first()
        if existing_user:
            existing_profile, _ = UserProfile.objects.select_for_update().get_or_create(user=existing_user)

            if existing_profile.clerk_user_id and existing_profile.clerk_user_id != clerk_user_id:
                raise ClerkAuthError('This email is already linked to a different Clerk account.')

            if existing_user.has_usable_password():
                # Security guard: prevent pre-hijacking native password accounts via email-only match
                raise ClerkAuthError(
                    'An account with this email already exists with password login. '
                    'Please sign in with your Sandesh username and password.'
                )

            if existing_profile.clerk_deleted_at is not None:
                raise ClerkAccountRestrictedError('This Clerk account has been deleted.')

            # Safe legacy migration for passwordless Clerk-created account
            existing_profile.clerk_user_id = clerk_user_id
            existing_profile.save(update_fields=['clerk_user_id'])

            updated_fields = []
            if not existing_user.first_name and user_data.get('first_name'):
                existing_user.first_name = user_data['first_name']
                updated_fields.append('first_name')
            if not existing_user.last_name and user_data.get('last_name'):
                existing_user.last_name = user_data['last_name']
                updated_fields.append('last_name')
            if updated_fields:
                existing_user.save(update_fields=updated_fields)

            sync_profile_lock_state_from_user_data(existing_profile, user_data)
            return existing_user, existing_profile

        # 4. Create brand-new Django user & bind clerk_user_id
        clerk_username = (user_data.get('username') or '').strip()
        base_username = clerk_username or email.split('@')[0]
        final_username = base_username
        counter = 1
        while User.objects.filter(username__iexact=final_username).exists():
            final_username = f'{base_username}{counter}'
            counter += 1

        first_name = user_data.get('first_name') or ''
        last_name = user_data.get('last_name') or ''
        user = User.objects.create(
            username=final_username,
            email=email,
            first_name=first_name,
            last_name=last_name,
        )
        user.set_unusable_password()
        user.save()

        profile, _ = UserProfile.objects.select_for_update().get_or_create(user=user)
        profile.clerk_user_id = clerk_user_id
        profile.save(update_fields=['clerk_user_id'])
        sync_profile_lock_state_from_user_data(profile, user_data)
        return user, profile


def bind_clerk_session(request, user: User, clerk_user_id: str, clerk_session_id: str) -> None:
    """
    Associate the current Django session and UserSession row with verified
    Clerk user ID and Clerk session ID.
    """
    if not request.session.session_key:
        request.session.create()

    now_ts = time.time()
    request.session['auth_provider'] = UserSession.AUTH_PROVIDER_CLERK
    request.session['clerk_user_id'] = clerk_user_id
    request.session['clerk_session_id'] = clerk_session_id
    request.session['clerk_last_verified_at'] = now_ts
    request.session.modified = True

    session_key = request.session.session_key
    UserSession.objects.filter(session_key=session_key, user=user).update(
        auth_provider=UserSession.AUTH_PROVIDER_CLERK,
        clerk_user_id=clerk_user_id,
        clerk_session_id=clerk_session_id,
    )
    cache.delete(REVOKED_DJANGO_SESS_CACHE_KEY.format(sk=session_key))
    cache.set(WS_AUTH_OK_CACHE_KEY.format(sk=session_key), True, timeout=15)
    cache.set(CLERK_SESSION_REVAL_CACHE_KEY.format(sid=clerk_session_id), True, timeout=getattr(settings, 'CLERK_SESSION_REVALIDATION_SECONDS', 60))
    cache.set(CLERK_USER_REVAL_CACHE_KEY.format(uid=clerk_user_id), True, timeout=getattr(settings, 'CLERK_SESSION_REVALIDATION_SECONDS', 60))


def bind_native_django_session(request, user: User) -> None:
    """
    Ensure native Django login sessions are explicitly marked as 'django'
    with no stale Clerk attributes.
    """
    if not request.session.session_key:
        request.session.create()

    request.session['auth_provider'] = UserSession.AUTH_PROVIDER_DJANGO
    request.session.pop('clerk_user_id', None)
    request.session.pop('clerk_session_id', None)
    request.session.pop('clerk_last_verified_at', None)
    request.session.modified = True

    session_key = request.session.session_key
    UserSession.objects.filter(session_key=session_key, user=user).update(
        auth_provider=UserSession.AUTH_PROVIDER_DJANGO,
        clerk_user_id=None,
        clerk_session_id=None,
    )
    cache.delete(REVOKED_DJANGO_SESS_CACHE_KEY.format(sk=session_key))
    cache.set(WS_AUTH_OK_CACHE_KEY.format(sk=session_key), True, timeout=15)


def validate_clerk_session_for_session_data(
    user: User,
    session_key: str | None,
    session_data: dict,
    allow_api_call: bool = True,
) -> tuple[bool, str | None, float | None]:
    """
    Server-side validation for Clerk-authenticated sessions.
    Returns: (is_valid, reason, updated_last_verified_at_ts)

    - Native Django sessions (auth_provider != 'clerk' and no clerk_session_id) return (True, None, None) immediately.
    - Checks local revocation/restriction state on every call (O(1) / DB+cache, zero API calls).
    - Periodically revalidates against Clerk Backend API every CLERK_SESSION_REVALIDATION_SECONDS (default 60s).
    - Handles transient Clerk API failures with bounded grace window and fails closed once expired.
    """
    auth_provider = session_data.get('auth_provider')
    clerk_session_id = session_data.get('clerk_session_id')
    clerk_user_id = session_data.get('clerk_user_id')

    if auth_provider != UserSession.AUTH_PROVIDER_CLERK and not clerk_session_id:
        # Native Django session: do not interfere
        return True, None, None

    if not user or not user.is_authenticated or not user.is_active:
        return False, 'user_inactive', None

    if session_key and cache.get(REVOKED_DJANGO_SESS_CACHE_KEY.format(sk=session_key)):
        return False, 'django_session_revoked', None

    if not clerk_session_id or not clerk_user_id:
        return False, 'missing_clerk_binding', None

    if is_clerk_user_data_restricted_from_db := _is_local_clerk_user_restricted(user, clerk_user_id):
        return False, is_clerk_user_data_restricted_from_db, None

    if is_clerk_session_revoked_locally(clerk_session_id):
        return False, 'clerk_session_revoked', None

    # Check if UserSession row was removed remotely (e.g. terminated or webhook cleanup)
    if session_key and not UserSession.objects.filter(session_key=session_key).exists():
        # Wait: only reject if a Django Session doesn't exist or if UserSession was deleted for a Clerk session
        if not Session.objects.filter(session_key=session_key).exists():
            return False, 'session_deleted', None

    # Periodic Clerk Backend API revalidation (throttled, not every page load)
    reval_interval = max(1, int(getattr(settings, 'CLERK_SESSION_REVALIDATION_SECONDS', 60)))
    grace_seconds = max(0, int(getattr(settings, 'CLERK_API_FAILURE_GRACE_SECONDS', 300)))
    now_ts = time.time()
    last_verified_at = float(session_data.get('clerk_last_verified_at') or 0)

    if not allow_api_call:
        return True, None, None

    # Fast cache check prevents redundant API calls across tabs / parallel assets
    sess_cache_key = CLERK_SESSION_REVAL_CACHE_KEY.format(sid=clerk_session_id)
    if (now_ts - last_verified_at) < reval_interval or cache.get(sess_cache_key) is True:
        return True, None, None

    clerk_secret = getattr(settings, 'CLERK_SECRET_KEY', '') or ''
    if not clerk_secret:
        # Without secret key, rely strictly on local DB/webhook state
        return True, None, None

    try:
        sess_obj = fetch_clerk_session(clerk_session_id, timeout=4)
        if sess_obj.get('user_id') != clerk_user_id or sess_obj.get('status') != 'active':
            invalidate_clerk_session(clerk_session_id, clerk_user_id=clerk_user_id, reason=sess_obj.get('status') or 'inactive')
            return False, 'clerk_session_inactive', None

        user_cache_key = CLERK_USER_REVAL_CACHE_KEY.format(uid=clerk_user_id)
        if cache.get(user_cache_key) is not True:
            user_obj = fetch_clerk_user(clerk_user_id, timeout=4)
            restricted, _ = is_clerk_user_data_restricted(user_obj)
            profile = UserProfile.objects.filter(user=user).first()
            if profile:
                sync_profile_lock_state_from_user_data(profile, user_obj)
            if restricted:
                invalidate_all_clerk_sessions_for_user(user, reason='clerk_account_restricted')
                return False, 'clerk_account_restricted', None
            cache.set(user_cache_key, True, timeout=reval_interval)

        cache.set(sess_cache_key, True, timeout=reval_interval)
        return True, None, now_ts

    except ClerkSessionRevokedError:
        invalidate_clerk_session(clerk_session_id, clerk_user_id=clerk_user_id, reason='revoked')
        return False, 'clerk_session_revoked', None

    except ClerkAccountRestrictedError:
        profile = UserProfile.objects.filter(user=user).first()
        if profile:
            profile.clerk_deleted_at = profile.clerk_deleted_at or timezone.now()
            profile.clerk_banned = True
            profile.save(update_fields=['clerk_deleted_at', 'clerk_banned'])
        invalidate_all_clerk_sessions_for_user(user, reason='clerk_account_deleted_or_restricted')
        return False, 'clerk_account_restricted', None

    except (ClerkServiceUnavailableError, ClerkAuthError) as exc:
        logger.warning('Clerk session revalidation check failed (%s) for clerk_user=%s', type(exc).__name__, clerk_user_id)
        if last_verified_at and (now_ts - last_verified_at) <= grace_seconds:
            # Within transient API outage grace window: back off briefly for 15s
            cache.set(sess_cache_key, True, timeout=min(15, reval_interval))
            return True, None, None
        # Grace window exceeded or never verified -> fail closed
        return False, 'clerk_verification_unavailable', None


def _is_local_clerk_user_restricted(user: User, clerk_user_id: str) -> str | None:
    """Check UserProfile local Clerk lock/ban/deletion state."""
    profile = UserProfile.objects.filter(user=user).first()
    if not profile:
        return None
    if profile.clerk_user_id and profile.clerk_user_id != clerk_user_id:
        return 'clerk_user_mismatch'
    if profile.clerk_deleted_at is not None:
        return 'clerk_user_deleted'
    if profile.clerk_banned:
        return 'clerk_user_banned'
    if profile.clerk_locked:
        if profile.clerk_lockout_expires_at is None or timezone.now() < profile.clerk_lockout_expires_at:
            return 'clerk_user_locked'
    return None


def verify_clerk_webhook_request(request) -> dict:
    """
    Verify incoming Clerk webhook signature using Svix's official verification library.
    Reads raw request body bytes and Svix headers (`svix-id`, `svix-timestamp`, `svix-signature`).
    """
    from svix.webhooks import Webhook, WebhookVerificationError

    signing_secret = (
        getattr(settings, 'CLERK_WEBHOOK_SIGNING_SECRET', '')
        or getattr(settings, 'CLERK_WEBHOOK_SECRET', '')
        or ''
    ).strip()
    if not signing_secret:
        raise ClerkAuthError('Webhook signing secret is not configured.')

    svix_id = request.headers.get('svix-id')
    svix_timestamp = request.headers.get('svix-timestamp')
    svix_signature = request.headers.get('svix-signature')
    if not svix_id or not svix_timestamp or not svix_signature:
        raise ClerkAuthError('Missing required Svix signature headers.')

    raw_body = request.body or b''
    wh = Webhook(signing_secret)
    try:
        payload = wh.verify(
            raw_body,
            {
                'svix-id': svix_id,
                'svix-timestamp': svix_timestamp,
                'svix-signature': svix_signature,
            },
        )
    except WebhookVerificationError as exc:
        raise ClerkAuthError('Invalid webhook signature.') from exc

    # svix >= 2.x validates signature in-place and returns None; svix 1.x returns dict/str
    if payload is None:
        try:
            payload = json.loads(raw_body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ClerkAuthError('Invalid webhook JSON payload.') from exc
    elif isinstance(payload, (bytes, str)):
        try:
            payload = json.loads(payload)
        except ValueError as exc:
            raise ClerkAuthError('Invalid webhook JSON payload.') from exc

    if not isinstance(payload, dict) or not payload.get('type') or not isinstance(payload.get('data'), dict):
        raise ClerkAuthError('Invalid Clerk webhook payload structure.')

    return payload


def _is_stale_user_event(profile: UserProfile, incoming_updated_at: int | None, incoming_timestamp: int | None) -> bool:
    """
    Guard against out-of-order user events per Clerk official webhook recommendations:
    Compare data.updated_at first, then top-level event timestamp as tie-breaker.
    """
    stored_updated = profile.clerk_last_event_updated_at
    stored_ts = profile.clerk_last_event_timestamp

    if incoming_updated_at is not None and stored_updated is not None:
        if incoming_updated_at < stored_updated:
            return True
        if incoming_updated_at == stored_updated and incoming_timestamp is not None and stored_ts is not None:
            if incoming_timestamp <= stored_ts:
                return True
        return False

    if incoming_timestamp is not None and stored_ts is not None:
        return incoming_timestamp < stored_ts

    return False


def process_clerk_webhook_event(svix_id: str, event_payload: dict) -> dict:
    """
    Atomically deduplicate by svix_id and process Clerk user/session lifecycle events
    safely under retries, delays, and out-of-order delivery.
    """
    event_type = str(event_payload.get('type', '')).strip()
    event_data = event_payload.get('data') or {}
    event_timestamp = event_payload.get('timestamp')
    if not isinstance(event_timestamp, int):
        event_timestamp = None

    with transaction.atomic():
        try:
            ProcessedClerkWebhookEvent.objects.create(
                svix_id=svix_id,
                event_type=event_type[:64],
                event_timestamp=event_timestamp,
            )
        except IntegrityError:
            return {'status': 'duplicate', 'event_type': event_type}

        if event_type in ('session.revoked', 'session.ended', 'session.removed'):
            clerk_session_id = event_data.get('id')
            clerk_user_id = event_data.get('user_id')
            if clerk_session_id:
                reason = event_data.get('status') or event_type.split('.')[-1]
                revoked_count = invalidate_clerk_session(
                    clerk_session_id=clerk_session_id,
                    clerk_user_id=clerk_user_id,
                    reason=reason,
                    event_timestamp=event_timestamp,
                )
                return {
                    'status': 'processed',
                    'event_type': event_type,
                    'sessions_invalidated': revoked_count,
                }
            return {'status': 'ignored', 'event_type': event_type, 'reason': 'missing_session_id'}

        if event_type == 'session.created':
            # No action needed; if a revocation arrived out-of-order earlier, keep it revoked.
            return {'status': 'acknowledged', 'event_type': event_type}

        if event_type == 'user.deleted':
            clerk_user_id = event_data.get('id')
            if not clerk_user_id:
                return {'status': 'ignored', 'event_type': event_type, 'reason': 'missing_user_id'}

            profile = (
                UserProfile.objects
                .select_for_update()
                .select_related('user')
                .filter(clerk_user_id=clerk_user_id)
                .first()
            )
            if not profile:
                return {'status': 'ignored', 'event_type': event_type, 'reason': 'user_not_linked'}

            deleted_dt = timezone.now()
            if event_timestamp:
                try:
                    deleted_dt = datetime.fromtimestamp(event_timestamp / 1000.0, tz=dt_timezone.utc)
                except Exception:
                    pass

            profile.clerk_deleted_at = deleted_dt
            profile.clerk_banned = True
            if event_timestamp and (profile.clerk_last_event_timestamp is None or event_timestamp > profile.clerk_last_event_timestamp):
                profile.clerk_last_event_timestamp = event_timestamp
            profile.save(update_fields=['clerk_deleted_at', 'clerk_banned', 'clerk_last_event_timestamp'])

            invalidated = invalidate_all_clerk_sessions_for_user(
                profile.user,
                reason='clerk_user_deleted',
                event_timestamp=event_timestamp,
            )

            # For Clerk-only accounts (no native password), apply the existing 30-day soft-delete
            # grace period rather than destroying data immediately or leaving a searchable zombie profile.
            if not profile.user.has_usable_password() and profile.is_active_account:
                from users.deletion import schedule_account_deletion
                schedule_account_deletion(profile.user)

            return {
                'status': 'processed',
                'event_type': event_type,
                'sessions_invalidated': invalidated,
            }

        if event_type in ('user.updated', 'user.created'):
            clerk_user_id = event_data.get('id')
            if not clerk_user_id:
                return {'status': 'ignored', 'event_type': event_type, 'reason': 'missing_user_id'}

            profile = (
                UserProfile.objects
                .select_for_update()
                .select_related('user')
                .filter(clerk_user_id=clerk_user_id)
                .first()
            )
            if not profile:
                return {'status': 'ignored', 'event_type': event_type, 'reason': 'user_not_linked'}

            # Never let a delayed user.created / user.updated undo a user.deleted tombstone
            if profile.clerk_deleted_at is not None:
                return {'status': 'ignored', 'event_type': event_type, 'reason': 'user_already_deleted'}

            incoming_updated_at = event_data.get('updated_at')
            if not isinstance(incoming_updated_at, int):
                incoming_updated_at = None

            if _is_stale_user_event(profile, incoming_updated_at, event_timestamp):
                return {'status': 'ignored', 'event_type': event_type, 'reason': 'stale_out_of_order_event'}

            restricted = sync_profile_lock_state_from_user_data(
                profile,
                event_data,
                event_timestamp_ms=event_timestamp,
            )

            invalidated = 0
            if restricted:
                invalidated = invalidate_all_clerk_sessions_for_user(
                    profile.user,
                    reason='clerk_user_restricted',
                    event_timestamp=event_timestamp,
                )
            else:
                # Safely sync verified email / names if not colliding
                user = profile.user
                user_updated_fields = []
                email, is_verified = extract_verified_primary_email(event_data)
                if email and is_verified and user.email.lower() != email:
                    if not User.objects.filter(email__iexact=email).exclude(pk=user.pk).exists():
                        user.email = email
                        user_updated_fields.append('email')
                if event_data.get('first_name') is not None and event_data.get('first_name') != user.first_name:
                    if event_data.get('first_name'):
                        user.first_name = event_data['first_name']
                        user_updated_fields.append('first_name')
                if event_data.get('last_name') is not None and event_data.get('last_name') != user.last_name:
                    if event_data.get('last_name'):
                        user.last_name = event_data['last_name']
                        user_updated_fields.append('last_name')
                if user_updated_fields:
                    user.save(update_fields=user_updated_fields)

            return {
                'status': 'processed',
                'event_type': event_type,
                'restricted': restricted,
                'sessions_invalidated': invalidated,
            }

        return {'status': 'acknowledged', 'event_type': event_type}
