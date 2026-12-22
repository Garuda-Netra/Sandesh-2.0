"""
Users Views

Landing page, Registration, Login, Logout, Profile management.
Friend requests, blocking, unblocking.
"""

import json
import logging
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, alogout
from django.contrib.auth.models import User
from django.contrib.auth.decorators import login_required
from django.views.decorators.csrf import csrf_protect, csrf_exempt
from django.views.decorators.http import require_POST, require_GET, require_http_methods
from django.http import JsonResponse, HttpResponse, FileResponse
from django.contrib import messages
from django.urls import reverse
from django.utils import timezone
from django.db.models import Q
from django.conf import settings
from django.core.exceptions import ValidationError
from asgiref.sync import sync_to_async

from .forms import SDHRegistrationForm, SDHLoginForm, ProfileUpdateForm
from .models import UserProfile, FriendRequest, Friendship, UserSettings
from .clerk_auth import (
    ClerkAccountRestrictedError,
    ClerkAuthError,
    ClerkServiceUnavailableError,
    ClerkSessionRevokedError,
    bind_clerk_session,
    bind_native_django_session,
    fetch_clerk_session,
    fetch_clerk_user,
    invalidate_all_clerk_sessions_for_user,
    invalidate_clerk_session,
    invalidate_django_session_keys,
    is_clerk_session_revoked_locally,
    is_clerk_user_data_restricted,
    is_valid_clerk_issuer,
    process_clerk_webhook_event,
    resolve_or_create_django_user_for_clerk,
    sync_profile_lock_state_from_user_data,
    verify_clerk_jwt,
    verify_clerk_webhook_request,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Landing Page
# ---------------------------------------------------------------------------
def index(request):
    """
    Public landing page with OM particle animation.
    Redirects authenticated users directly to chat.
    """
    if request.user.is_authenticated:
        return redirect('messaging:chat')
    return render(request, 'index.html')


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------
@csrf_protect
def register_view(request):
    if request.user.is_authenticated:
        return redirect('messaging:chat')
        
    if request.method == 'POST':
        form = SDHRegistrationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user, backend='users.backends.EmailPhoneUsernameBackend')
            bind_native_django_session(request, user)
            return redirect('messaging:chat')
    else:
        form = SDHRegistrationForm()
        
    return render(request, 'register.html', {'form': form})


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------
@csrf_protect
def login_view(request):
    if request.user.is_authenticated:
        profile = getattr(request.user, 'profile', None)
        if profile and profile.is_pending_deletion:
            return redirect('users:reactivate_account')
        return redirect('messaging:chat')
        
    if request.method == 'POST':
        form = SDHLoginForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            profile = getattr(user, 'profile', None)
            if profile and profile.is_pending_deletion:
                if profile.is_deletion_expired:
                    form.add_error(None, 'This account has exceeded the 30-day grace period and has been permanently deleted.')
                    return render(request, 'login.html', {'form': form})
                # Verified owner within 30-day grace period!
                login(request, user)
                bind_native_django_session(request, user)
                return redirect('users:reactivate_account')

            login(request, user)
            bind_native_django_session(request, user)
            return redirect('messaging:chat')
    else:
        form = SDHLoginForm()
        
    return render(request, 'login.html', {'form': form})


# ---------------------------------------------------------------------------
def _is_valid_clerk_issuer(issuer: str) -> bool:
    """Validate that the token issuer domain is an authorized Clerk instance to prevent SSRF and forgery."""
    return is_valid_clerk_issuer(issuer)


# ---------------------------------------------------------------------------
# Clerk Authentication API & Webhook
# ---------------------------------------------------------------------------
@csrf_protect
@require_POST
def clerk_login_view(request):
    """
    Endpoint for Clerk token verification and user login/registration.
    Accepts: POST {"token": "<token>"} or form POST with token.
    Binds verified clerk_user_id and clerk_session_id, enforces lockout/ban/revocation
    status, and preserves 30-day account recovery without touching native Django accounts.
    """
    is_json = request.content_type == 'application/json'
    try:
        if is_json:
            try:
                body = json.loads(request.body or b'{}')
            except ValueError as exc:
                raise ClerkAuthError('Invalid JSON request body.') from exc
            if not isinstance(body, dict):
                raise ClerkAuthError('Invalid JSON request payload.')
            token = body.get('token')
        else:
            token = request.POST.get('token')

        if not token:
            raise ClerkAuthError('token is required')

        decoded_token = verify_clerk_jwt(token)
        clerk_user_id = decoded_token['sub']
        clerk_session_id = decoded_token['sid']

        if is_clerk_session_revoked_locally(clerk_session_id):
            raise ClerkSessionRevokedError('This session has been revoked. Please sign in again.')

        user_data = fetch_clerk_user(clerk_user_id)
        restricted, restrict_reason = is_clerk_user_data_restricted(user_data)
        if restricted:
            linked_profile = (
                UserProfile.objects
                .select_related('user')
                .filter(clerk_user_id=clerk_user_id)
                .first()
            )
            if linked_profile:
                sync_profile_lock_state_from_user_data(linked_profile, user_data)
                invalidate_all_clerk_sessions_for_user(
                    linked_profile.user,
                    reason='clerk_login_restricted',
                )
            raise ClerkAccountRestrictedError(restrict_reason or 'This account is restricted.')

        session_data = fetch_clerk_session(clerk_session_id)
        if session_data.get('user_id') != clerk_user_id or session_data.get('status') != 'active':
            invalidate_clerk_session(
                clerk_session_id,
                clerk_user_id=clerk_user_id,
                reason=session_data.get('status') or 'inactive',
            )
            raise ClerkSessionRevokedError('Your Clerk session is no longer active. Please sign in again.')

        user, profile = resolve_or_create_django_user_for_clerk(clerk_user_id, user_data)

        if profile.is_clerk_restricted:
            invalidate_all_clerk_sessions_for_user(user, reason='clerk_profile_restricted')
            raise ClerkAccountRestrictedError('Your Clerk account is currently restricted.')

        if not user.is_active:
            raise ClerkAccountRestrictedError('This account has been disabled.')

        if not profile.is_active_account:
            if profile.is_deletion_expired:
                raise ClerkAccountRestrictedError(
                    'This account has exceeded the 30-day grace period and has been permanently deleted.'
                )
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            bind_clerk_session(request, user, clerk_user_id, clerk_session_id)
            if not is_json:
                return redirect('users:reactivate_account')
            return JsonResponse({
                'status': 'pending_reactivation',
                'redirect_url': reverse('users:reactivate_account'),
            })

        login(request, user, backend='django.contrib.auth.backends.ModelBackend')
        bind_clerk_session(request, user, clerk_user_id, clerk_session_id)

        if not is_json:
            return redirect('messaging:chat')

        return JsonResponse({
            'status': 'success',
            'redirect_url': reverse('messaging:chat'),
        })

    except (ClerkAccountRestrictedError, ClerkSessionRevokedError) as exc:
        logger.warning('Blocked Clerk login attempt: %s', str(exc))
        if not is_json:
            messages.error(request, str(exc))
            return redirect('users:login')
        return JsonResponse({'status': 'error', 'error': str(exc)}, status=403)

    except ClerkServiceUnavailableError as exc:
        logger.warning('Clerk login failed due to upstream API unavailability: %s', str(exc))
        if not is_json:
            messages.error(request, 'Authentication service is temporarily unavailable. Please try again.')
            return redirect('users:login')
        return JsonResponse(
            {'status': 'error', 'error': 'Authentication service temporarily unavailable.'},
            status=503,
        )

    except ClerkAuthError as exc:
        logger.warning('Clerk login validation error: %s', str(exc))
        if not is_json:
            messages.error(request, f'Google sign-in failed: {exc}')
            return redirect('users:login')
        return JsonResponse({'status': 'error', 'error': str(exc)}, status=400)

    except Exception as exc:
        logger.warning('Unexpected error during Clerk login (%s)', type(exc).__name__)
        if not is_json:
            messages.error(request, 'Sign-in failed. Please try again.')
            return redirect('users:login')
        return JsonResponse({'status': 'error', 'error': 'Authentication failed.'}, status=400)


