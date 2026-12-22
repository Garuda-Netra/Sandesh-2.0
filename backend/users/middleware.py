import hashlib
from django.conf import settings
from django.contrib.auth import logout
from django.http import JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin

from .clerk_auth import invalidate_django_session_keys, validate_clerk_session_for_session_data
from .models import UserProfile, UserSession


def _is_api_or_ajax_request(request) -> bool:
    return (
        request.headers.get('x-requested-with') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
        or request.content_type == 'application/json'
        or '/api/' in request.path
    )


class SessionSecurityMiddleware(MiddlewareMixin):
    """
    Middleware to prevent session hijacking, synchronize Clerk session/account
    revocations onto active Django sessions, and enforce 30-day deletion grace states.
    """
    def process_request(self, request):
        if request.path.startswith('/api/webhooks/'):
            return None

        if not hasattr(request, 'user') or not request.user.is_authenticated:
            return None

        # Ensure session key exists for authenticated session
        if not request.session.session_key:
            request.session.create()

        # Get current IP
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip = x_forwarded_for.split(',')[0].strip()
        else:
            ip = request.META.get('REMOTE_ADDR', '')

        # Get User-Agent
        user_agent = request.META.get('HTTP_USER_AGENT', '')

        # Create a combined secure hash
        current_hash = hashlib.sha256(f"{ip}::{user_agent}".encode('utf-8')).hexdigest()

        # Check existing hash in session
        session_hash = request.session.get('security_hash')

        if not session_hash:
            # First time for this session, store the hash
            request.session['security_hash'] = current_hash
        elif session_hash != current_hash:
            if getattr(settings, 'DEBUG', False) or ip in ('127.0.0.1', 'localhost', '::1'):
                # In development or local testing, device emulation or localhost IP shifts should not invalidate session
                request.session['security_hash'] = current_hash
            else:
                # Hash mismatch! Potential session hijacking. Log out and terminate session cleanly.
                old_session_key = request.session.session_key
                logout(request)
                if old_session_key:
                    invalidate_django_session_keys([old_session_key], notify_ws=True)
                if _is_api_or_ajax_request(request):
                    return JsonResponse(
                        {'error': 'Session security verification failed.', 'code': 'session_hijack_detected'},
                        status=401,
                    )
                return redirect('users:login')

        # Enforce Clerk session/account validity on Clerk-bound sessions (zero impact on native logins)
        path = request.path
        clerk_skip_prefixes = ('/logout/', '/static/', '/media/', '/health/', '/ping/')
        if not any(path.startswith(prefix) for prefix in clerk_skip_prefixes):
            is_valid, reason, refreshed_ts = validate_clerk_session_for_session_data(
                request.user,
                request.session.session_key,
                request.session,
                allow_api_call=True,
            )
            if not is_valid:
                old_session_key = request.session.session_key
                logout(request)
                if old_session_key:
                    invalidate_django_session_keys([old_session_key], notify_ws=True)
                if _is_api_or_ajax_request(request):
                    return JsonResponse(
                        {
                            'error': 'Your session has expired or been revoked.',
                            'code': reason or 'session_revoked',
                        },
                        status=401,
                    )
                return redirect('users:login')

            if refreshed_ts is not None:
                request.session['clerk_last_verified_at'] = refreshed_ts

        # Check if the account has been deactivated / scheduled for deletion
        profile = UserProfile.objects.filter(user=request.user).first()
        if profile and profile.is_pending_deletion:
            # If the 30-day grace period has passed, terminate session
            if profile.is_deletion_expired:
                old_session_key = request.session.session_key
                logout(request)
                if old_session_key:
                    invalidate_django_session_keys([old_session_key], notify_ws=True)
                if _is_api_or_ajax_request(request):
                    return JsonResponse(
                        {'error': 'Account grace period expired.', 'code': 'account_deletion_expired'},
                        status=401,
                    )
                return redirect('users:login')

            # Verified owner in grace period is strictly constrained to reactivation/cancellation/logout
            exempt_prefixes = (
                '/account/reactivate/',
                '/account/cancel-deletion/',
                '/logout/',
                '/static/',
                '/media/',
            )
            if not any(path.startswith(prefix) for prefix in exempt_prefixes):
                if _is_api_or_ajax_request(request):
                    return JsonResponse({
                        'error': 'Account deactivated. Reactivation required.',
                        'code': 'account_deactivated',
                        'reactivate_url': '/account/reactivate/',
                    }, status=403)
                return redirect('users:reactivate_account')
        return None


class UserSessionTrackingMiddleware(MiddlewareMixin):
    """
    Middleware to track last activity of UserSessions.
    Only updates the database every 5 minutes to minimize write overhead.
    """
    def process_request(self, request):
        if request.path.startswith('/api/webhooks/'):
            return None
        if hasattr(request, 'user') and request.user.is_authenticated and request.session.session_key:
            session_key = request.session.session_key
            try:
                user_session = UserSession.objects.filter(session_key=session_key).first()
                if user_session:
                    now = timezone.now()
                    # Update only if more than 5 minutes have passed
                    if (now - user_session.last_activity).total_seconds() > 300:
                        user_session.last_activity = now
                        user_session.save(update_fields=['last_activity'])
            except Exception:
                pass
        return None