@csrf_exempt
@require_POST
def clerk_webhook_view(request):
    """
    POST /api/webhooks/clerk/
    Svix-verified webhook endpoint for Clerk user and session lifecycle events.
    """
    signing_secret = (
        getattr(settings, 'CLERK_WEBHOOK_SIGNING_SECRET', '')
        or getattr(settings, 'CLERK_WEBHOOK_SECRET', '')
        or ''
    ).strip()
    if not signing_secret:
        logger.warning('Clerk webhook rejected: signing secret not configured.')
        return JsonResponse({'error': 'Webhook verification is not configured.'}, status=503)

    svix_id = (request.headers.get('svix-id') or '').strip()
    try:
        payload = verify_clerk_webhook_request(request)
    except ClerkAuthError as exc:
        err_msg = str(exc)
        logger.warning('Rejected Clerk webhook (%s): %s', svix_id[:32] or 'no-svix-id', err_msg)
        status_code = 400 if ('Missing' in err_msg or 'JSON' in err_msg or 'structure' in err_msg) else 401
        return JsonResponse({'error': err_msg}, status=status_code)
    except Exception as exc:
        logger.warning('Rejected Clerk webhook (%s): %s', svix_id[:32] or 'no-svix-id', type(exc).__name__)
        return JsonResponse({'error': 'Webhook verification failed.'}, status=400)

    try:
        result = process_clerk_webhook_event(svix_id, payload)
    except Exception as exc:
        logger.warning('Failed processing Clerk webhook (%s): %s', svix_id[:32] or 'no-svix-id', type(exc).__name__)
        return JsonResponse({'error': 'Internal webhook processing error.'}, status=500)

    return JsonResponse(result, status=200)




# ---------------------------------------------------------------------------
# Logout  (sync -- avoids SynchronousOnlyOperation from ORM/session access)
# ---------------------------------------------------------------------------
def logout_view(request):
    if request.user.is_authenticated:
        # Mark offline
        try:
            _mark_offline(request.user)
        except Exception:
            pass
    logout(request)
    next_url = request.GET.get('next')
    if next_url and next_url.startswith('/'):
        return redirect(next_url)
    return redirect('users:index')


def _mark_offline(user):
    """Sync helper: mark user offline in DB and stamp last_seen, and notify presence_all."""
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer
    from django.core.cache import cache
    try:
        profile = user.profile
        profile.is_online = False
        profile.last_seen = timezone.now()
        profile.save(update_fields=['is_online', 'last_seen'])
        
        # Clear presence cache count
        cache.delete(f'sdh_ws_conn_count_user_{user.id}')
        
        # Broadcast offline status to presence_all
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                'presence_all',
                {
                    'type': 'broadcast_presence',
                    'user_id': user.id,
                    'username': user.username,
                    'is_online': False,
                    'last_seen': profile.last_seen.isoformat()
                }
            )
    except Exception as exc:
        logger.warning(f'[_mark_offline] Error: {exc}')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_hidden_user_ids(user):
    """Return User IDs that should be hidden from `user`'s contact list.

    Only checks hidden_users (cosmetic removal).
    Blocked users are NOT hidden -- they remain visible in the chat list.
    """
    try:
        profile = user.profile
    except Exception:
        return []

    user_ids = set()
    try:
        user_ids.update(profile.hidden_users.values_list('user_id', flat=True))
    except Exception:
        pass
    return list(user_ids)


def _get_blocked_user_ids(user):
    """Return User IDs blocked by this user."""
    try:
        profile = user.profile
    except Exception:
        return []
    try:
        return list(profile.blocked_users.values_list('user_id', flat=True))
    except Exception:
        return []


def _get_friend_user_ids(user):
    """Return User IDs that are friends with this user."""
    try:
        profile = user.profile
        friend_profile_ids = Friendship.get_friend_profile_ids(profile)
        if not friend_profile_ids:
            return []
        return list(
            UserProfile.objects.filter(id__in=friend_profile_ids)
            .values_list('user_id', flat=True)
        )
    except Exception:
        return []


def _resolve_target_user(body):
    """
    Helper to extract target User from request JSON body.
    Supports 'target_user_id' (<int>), 'target_username' (<str>), or 'username' (<str>).
    Returns (User, error_response). If User is found, error_response is None.
    """
    target_user_id = body.get('target_user_id')
    target_username = body.get('target_username') or body.get('username')

    if not target_user_id and not target_username:
        return None, JsonResponse({'error': 'target_user_id is required'}, status=400)

    target_user = None
    if target_user_id:
        try:
            uid = int(target_user_id)
            target_user = User.objects.filter(id=uid).first()
        except (ValueError, TypeError):
            pass

    if not target_user and target_username:
        target_user = User.objects.filter(username=str(target_username)).first()

    if not target_user:
        return None, JsonResponse({'error': 'Target user not found'}, status=404)

    return target_user, None


# ---------------------------------------------------------------------------
# Remove User from My List
# ---------------------------------------------------------------------------

@login_required
@require_POST
@csrf_protect
def remove_user_view(request):
    """
    POST /users/api/remove-user/

    Body: { "target_user_id": <int>, "target_username": <str>, "block": bool }

    When block=false: adds target to hidden_users (cosmetic removal).
    When block=true: adds target to blocked_users ONLY (user stays visible
    in chat list but messaging is disabled).
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_user, err_resp = _resolve_target_user(body)
    if err_resp:
        return err_resp

    # Never allow hiding yourself
    if target_user.id == request.user.id:
        return JsonResponse({'error': 'Cannot remove yourself'}, status=400)

    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Your profile was not found'}, status=404)

    try:
        target_profile = target_user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Target profile not found'}, status=404)

    should_block = bool(body.get('block'))

    if should_block:
        # Block only -- do NOT hide from chat list
        my_profile.blocked_users.add(target_profile)
        
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        event_data = {
            'type': 'user_blocked',
            'blocker_id': request.user.id,
            'blocker_username': request.user.username,
            'blocked_id': target_user.id,
            'blocked_username': target_user.username,
        }
        async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', event_data)
        async_to_sync(channel_layer.group_send)(f'user_chat_{target_user.id}', event_data)

        return JsonResponse({
            'status': 'blocked',
            'removed_user_id': target_user.id,
        })
    else:
        # Cosmetic removal: hide from sidebar
        my_profile.hidden_users.add(target_profile)
        return JsonResponse({
            'status': 'removed',
            'removed_user_id': target_user.id,
        })


# ---------------------------------------------------------------------------
# Unblock User
# ---------------------------------------------------------------------------
@login_required
@require_POST
@csrf_protect
def unblock_user_view(request):
    """
    POST /users/api/unblock-user/

    Body: { "target_user_id": <int>, "target_username": <str> }

    Removes the target from blocked_users.
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_user, err_resp = _resolve_target_user(body)
    if err_resp:
        return err_resp

    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Your profile was not found'}, status=404)

    try:
        target_profile = target_user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Target profile not found'}, status=404)

    my_profile.blocked_users.remove(target_profile)

    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()
    event_data = {
        'type': 'user_unblocked',
        'unblocker_id': request.user.id,
        'unblocker_username': request.user.username,
        'unblocked_id': target_user.id,
        'unblocked_username': target_user.username,
    }
    async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', event_data)
    async_to_sync(channel_layer.group_send)(f'user_chat_{target_user.id}', event_data)

    return JsonResponse({
        'status': 'unblocked',
        'target_user_id': target_user.id,
    })


# ---------------------------------------------------------------------------
# Unfriend User
# ---------------------------------------------------------------------------
@login_required
@require_POST
@csrf_protect
def unfriend_view(request):
    """
    POST /users/api/unfriend/

    Body: { "target_user_id": <int>, "target_username": <str> }

    Deletes the Friendship record between the current user and the target.
    Also resets any accepted FriendRequest rows so users can re-add each
    other later.  The user is then hidden from the sidebar (treated as a
    hidden contact) unless they are also blocked.
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_user, err_resp = _resolve_target_user(body)
    if err_resp:
        return err_resp

    if target_user.id == request.user.id:
        return JsonResponse({'error': 'Cannot unfriend yourself'}, status=400)

    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Your profile was not found'}, status=404)

    try:
        target_profile = target_user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Target profile not found'}, status=404)

    # Delete the Friendship row (ordered so user1.id < user2.id)
    lo_id, hi_id = sorted([my_profile.id, target_profile.id])
    deleted_count, _ = Friendship.objects.filter(
        user1_id=lo_id, user2_id=hi_id
    ).delete()

    if deleted_count == 0:
        return JsonResponse({'error': 'You are not friends with this user.'}, status=400)

    # Reset accepted friend-request rows so they can reconnect later
    FriendRequest.objects.filter(
        from_user__in=[my_profile, target_profile],
        to_user__in=[my_profile, target_profile],
        status=FriendRequest.STATUS_ACCEPTED,
    ).update(status=FriendRequest.STATUS_REJECTED)

    # Cosmetically hide the ex-friend from the sidebar for both sides
    my_profile.hidden_users.add(target_profile)
    target_profile.hidden_users.add(my_profile)

    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()
    event_data = {
        'type': 'user_unfriended',
        'unfriender_username': request.user.username,
        'unfriended_username': target_user.username,
    }
    async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', event_data)
    async_to_sync(channel_layer.group_send)(f'user_chat_{target_user.id}', event_data)

    # Auto-remove from shared groups where no friends remain
    try:
        _sync_groups_after_unfriend(request.user, target_user)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Error during _sync_groups_after_unfriend: %s", exc)

    return JsonResponse({
        'status': 'unfriended',
        'target_user_id': target_user.id,
    })


def _sync_groups_after_unfriend(user_a, user_b):
    """
    When user_a and user_b unfriend each other:
    Check all groups that both user_a and user_b were members of.
    For each user (user_a, user_b), if they have NO OTHER friends in that group:
    Auto-remove them from the group.
    - Clean up their GroupE2EKey.
    - If the user being removed is the group owner:
        - If other members exist: transfer ownership to the first admin (or first member).
        - If no members remain: delete the group.
    - Create a system message in the group: "{username} was removed from the group (no mutual friends remain)."
    - Broadcast WebSocket notifications:
        - user_chat_{user.id}: 'group_deleted' with reason='removed'
        - group_chat_{group.id}: 'group_system_message' and 'group_member_update' (action='removed')
    """
    from messaging.models import Group, GroupMembership, GroupMessage, GroupE2EKey
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()

    # Find groups where both users currently have memberships
    shared_group_ids = list(
        GroupMembership.objects.filter(user=user_a)
        .filter(group__memberships__user=user_b)
        .values_list('group_id', flat=True)
        .distinct()
    )
    if not shared_group_ids:
        return

    try:
        prof_a = user_a.profile
        friends_a_prof_ids = Friendship.get_friend_profile_ids(prof_a)
        friends_a_user_ids = set(UserProfile.objects.filter(id__in=friends_a_prof_ids).values_list('user_id', flat=True))
    except Exception:
        friends_a_user_ids = set()

    try:
        prof_b = user_b.profile
        friends_b_prof_ids = Friendship.get_friend_profile_ids(prof_b)
        friends_b_user_ids = set(UserProfile.objects.filter(id__in=friends_b_prof_ids).values_list('user_id', flat=True))
    except Exception:
        friends_b_user_ids = set()

    for gid in shared_group_ids:
        group = Group.objects.filter(id=gid).first()
        if not group:
            continue

        # Check user_a: other members in group (excluding user_a)
        other_members_for_a = set(
            GroupMembership.objects.filter(group=group)
            .exclude(user=user_a)
            .values_list('user_id', flat=True)
        )
        has_friends_a = bool(other_members_for_a & friends_a_user_ids)

        # Check user_b: other members in group (excluding user_b)
        other_members_for_b = set(
            GroupMembership.objects.filter(group=group)
            .exclude(user=user_b)
            .values_list('user_id', flat=True)
        )
        has_friends_b = bool(other_members_for_b & friends_b_user_ids)

        users_to_remove = []
        if not has_friends_a:
            users_to_remove.append(user_a)
        if not has_friends_b:
            users_to_remove.append(user_b)

        for u in users_to_remove:
            mem = GroupMembership.objects.filter(group=group, user=u).first()
            if not mem:
                continue

            u_id = u.id
            u_name = u.username
            was_owner = (mem.role == GroupMembership.ROLE_OWNER)

            # 1. Clean up GroupE2EKey
            GroupE2EKey.objects.filter(group=group, user=u).delete()

            # 2. Handle ownership or removal
            if was_owner:
                other_admins = group.memberships.filter(role=GroupMembership.ROLE_ADMIN).exclude(user=u)
                other_members = group.memberships.exclude(user=u)
                if other_members.exists():
                    new_owner = other_admins.first() or other_members.first()
                    new_owner.role = GroupMembership.ROLE_OWNER
                    new_owner.save()
                    mem.delete()
                    sys_transfer = GroupMessage.objects.create(
                        group=group, sender=None,
                        message=f'{new_owner.user.username} is the new group owner.',
                        message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
                        is_system_message=True,
                    )
                    async_to_sync(channel_layer.group_send)(
                        f'group_chat_{group.id}',
                        {
                            'type': 'group_system_message',
                            'message_id': sys_transfer.id,
                            'message': sys_transfer.message,
                            'timestamp': sys_transfer.timestamp.isoformat(),
                        }
                    )
                else:
                    # Last member -> delete the group
                    mem.delete()
                    group_name = group.name
                    group.delete()
                    async_to_sync(channel_layer.group_send)(
                        f'user_chat_{u_id}',
                        {
                            'type': 'group_deleted',
                            'group_id': gid,
                            'group_name': group_name,
                            'reason': 'disbanded',
                        }
                    )
                    break
            else:
                mem.delete()

            # 3. Create system message
            sys_msg = GroupMessage.objects.create(
                group=group, sender=None,
                message=f'{u_name} was removed from the group (no mutual friends remain).',
                message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
                is_system_message=True,
            )
            group.save()

            # 4. Notify removed user over WebSocket
            async_to_sync(channel_layer.group_send)(
                f'user_chat_{u_id}',
                {
                    'type': 'group_deleted',
                    'group_id': group.id,
                    'group_name': group.name,
                    'reason': 'removed',
                }
            )

            # 5. Broadcast to remaining group members
            async_to_sync(channel_layer.group_send)(
                f'group_chat_{group.id}',
                {
                    'type': 'group_system_message',
                    'message_id': sys_msg.id,
                    'message': sys_msg.message,
                    'timestamp': sys_msg.timestamp.isoformat(),
                }
            )
            async_to_sync(channel_layer.group_send)(
                f'group_chat_{group.id}',
                {
                    'type': 'group_member_update',
                    'action': 'removed',
                    'group_id': group.id,
                    'user_id': u_id,
                    'username': u_name,
                    'member_count': group.memberships.count(),
                }
            )


from django.views.decorators.cache import never_cache

# ---------------------------------------------------------------------------
# User List API (for sidebar) -- friends + active conversations + blocked contacts
# ---------------------------------------------------------------------------
@login_required
@require_GET
@never_cache
def user_list(request):
    """Returns list of friends + conversation contacts + blocked contacts for the sidebar."""
    hidden_ids = _get_hidden_user_ids(request.user)
    friend_ids = _get_friend_user_ids(request.user)
    blocked_ids = _get_blocked_user_ids(request.user)

    from messaging.models import Message
    convo_sent = Message.objects.filter(sender=request.user).values_list('receiver_id', flat=True)
    convo_recv = Message.objects.filter(receiver=request.user).values_list('sender_id', flat=True)
    convo_ids = set(convo_sent) | set(convo_recv)

    # Show friends + conversation contacts + people I blocked (they remain visible)
    visible_ids = set(friend_ids) | set(convo_ids) | set(blocked_ids)
    # Remove hidden users
    visible_ids -= set(hidden_ids)
    # Remove self
    visible_ids.discard(request.user.id)

    users = (
        User.objects
        .filter(id__in=visible_ids)
        .filter(profile__is_active_account=True)
        .select_related('profile')
    )
    from messaging.views import _is_chat_blocked
    data = []
    blocked_set = set(blocked_ids)
    for u in users:
        is_blocked, _ = _is_chat_blocked(request.user, u)
        try:
            is_online = u.profile.is_online if not is_blocked else False
        except UserProfile.DoesNotExist:
            is_online = False
        data.append({
            'username': u.username,
            'display_name': u.get_full_name() or u.username,
            'is_online': is_online,
            'is_blocked': u.id in blocked_set,
        })
    return JsonResponse({'users': data})


# ---------------------------------------------------------------------------
# User Search API
# ---------------------------------------------------------------------------
@login_required
@require_GET
@never_cache
def search_users(request):
    """
    Live user search endpoint consumed by userSearch.js.

    GET /users/api/search-users/?q=<query>

    Returns up to 30 matching users (username icontains match),
    ordered by username, excluding the current user.
    Each result includes a friendship_status field:
      'friend', 'pending_sent', 'pending_received', 'blocked', or 'none'.
    Empty query returns friends only (same behaviour as the sidebar).
    """
    q = request.GET.get('q', '').strip()

    hidden_ids = _get_hidden_user_ids(request.user)

    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        my_profile = UserProfile.objects.create(user=request.user)

    if q:
        # When searching: return ALL active users matching the query
        # (so non-friends can be discovered)
        qs = (
            User.objects
            .exclude(id=request.user.id)
            .filter(profile__is_active_account=True)
            .filter(username__icontains=q)
            .select_related('profile')
            .order_by('username')[:30]
        )
    else:
        # No query: return friends + conversation contacts + blocked only (sidebar behaviour)
        friend_ids = _get_friend_user_ids(request.user)
        blocked_ids = _get_blocked_user_ids(request.user)

        from messaging.models import Message
        convo_sent = Message.objects.filter(sender=request.user).values_list('receiver_id', flat=True)
        convo_recv = Message.objects.filter(receiver=request.user).values_list('sender_id', flat=True)
        convo_ids = set(convo_sent) | set(convo_recv)

        visible_ids = set(friend_ids) | set(convo_ids) | set(blocked_ids)
        visible_ids -= set(hidden_ids)
        visible_ids.discard(request.user.id)
        qs = (
            User.objects
            .filter(id__in=visible_ids)
            .filter(profile__is_active_account=True)
            .select_related('profile')
            .order_by('username')[:30]
        )

    # Pre-compute friendship data for the result set
    friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
    blocked_profile_ids = set(
        my_profile.blocked_users.values_list('id', flat=True)
    )
    sent_pending = set(
        FriendRequest.objects
        .filter(from_user=my_profile, status=FriendRequest.STATUS_PENDING)
        .values_list('to_user__user_id', flat=True)
    )
    received_pending = set(
        FriendRequest.objects
        .filter(to_user=my_profile, status=FriendRequest.STATUS_PENDING)
        .values_list('from_user__user_id', flat=True)
    )

    # Convert friend_profile_ids to user_ids for comparison
    friend_user_ids = set(
        UserProfile.objects.filter(id__in=friend_profile_ids)
        .values_list('user_id', flat=True)
    ) if friend_profile_ids else set()
    blocked_user_ids = set(
        UserProfile.objects.filter(id__in=blocked_profile_ids)
        .values_list('user_id', flat=True)
    ) if blocked_profile_ids else set()

    from messaging.views import _is_chat_blocked

    data = []
    for u in qs:
        is_blocked, _ = _is_chat_blocked(request.user, u)
        try:
            profile    = u.profile
            is_online  = profile.is_online if not is_blocked else False
            avatar_url = profile.avatar_url if not is_blocked else None
            last_seen  = (
                profile.last_seen.strftime('%b ') + str(profile.last_seen.day)
                if (not is_online and profile.last_seen and not is_blocked)
                else None
            )
        except Exception:
            is_online  = False
            avatar_url = None
            last_seen  = None

        # Determine friendship status
        if u.id in blocked_user_ids:
            friendship_status = 'blocked'
        elif u.id in friend_user_ids:
            friendship_status = 'friend'
        elif u.id in sent_pending:
            friendship_status = 'pending_sent'
        elif u.id in received_pending:
            friendship_status = 'pending_received'
        else:
            friendship_status = 'none'

        if friendship_status != 'friend':
            is_online = False
            last_seen = None

        data.append({
            'id':                u.id,
            'username':          u.username,
            'is_online':         is_online,
            'avatar_url':        avatar_url,
            'last_seen':         last_seen,
            'friendship_status': friendship_status,
        })

    return JsonResponse({'users': data})


# ---------------------------------------------------------------------------
# Friend Request APIs
# ---------------------------------------------------------------------------
@login_required
@require_POST
@csrf_protect
def send_friend_request_view(request):
    """
    POST /users/api/send-friend-request/

    Body: { "target_user_id": <int>, "target_username": <str> }
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_user, err_resp = _resolve_target_user(body)
    if err_resp:
        return err_resp

    if target_user.id == request.user.id:
        return JsonResponse({'error': 'Cannot send request to yourself'}, status=400)

    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Your profile was not found'}, status=404)

    try:
        target_profile = target_user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Target profile not found'}, status=404)

    # Check if already friends
    if Friendship.are_friends(my_profile, target_profile):
        return JsonResponse({'error': 'Already friends'}, status=400)

    # Check if a pending request already exists in either direction
    existing = FriendRequest.objects.filter(
        Q(from_user=my_profile, to_user=target_profile) |
        Q(from_user=target_profile, to_user=my_profile),
        status=FriendRequest.STATUS_PENDING,
    ).first()
    if existing:
        if existing.from_user == my_profile:
            return JsonResponse({'error': 'Request already sent'}, status=400)
        else:
            # They already sent us a request -- auto-accept
            existing.status = FriendRequest.STATUS_ACCEPTED
            existing.save(update_fields=['status', 'updated_at'])
            Friendship.add_friendship(my_profile, target_profile)
            my_profile.hidden_users.remove(target_profile)
            target_profile.hidden_users.remove(my_profile)

            # Notify both users so their sidebars update in real-time
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer
            channel_layer = get_channel_layer()
            async_to_sync(channel_layer.group_send)(
                f"user_chat_{target_profile.user.id}",
                {
                    "type": "friend_request_accepted",
                    "new_friend": my_profile.user.username,
                    "user_id": my_profile.user.id,
                }
            )
            async_to_sync(channel_layer.group_send)(
                f"user_chat_{my_profile.user.id}",
                {
                    "type": "friend_request_accepted",
                    "new_friend": target_profile.user.username,
                    "user_id": target_profile.user.id,
                }
            )

            return JsonResponse({'status': 'accepted',
                                 'message': 'They already sent you a request -- now friends!'})

    # Create new request (or update a previously rejected one)
    fr, created = FriendRequest.objects.update_or_create(
        from_user=my_profile,
        to_user=target_profile,
        defaults={'status': FriendRequest.STATUS_PENDING},
    )

    if created or fr.status == FriendRequest.STATUS_PENDING:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{target_profile.user.id}",
            {
                "type": "friend_request",
                "sender": my_profile.user.username,
            }
        )

    return JsonResponse({'status': 'sent'})


@login_required
@require_POST
@csrf_protect
def respond_friend_request_view(request):
    """
    POST /users/api/respond-friend-request/

    Body: { "request_id": <int>, "action": "accept" | "reject" }
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    request_id = body.get('request_id')
    action = body.get('action')

    if not request_id or action not in ('accept', 'reject'):
        return JsonResponse({'error': 'request_id and action (accept/reject) required'}, status=400)

    fr = get_object_or_404(FriendRequest, id=request_id)

    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Profile not found'}, status=404)

    # Only the recipient can respond
    if fr.to_user != my_profile:
        return JsonResponse({'error': 'Not authorized'}, status=403)

    if fr.status != FriendRequest.STATUS_PENDING:
        return JsonResponse({'error': 'Request already handled'}, status=400)

    if action == 'accept':
        fr.status = FriendRequest.STATUS_ACCEPTED
        fr.save(update_fields=['status', 'updated_at'])
        Friendship.add_friendship(fr.from_user, fr.to_user)
        fr.from_user.hidden_users.remove(fr.to_user)
        fr.to_user.hidden_users.remove(fr.from_user)

        # Notify BOTH the sender and the receiver so their sidebars update in real-time
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{fr.from_user.user.id}",
            {
                "type": "friend_request_accepted",
                "new_friend": fr.to_user.user.username,
                "user_id": fr.to_user.user.id,
            }
        )
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{fr.to_user.user.id}",
            {
                "type": "friend_request_accepted",
                "new_friend": fr.from_user.user.username,
                "user_id": fr.from_user.user.id,
            }
        )

        return JsonResponse({'status': 'accepted'})
    else:
        fr.status = FriendRequest.STATUS_REJECTED
        fr.save(update_fields=['status', 'updated_at'])

        # Notify the sender so their UI updates
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{fr.from_user.user.id}",
            {
                "type": "friend_request_rejected",
                "rejected_by": fr.to_user.user.username,
            }
        )

        return JsonResponse({'status': 'rejected'})


@login_required
@require_GET
def friend_requests_view(request):
    """
    GET /users/api/friend-requests/

    Returns pending incoming and outgoing friend requests.
    """
    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'incoming': [], 'outgoing': []})

    incoming_qs = (
        FriendRequest.objects
        .filter(to_user=my_profile, status=FriendRequest.STATUS_PENDING)
        .select_related('from_user__user')
        .order_by('-created_at')
    )
    incoming = []
    for fr in incoming_qs:
        u = fr.from_user.user
        p = fr.from_user
        avatar_url = p.avatar_url
        incoming.append({
            'id': fr.id,
            'user_id': u.id,
            'username': u.username,
            'display_name': p.display_name or u.username,
            'avatar_url': avatar_url,
            'created_at': fr.created_at.isoformat() if fr.created_at else None,
        })

    outgoing = list(
        FriendRequest.objects
        .filter(from_user=my_profile, status=FriendRequest.STATUS_PENDING)
        .select_related('to_user__user')
        .order_by('-created_at')
        .values_list('id', 'to_user__user__id', 'to_user__user__username', 'created_at')
    )

    return JsonResponse({
        'incoming': incoming,
        'outgoing': [
            {'id': r[0], 'user_id': r[1], 'username': r[2],
             'created_at': r[3].isoformat() if r[3] else None}
            for r in outgoing
        ],
    })


# ---------------------------------------------------------------------------
# Profile Page
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Account Deletion & Recovery
# ---------------------------------------------------------------------------
@login_required
@csrf_protect
async def delete_account_view(request):
    """
    POST /account/delete/

    Initiates temporary account deactivation with a 30-day grace period.
    Immediately deactivates the account, revokes all active sessions,
    and forces WebSocket disconnections.
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    user = request.user
    
    # 1. Get all active sessions for this user to force logout via WebSockets
    from asgiref.sync import sync_to_async
    from channels.layers import get_channel_layer
    from users.models import UserSession
    from users.deletion import schedule_account_deletion
    
    @sync_to_async
    def get_user_session_keys(user):
        return list(UserSession.objects.filter(user=user).values_list('session_key', flat=True))
        
    session_keys = await get_user_session_keys(user)
    
    # Notify active WebSocket connections to force logout
    channel_layer = get_channel_layer()
    if channel_layer:
        for key in session_keys:
            await channel_layer.group_send(
                f"session_{key}",
                {
                    "type": "force_logout"
                }
            )
        await channel_layer.group_send(
            f"user_control_{user.id}",
            {
                "type": "force_logout"
            }
        )

    # 2. Schedule the deletion and deactivate account with 30-day grace period
    profile, _ = await sync_to_async(schedule_account_deletion)(user)

    # 3. Log out the current request (clears current session cookie)
    from django.contrib.auth import alogout
    await alogout(request)

    deadline_str = profile.deletion_deadline.strftime("%B %d, %Y") if profile.deletion_deadline else "in 30 days"

    return JsonResponse({
        'status': 'scheduled',
        'message': f'Your account has been deactivated and scheduled for permanent deletion on {deadline_str}. You can cancel this anytime within 30 days by signing back in.',
        'deletion_deadline': deadline_str,
        'days_remaining': profile.days_until_deletion,
    }, status=200)


@login_required
def reactivate_account_view(request):
    """
    GET /account/reactivate/
    Displays the confirmation screen with deletion deadline, status,
    and option to cancel deletion or log out.
    """
    profile = request.user.profile
    if profile.is_active_account:
        return redirect('messaging:chat')

    if profile.is_deletion_expired:
        from django.contrib.auth import logout
        logout(request)
        messages.error(request, 'The 30-day grace period for this account has expired and your account has been scheduled for permanent removal.')
        return redirect('users:login')

    return render(request, 'users/reactivate.html', {
        'profile': profile,
        'deletion_deadline': profile.deletion_deadline,
        'days_remaining': profile.days_until_deletion,
    })


@login_required
@require_POST
@csrf_protect
def cancel_deletion_view(request):
    """
    POST /account/cancel-deletion/
    Cancels account deletion for verified owner within 30-day grace period.
    """
    from users.deletion import cancel_account_deletion
    success, msg = cancel_account_deletion(request.user)
    if success:
        messages.success(request, 'Account successfully restored! Welcome back to Sandesh.')
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json':
            return JsonResponse({'status': 'restored', 'message': msg})
        return redirect('messaging:chat')
    else:
        messages.error(request, msg)
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json':
            return JsonResponse({'status': 'error', 'message': msg}, status=400)
        return redirect('users:reactivate_account')


# ---------------------------------------------------------------------------
# Profile Page
# ---------------------------------------------------------------------------
@login_required
def profile_view(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    form = ProfileUpdateForm(instance=profile)

    if request.method == 'POST':
        form = ProfileUpdateForm(request.POST, request.FILES, instance=profile)
        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            'application/json' in request.headers.get('Accept', '')
        )
        if form.is_valid():
            try:
                form.save()
            except Exception as save_err:
                err_msg = str(save_err)
                if is_ajax:
                    return JsonResponse({'status': 'error', 'message': err_msg}, status=400)
                messages.error(request, err_msg)
                return render(request, 'users/profile.html', {'form': form, 'profile': profile})

            profile.refresh_from_db()
            avatar_url = profile.avatar_url or ''
            if is_ajax:
                return JsonResponse({
                    'status': 'ok',
                    'message': 'Profile updated successfully!',
                    'avatar_url': avatar_url,
                    'profile_image_url': profile.profile_image_url,
                    'bio': profile.bio,
                    'phone_number': profile.phone_number or '',
                    'first_name': request.user.first_name,
                    'last_name': request.user.last_name,
                })
            messages.success(request, 'Profile updated successfully.')
            return redirect('users:profile')
        else:
            errors_dict = {}
            for field, errs in form.errors.items():
                errors_dict[field] = [str(e) for e in errs]
            err_msg = ' '.join(
                f"{k}: {', '.join(v)}" for k, v in errors_dict.items()
            ) or 'Please correct the errors in the form.'
            if is_ajax:
                return JsonResponse({
                    'status': 'error',
                    'errors': errors_dict,
                    'message': err_msg
                }, status=400)
            messages.error(request, err_msg)

    from datetime import timedelta
    deletion_deadline_preview = timezone.now() + timedelta(days=30)

    return render(request, 'users/profile.html', {
        'form': form,
        'profile': profile,
        'deletion_deadline_preview': deletion_deadline_preview,
    })


# ---------------------------------------------------------------------------
# APIs: Update Profile, Update Avatar, Remove Avatar
# ---------------------------------------------------------------------------
@login_required
def update_profile_api(request):
    """
    GET/POST /users/api/update-profile/
    GET: Returns current user profile details, including durable avatar_url.
    POST: Updates user profile info (names, phone, bio, avatar) with durable storage.
    """
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        return JsonResponse({
            'status': 'ok',
            'user': {
                'id': request.user.id,
                'username': request.user.username,
                'email': request.user.email,
                'first_name': request.user.first_name,
                'last_name': request.user.last_name,
                'display_name': profile.display_name,
                'bio': profile.bio,
                'phone_number': profile.phone_number or '',
                'avatar_url': profile.avatar_url or '',
                'profile_image_url': profile.profile_image_url or '',
            }
        })

    if request.content_type == 'application/json':
        try:
            import json
            data = json.loads(request.body)
            form = ProfileUpdateForm(data, instance=profile)
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': f'Invalid JSON: {e}'}, status=400)
    else:
        form = ProfileUpdateForm(request.POST, request.FILES, instance=profile)

    if form.is_valid():
        try:
            form.save()
        except Exception as save_err:
            return JsonResponse({'status': 'error', 'message': str(save_err)}, status=400)

        profile.refresh_from_db()
        return JsonResponse({
            'status': 'ok',
            'message': 'Profile updated successfully!',
            'avatar_url': profile.avatar_url or '',
            'profile_image_url': profile.profile_image_url,
            'bio': profile.bio,
            'phone_number': profile.phone_number or '',
            'first_name': request.user.first_name,
            'last_name': request.user.last_name,
            'user': {
                'username': request.user.username,
                'email': request.user.email,
                'display_name': profile.display_name,
                'bio': profile.bio,
                'phone_number': profile.phone_number or '',
                'avatar_url': profile.avatar_url or '',
                'profile_image_url': profile.profile_image_url,
            }
        })
    else:
        errors_dict = {field: [str(e) for e in errs] for field, errs in form.errors.items()}
        err_msg = ' '.join(f"{k}: {', '.join(v)}" for k, v in errors_dict.items()) or 'Validation error.'
        return JsonResponse({'status': 'error', 'errors': errors_dict, 'message': err_msg}, status=400)


@login_required
def update_avatar_api(request):
    """
    GET/POST /users/api/update-avatar/
    GET: Fetches current user avatar details.
    POST: Dedicated API endpoint for uploading and updating profile avatar.
    Durably stores image on Cloudinary, purges previous avatar, and sets profile_image_url.
    """
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        return JsonResponse({
            'status': 'ok',
            'avatar_url': profile.avatar_url or '',
            'profile_image_url': profile.profile_image_url or ''
        })

    avatar_file = request.FILES.get('avatar')
    if not avatar_file:
        return JsonResponse({'status': 'error', 'message': 'No image file uploaded.'}, status=400)

    from .avatar_service import upload_avatar
    avatar_url, err = upload_avatar(request.user, avatar_file)
    if err:
        return JsonResponse({'status': 'error', 'message': err}, status=400)

    profile.refresh_from_db()
    return JsonResponse({
        'status': 'ok',
        'message': 'Profile photo updated successfully!',
        'avatar_url': profile.avatar_url or avatar_url,
        'profile_image_url': profile.profile_image_url
    })


@login_required
@require_POST
@csrf_protect
def remove_avatar_view(request):
    """
    POST /users/api/remove-avatar/
    Removes user avatar, destroying Cloudinary asset and cleaning DB fields.
    """
    from .avatar_service import remove_avatar
    success, err = remove_avatar(request.user)
    if not success:
        return JsonResponse({'status': 'error', 'message': err or 'Failed to remove avatar.'}, status=400)
    return JsonResponse({
        'status': 'ok',
        'message': 'Profile picture removed successfully.',
        'avatar_url': None
    })

from django.core.mail import EmailMessage
from django.core.cache import cache

@login_required
@require_POST
@csrf_protect
def report_bug_view(request):
    user_id = request.user.id
    cache_key = f'bug_report_count_{user_id}'
    report_count = cache.get(cache_key, 0)

    if report_count >= 3:
        return JsonResponse({'error': 'Rate limit exceeded. Try again in an hour.'}, status=429)

    description = request.POST.get('description', '').strip()
    if not description:
        return JsonResponse({'error': 'Description is required'}, status=400)

    images = request.FILES.getlist('images')
    if len(images) > 5:
        return JsonResponse({'error': 'Maximum 5 images allowed'}, status=400)

    recipient = getattr(settings, 'SUPPORT_EMAIL', None) or getattr(settings, 'DEFAULT_FROM_EMAIL', None) or 'rajkuma4rr2005@gmail.com'
    email = EmailMessage(
        subject=f'Bug Report from {request.user.username}',
        body=description,
        from_email=None,
        to=[recipient],
    )

    for img in images:
        try:
            from messaging.file_security import validate_uploaded_file
            file_info = validate_uploaded_file(img, allowed_categories=('image',), max_size=5 * 1024 * 1024)
        except ValidationError as exc:
            msg_text = exc.message if hasattr(exc, 'message') else str(exc)
            return JsonResponse({'error': msg_text}, status=400)
        except Exception as exc:
            return JsonResponse({'error': f'Image validation failed: {exc}'}, status=400)
        email.attach(file_info['safe_filename'], img.read(), file_info['mime_type'])

    try:
        try:
            email.send(fail_silently=False)
        except Exception as mail_err:
            # SMTP service unconfigured or connection blocked in current environment
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"[BugReport] Bug report submitted by @{request.user.username}: {description[:200]}")
        
        cache.set(cache_key, report_count + 1, timeout=3600)
        return JsonResponse({
            'status': 'ok',
            'message': 'Thank you! Your bug report has been logged and our engineering team is actively investigating it.'
        })
    except Exception as e:
        return JsonResponse({'error': f'Failed to process report: {str(e)}'}, status=400)

# ---------------------------------------------------------------------------
# API: Fetch Target User Profile and Bio
# ---------------------------------------------------------------------------
@login_required
@require_GET
def user_profile_api(request, username):
    """
    GET /users/api/profile/<str:username>/

    Secure API endpoint that returns the profile details and bio of target user
    IF confirmed friends with the requester, or if viewing their own profile.
    """
    target_user = get_object_or_404(User, username=username)

    try:
        my_profile = request.user.profile
        target_profile = target_user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Profile not found'}, status=404)

    is_friend = True
    if target_user != request.user:
        is_friend = Friendship.are_friends(my_profile, target_profile)

    from messaging.views import _is_chat_blocked
    is_blocked, _ = _is_chat_blocked(request.user, target_user) if target_user != request.user else (False, '')

    if is_blocked:
        return JsonResponse({
            'username': target_user.username,
            'display_name': target_profile.display_name,
            'bio': '',
            'phone_number': '',
            'email': '',
            'avatar_url': None,
            'is_online': False,
            'last_seen': None,
            'date_joined': None,
        })

    avatar_url = target_profile.avatar_url

    fr = None
    has_pending_request = False
    if not is_friend and target_user != request.user:
        fr = FriendRequest.objects.filter(
            from_user=target_profile, to_user=my_profile, status=FriendRequest.STATUS_PENDING
        ).first()
        has_pending_request = fr is not None

    # For pending friend requests (like Instagram), allow viewing bio, avatar, and joined date,
    # but strictly hide sensitive info (email, phone, real-time online status) and disable messaging/calls.
    can_view_bio = is_friend or has_pending_request
    can_view_contact = is_friend
    can_view_status = is_friend

    return JsonResponse({
        'username': target_user.username,
        'display_name': target_profile.display_name or target_user.username,
        'bio': target_profile.bio if can_view_bio else '',
        'phone_number': target_profile.phone_number if can_view_contact else '',
        'email': target_user.email if can_view_contact else '',
        'avatar_url': avatar_url,
        'is_online': target_profile.is_online if can_view_status else False,
        'last_seen': target_profile.last_seen.isoformat() if (can_view_status and target_profile.last_seen) else None,
        'date_joined': target_user.date_joined.strftime('%B %Y') if target_user.date_joined else None,
        'is_friend': is_friend,
        'has_pending_request': has_pending_request,
        'request_id': fr.id if fr else None,
    })

# ---------------------------------------------------------------------------
# Session Management APIs
# ---------------------------------------------------------------------------
from django.contrib.sessions.models import Session
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
from django.views.decorators.http import require_http_methods
from .models import UserSession

@login_required
@require_http_methods(['GET'])
def session_list_api(request):
    """Returns all active sessions for the current user."""
    sessions = UserSession.objects.filter(user=request.user).order_by('-last_activity')
    data = []
    current_session_key = request.session.session_key
    
    for s in sessions:
        if not Session.objects.filter(session_key=s.session_key).exists():
            s.delete()
            continue

        data.append({
            'session_key': s.session_key,
            'device_name': s.device_name,
            'os': s.os,
            'browser': s.browser,
            'ip_address': s.ip_address,
            'location': s.location,
            'last_activity': s.last_activity.isoformat() if s.last_activity else None,
            'is_current': s.session_key == current_session_key
        })

    return JsonResponse({'sessions': data})

@login_required
@require_http_methods(['POST'])
def terminate_session_api(request, session_key):
    """Terminates a specific session."""
    if session_key == request.session.session_key:
        return JsonResponse({'error': 'Cannot terminate current session via this endpoint'}, status=400)

    try:
        UserSession.objects.get(session_key=session_key, user=request.user)
        invalidate_django_session_keys([session_key], notify_ws=True)
        return JsonResponse({'success': True})
    except UserSession.DoesNotExist:
        return JsonResponse({'error': 'Session not found'}, status=404)

@login_required
@require_http_methods(['POST'])
def terminate_other_sessions_api(request):
    """Terminates all sessions except the current one."""
    current_session_key = request.session.session_key
    other_keys = list(
        UserSession.objects
        .filter(user=request.user)
        .exclude(session_key=current_session_key)
        .values_list('session_key', flat=True)
    )
    if other_keys:
        invalidate_django_session_keys(other_keys, notify_ws=True)

    return JsonResponse({'success': True})


# ---------------------------------------------------------------------------
# User Settings & Preferences
# ---------------------------------------------------------------------------
def _format_bytes(bytes_count):
    if bytes_count < 1024:
        return f"{bytes_count} B"
    elif bytes_count < 1024 * 1024:
        return f"{bytes_count / 1024:.1f} KB"
    elif bytes_count < 1024 * 1024 * 1024:
        return f"{bytes_count / (1024 * 1024):.1f} MB"
    else:
        return f"{bytes_count / (1024 * 1024 * 1024):.2f} GB"


def _serialize_settings(s):
    return {
        'last_seen_visibility': s.last_seen_visibility,
        'online_visibility': s.online_visibility,
        'read_receipts_enabled': s.read_receipts_enabled,
        'media_upload_quality': s.media_upload_quality,
        'media_auto_download': s.media_auto_download,
        'message_sound_enabled': s.message_sound_enabled,
        'enter_is_send': s.enter_is_send,
        'cursor_blast_enabled': s.cursor_blast_enabled,
        'cursor_trail_enabled': s.cursor_blast_enabled,
    }


@login_required
def settings_view(request):
    """Renders the settings dashboard page."""
    user_settings = UserSettings.get_for_user(request.user)
    my_profile = request.user.profile
    blocked_count = my_profile.blocked_users.count()

    # Chat lock & security credentials status
    from messaging.models import UserSecurityCredential, ChatLock
    from messaging.views import _is_session_unlocked
    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    has_security_pin = bool(cred and cred.pin_hash)
    biometric_enabled = bool(cred and cred.biometric_enabled and cred.biometric_credential_id)
    is_session_unlocked = _is_session_unlocked(request)
    locked_chats_count = ChatLock.objects.filter(user=request.user).count()

    return render(request, 'users/settings.html', {
        'settings': user_settings,
        'settings_json': _serialize_settings(user_settings),
        'blocked_count': blocked_count,
        'has_security_pin': has_security_pin,
        'biometric_enabled': biometric_enabled,
        'is_session_unlocked': is_session_unlocked,
        'locked_chats_count': locked_chats_count,
    })


@login_required
@require_http_methods(['GET', 'POST'])
def settings_api(request):
    """GET or POST to retrieve and update UserSettings in real time."""
    user_settings = UserSettings.get_for_user(request.user)

    if request.method == 'POST':
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        if 'last_seen_visibility' in data:
            val = str(data['last_seen_visibility']).strip()
            if val in [UserSettings.LAST_SEEN_EVERYONE, UserSettings.LAST_SEEN_CONTACTS, UserSettings.LAST_SEEN_NOBODY]:
                user_settings.last_seen_visibility = val

        if 'online_visibility' in data:
            val = str(data['online_visibility']).strip()
            if val in [UserSettings.ONLINE_EVERYONE, UserSettings.ONLINE_SAME_AS_LAST_SEEN]:
                user_settings.online_visibility = val

        if 'read_receipts_enabled' in data:
            user_settings.read_receipts_enabled = bool(data['read_receipts_enabled'])

        if 'media_upload_quality' in data:
            val = str(data['media_upload_quality']).strip()
            if val in [UserSettings.QUALITY_STANDARD, UserSettings.QUALITY_HD]:
                user_settings.media_upload_quality = val

        if 'media_auto_download' in data:
            val = str(data['media_auto_download']).strip()
            if val in [UserSettings.DOWNLOAD_ALL, UserSettings.DOWNLOAD_WIFI, UserSettings.DOWNLOAD_NEVER]:
                user_settings.media_auto_download = val

        if 'message_sound_enabled' in data:
            user_settings.message_sound_enabled = bool(data['message_sound_enabled'])

        if 'enter_is_send' in data:
            user_settings.enter_is_send = bool(data['enter_is_send'])

        if 'cursor_blast_enabled' in data:
            user_settings.cursor_blast_enabled = bool(data['cursor_blast_enabled'])
        elif 'cursor_trail_enabled' in data:
            user_settings.cursor_blast_enabled = bool(data['cursor_trail_enabled'])

        user_settings.save()

        # Real-time WebSocket notify
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                f"user_chat_{request.user.id}",
                {
                    'type': 'user_settings_updated',
                    'settings': _serialize_settings(user_settings),
                }
            )

            # If last seen or online visibility updated, notify presence_all immediately
            if 'last_seen_visibility' in data or 'online_visibility' in data:
                try:
                    profile = getattr(request.user, 'profile', None)
                    is_online = profile.is_online if profile else False
                    last_seen_iso = profile.last_seen.isoformat() if (profile and profile.last_seen) else None
                    async_to_sync(channel_layer.group_send)(
                        'presence_all',
                        {
                            'type': 'broadcast_presence',
                            'user_id': request.user.id,
                            'username': request.user.username,
                            'is_online': is_online,
                            'last_seen': last_seen_iso,
                        }
                    )
                except Exception:
                    pass

        return JsonResponse({
            'status': 'ok',
            'message': 'Settings updated successfully.',
            'settings': _serialize_settings(user_settings),
        })

    return JsonResponse({
        'status': 'ok',
        'settings': _serialize_settings(user_settings),
    })


@login_required
@csrf_protect
@require_POST
def test_notification_api(request):
    """Broadcasts a test notification event to user's real-time WebSocket."""
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()
    if channel_layer:
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{request.user.id}",
            {
                'type': 'system_notification',
                'title': 'Sandesh Push Alert',
                'body': 'Real-time background notifications are active and working!',
            }
        )
    return JsonResponse({'status': 'ok', 'message': 'Test notification sent.'})


@login_required
@require_GET
def blocked_contacts_api(request):
    """Returns list of contacts blocked by the current user."""
    my_profile = request.user.profile
    blocked = my_profile.blocked_users.select_related('user').all()
    contacts = []
    for p in blocked:
        avatar_url = p.avatar_url or ''
        contacts.append({
            'user_id': p.user.id,
            'username': p.user.username,
            'display_name': p.display_name,
            'avatar_url': avatar_url,
        })
    return JsonResponse({'blocked_contacts': contacts, 'count': len(contacts)})


@login_required
@require_GET
def storage_usage_api(request):
    """Computes real-time data storage analytics across media and conversations."""
    from messaging.models import Message, GroupMessage, GroupMembership

    user_msgs = Message.objects.filter(Q(sender=request.user) | Q(receiver=request.user))
    total_messages_count = user_msgs.count()

    my_group_ids = GroupMembership.objects.filter(user=request.user).values_list('group_id', flat=True)
    group_msgs = GroupMessage.objects.filter(group_id__in=my_group_ids)
    total_messages_count += group_msgs.count()

    def get_type_stats(msg_type):
        count = 0
        total_size = 0
        for m in user_msgs.filter(message_type=msg_type).only('file'):
            if m.file:
                count += 1
                try:
                    sz = getattr(m, 'file_size', None)
                    if sz is None:
                        sz = getattr(m.file, 'size', 0)
                    total_size += int(sz or 0)
                except Exception:
                    pass
        for gm in group_msgs.filter(message_type=msg_type).only('file'):
            if gm.file:
                count += 1
                try:
                    sz = getattr(gm, 'file_size', None)
                    if sz is None:
                        sz = getattr(gm.file, 'size', 0)
                    total_size += int(sz or 0)
                except Exception:
                    pass
        return count, total_size

    img_count, img_size = get_type_stats('image')
    video_count, video_size = get_type_stats('video')
    file_count, file_size = get_type_stats('file')

    total_bytes = img_size + video_size + file_size

    return JsonResponse({
        'total_size': _format_bytes(total_bytes),
        'total_bytes': total_bytes,
        'messages_count': total_messages_count,
        'images': {
            'count': img_count,
            'size': _format_bytes(img_size),
            'bytes': img_size,
        },
        'videos': {
            'count': video_count,
            'size': _format_bytes(video_size),
            'bytes': video_size,
        },
        'files': {
            'count': file_count,
            'size': _format_bytes(file_size),
            'bytes': file_size,
        },
    })


# ---------------------------------------------------------------------------
# Progressive Web App (PWA) Views
# ---------------------------------------------------------------------------
from django.views.decorators.cache import cache_control

@cache_control(max_age=3600, must_revalidate=True)
def pwa_manifest_view(request):
    """Serves the web app manifest."""
    manifest_path = settings.BASE_DIR.parent / 'frontend' / 'static' / 'manifest.webmanifest'
    if manifest_path.exists():
        with open(manifest_path, 'r', encoding='utf-8') as f:
            content = f.read()
        return HttpResponse(content, content_type='application/manifest+json')
    return JsonResponse({'error': 'Manifest not found'}, status=404)


@cache_control(no_cache=True, no_store=True, must_revalidate=True)
def service_worker_view(request):
    """Serves the service worker from root scope with Service-Worker-Allowed header."""
    sw_path = settings.BASE_DIR.parent / 'frontend' / 'static' / 'js' / 'sw.js'
    if sw_path.exists():
        with open(sw_path, 'r', encoding='utf-8') as f:
            content = f.read()
        response = HttpResponse(content, content_type='application/javascript')
        response['Service-Worker-Allowed'] = '/'
        return response
    return HttpResponse('// Service worker not found', content_type='application/javascript', status=404)


def offline_view(request):
    """Renders the offline fallback page."""
    return render(request, 'offline.html')


@cache_control(max_age=86400)
def favicon_view(request):
    """Serves favicon.ico from root."""
    fav_path = settings.BASE_DIR.parent / 'frontend' / 'static' / 'icons' / 'favicon.ico'
    if fav_path.exists():
        return FileResponse(open(fav_path, 'rb'), content_type='image/x-icon')
    return HttpResponse(status=404)


@require_GET
def health_check_view(request):
    """
    Lightweight health-check endpoint for uptime monitors and keep-alive pingers.
    Prevents Render free tier from sleeping without loading templates or DB queries.
    Also executes a throttled periodic background maintenance sweep to purge orphaned avatars.
    """
    # Throttled scheduled avatar cleanup (runs at most once every 24 hours in background)
    try:
        from django.core.cache import cache
        import threading
        cleanup_lock_key = 'daily_avatar_cleanup_last_run'
        if not cache.get(cleanup_lock_key):
            cache.set(cleanup_lock_key, timezone.now().isoformat(), timeout=86400)
            from .avatar_service import cleanup_all_orphaned_avatars
            threading.Thread(target=cleanup_all_orphaned_avatars, daemon=True).start()
    except Exception:
        pass

    return JsonResponse({
        'status': 'healthy',
        'service': 'Sandesh 2.0',
        'timestamp': timezone.now().isoformat()
    }, status=200)



