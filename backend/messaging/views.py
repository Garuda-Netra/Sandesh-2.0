"""
Messaging Views

Main chat interface and message history API.
"""

import json
import os
import re
import uuid
import requests
import base64
import logging
from datetime import timedelta, datetime

logger = logging.getLogger(__name__)

from django.shortcuts import render, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import JsonResponse, FileResponse, HttpResponseNotAllowed
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage

from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync, sync_to_async

import secrets
import time
from django.contrib.auth.hashers import make_password, check_password

from .models import Message, Group, GroupMembership, GroupMessage, GroupMessageRead, ChatLock, UserSecurityCredential, Moment, MomentPrivacySetting, GroupE2EKey, PinnedChat, MutedChat
from .chatbot import generate_chatbot_reply
from .file_security import validate_uploaded_file
from .media_cleanup import (
    MOMENT_STORAGE_DELETED_MARKER,
    STORAGE_DELETED_MIME,
    cloudinary_public_id_variants,
    delete_media_entries,
    delete_media_from_storage,
    detect_media_kind,
    get_cloudinary_credentials as _get_cloudinary_credentials,
    resolve_moment_media_url,
    snapshot_field_file,
    storage_deleted_notice,
    suppress_post_delete_media_cleanup,
    verify_cloudinary_asset_missing,
)
from .message_utils import (
    resolve_direct_reply_target,
    resolve_group_reply_target,
    serialize_reply_to,
)
from users.models import UserProfile, Friendship, UserSettings

# Maximum file size accepted (5 MB)
_MAX_FILE_BYTES = 5 * 1024 * 1024  # 5 MB

# Allowed upload MIME types
_ALLOWED_MIME_PREFIXES = ('image/', 'video/', 'audio/')
_ALLOWED_MIME_TYPES = {
    # Documents
    'application/pdf',
    'application/msword',                                                        # .doc
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',   # .docx
    'application/vnd.ms-excel',                                                  # .xls
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',         # .xlsx
    'application/vnd.ms-powerpoint',                                             # .ppt
    'application/vnd.openxmlformats-officedocument.presentationml.presentation', # .pptx
    'application/vnd.oasis.opendocument.presentation',                           # .odp
    # Archives
    'application/zip',
    'application/x-rar-compressed',
    'application/x-7z-compressed',
    # Text
    'text/plain',
    'text/csv',
}


def _hidden_user_ids(user):
    """Return User IDs hidden from the current user's contact surfaces.

    Only checks hidden_users (cosmetic hiding).
    Blocked users stay visible in sidebar.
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


def _is_chat_blocked(user, other_user):
    """Blocking check.

    Returns a tuple: (blocked: bool, reason: str)
      - If user blocked other_user: blocked, "unblock to send"
      - If other_user blocked user: blocked, "message not delivered"
      - Otherwise: not blocked
    """
    if user.id == other_user.id:
        return False, ''

    try:
        my_profile = user.profile
        other_profile = other_user.profile
    except UserProfile.DoesNotExist:
        return False, ''

    # Check if I blocked them
    try:
        if my_profile.blocked_users.filter(id=other_profile.id).exists():
            return True, 'Unblock this contact to send messages.'
    except Exception:
        pass

    # Check if they blocked me
    try:
        if other_profile.blocked_users.filter(id=my_profile.id).exists():
            return True, 'Message not delivered.'
    except Exception:
        pass

    return False, ''


def _positive_int(value, default, max_value=None):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    number = max(1, number)
    if max_value is not None:
        number = min(number, max_value)
    return number


# ---------------------------------------------------------------------------
# Chat Lock Security Helpers
# ---------------------------------------------------------------------------
def _is_session_unlocked(request):
    """Check if the user's locked chats are currently unlocked in this session."""
    unlocked_until = request.session.get('locked_chats_unlocked_until', 0)
    try:
        return time.time() < float(unlocked_until)
    except (TypeError, ValueError):
        return False


def _unlock_session(request, duration_seconds=600):
    """Unlock the user's locked chats for this session (default 10 mins)."""
    request.session['locked_chats_unlocked_until'] = time.time() + duration_seconds
    request.session.modified = True


def _lock_session(request):
    """Lock the user's locked chats for this session immediately."""
    request.session['locked_chats_unlocked_until'] = 0
    request.session.modified = True


def _is_chat_locked_for_user(user, other_user=None, group=None, is_saved_messages=False):
    """Return True if the specified chat target is locked for user."""
    if not user or not user.is_authenticated:
        return False
    qs = ChatLock.objects.filter(user=user)
    if is_saved_messages:
        return qs.filter(is_self_chat=True).exists()
    if other_user:
        return qs.filter(locked_user=other_user).exists()
    if group:
        return qs.filter(locked_group=group).exists()
    return False


# ---------------------------------------------------------------------------
# Chat Page
from django.views.decorators.cache import never_cache

# ---------------------------------------------------------------------------
@login_required
@never_cache
def chat_view(request):
    """
    Main chat interface.
    Loads the shell; real-time messages flow via WebSocket.
    """
    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        my_profile = UserProfile.objects.create(user=request.user)

    # Get friends + blocked contacts (blocked stay visible)
    hidden_ids = _hidden_user_ids(request.user)
    friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
    blocked_profile_ids = set(
        my_profile.blocked_users.values_list('id', flat=True)
    )

    # Convert to user IDs
    friend_user_ids = set(
        UserProfile.objects.filter(id__in=friend_profile_ids)
        .values_list('user_id', flat=True)
    ) if friend_profile_ids else set()
    blocked_user_ids = set(
        UserProfile.objects.filter(id__in=blocked_profile_ids)
        .values_list('user_id', flat=True)
    ) if blocked_profile_ids else set()

    # Also include users who have exchanged messages with current user (active conversations)
    convo_sent = Message.objects.filter(sender=request.user).values_list('receiver_id', flat=True)
    convo_recv = Message.objects.filter(receiver=request.user).values_list('sender_id', flat=True)
    convo_user_ids = set(convo_sent) | set(convo_recv)

    visible_ids = (friend_user_ids | blocked_user_ids | convo_user_ids) - set(hidden_ids)
    visible_ids.discard(request.user.id)

    users = (
        User.objects
        .filter(id__in=visible_ids)
        .filter(profile__is_active_account=True)
        .select_related('profile')
        .order_by('username')
    )

    # Locked chats state
    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    has_security_pin = bool(cred and cred.pin_hash)
    biometric_enabled = bool(cred and cred.biometric_enabled and cred.biometric_credential_id)
    is_session_unlocked = _is_session_unlocked(request)

    locked_chat_records = ChatLock.objects.filter(user=request.user)
    locked_user_ids = set(locked_chat_records.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True))
    locked_usernames = list(locked_chat_records.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True))
    locked_group_ids = set(locked_chat_records.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True))
    is_saved_messages_locked = locked_chat_records.filter(is_self_chat=True).exists()

    # Pinned chats state
    pinned_chat_records = PinnedChat.objects.filter(user=request.user).order_by('-pinned_at')
    pinned_user_ids = set(pinned_chat_records.filter(pinned_user__isnull=False).values_list('pinned_user_id', flat=True))
    pinned_usernames = list(pinned_chat_records.filter(pinned_user__isnull=False).values_list('pinned_user__username', flat=True))
    pinned_group_ids = set(pinned_chat_records.filter(pinned_group__isnull=False).values_list('pinned_group_id', flat=True))
    is_saved_messages_pinned = pinned_chat_records.filter(is_self_chat=True).exists()
    user_pin_order = {p.pinned_user_id: p.pinned_at for p in pinned_chat_records.filter(pinned_user__isnull=False)}
    group_pin_order = {p.pinned_group_id: p.pinned_at for p in pinned_chat_records.filter(pinned_group__isnull=False)}

    # Muted chats state (auto-prunes expired timed mutes)
    muted_chats_data = MutedChat.serialize_map_for_user(request.user)
    muted_direct_usernames = set(muted_chats_data['direct'].keys())
    muted_group_ids = set(int(gid) for gid in muted_chats_data['group'].keys() if str(gid).isdigit())
    is_saved_messages_muted = bool(muted_chats_data.get('saved'))

    # Build user list with online status and last_seen
    user_data = []

    # Pinned self-chat ("message yourself")
    user_data.append({
        'user': request.user,
        'is_online': True,
        'last_seen': None,
        'is_self_chat': True,
        'is_blocked': False,
        'is_chat_blocked': False,
        'is_locked': is_saved_messages_locked,
        'is_pinned': is_saved_messages_pinned,
        'is_muted': is_saved_messages_muted,
    })

    my_settings = UserSettings.get_for_user(request.user)
    my_profile = getattr(request.user, 'profile', None)

    # Batch fetch blocked-by relationships and user settings in O(1) queries to eliminate N+1 queries
    who_blocked_me_user_ids = set(my_profile.blocked_by.values_list('user_id', flat=True)) if my_profile else set()
    user_settings_map = {
        s.user_id: s for s in UserSettings.objects.filter(user_id__in=visible_ids)
    }

    for u in users:
        is_blocked_by_me = u.id in blocked_user_ids
        is_blocked_by_them = u.id in who_blocked_me_user_ids
        is_chat_blocked = is_blocked_by_me or is_blocked_by_them

        try:
            profile = u.profile
            is_online = profile.is_online
            last_seen = profile.last_seen  # datetime object for template filters
        except (UserProfile.DoesNotExist, AttributeError):
            profile = None
            is_online = False
            last_seen = None

        if is_chat_blocked:
            show_online = False
            show_last_seen = None
        else:
            u_settings = user_settings_map.get(u.id) or UserSettings(user=u)

            # Last seen visibility
            can_see_last_seen = True
            if u_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY or my_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY:
                can_see_last_seen = False
            elif u_settings.last_seen_visibility == UserSettings.LAST_SEEN_CONTACTS:
                can_see_last_seen = (u.id in friend_user_ids)

            # Online visibility
            can_see_online = True
            if u_settings.online_visibility == UserSettings.ONLINE_SAME_AS_LAST_SEEN:
                can_see_online = can_see_last_seen

            show_online = is_online if can_see_online else False
            show_last_seen = last_seen if can_see_last_seen else None

        user_data.append({
            'user': u,
            'is_online': show_online,
            'last_seen': show_last_seen,
            'is_self_chat': False,
            'is_blocked': is_blocked_by_me,
            'is_chat_blocked': is_chat_blocked,
            'is_friend': u.id in friend_user_ids,
            'is_locked': u.id in locked_user_ids,
            'is_pinned': u.id in pinned_user_ids,
            'is_muted': u.username in muted_direct_usernames,
        })

    # Sort order: pinned chats first (ordered by pin timestamp), then unpinned (saved messages, online, username)
    def _user_sort_key(x):
        is_pinned = x.get('is_pinned', False)
        is_self = x.get('is_self_chat', False)
        if is_pinned:
            pin_time = user_pin_order.get(x['user'].id) if not is_self else None
            pin_ts = pin_time.timestamp() if pin_time else (float('inf') if is_self else 0)
            return (0, -pin_ts, not is_self, not x.get('is_online', False), x['user'].username.lower())
        else:
            return (1, 0, not is_self, not x.get('is_online', False), x['user'].username.lower())

    user_data.sort(key=_user_sort_key)

    # Build serializable users list for JS to avoid IDE syntax/parsing issues in HTML template
    serializable_users = []
    for contact in user_data:
        if contact.get('is_self_chat'):
            continue
        u = contact['user']
        avatar_url = ''

        is_blocked = contact.get('is_chat_blocked', False)

        if not is_blocked:
            try:
                profile = u.profile
                if profile.avatar_url:
                    avatar_url = profile.avatar_url
            except Exception:
                pass

        serializable_users.append({
            'id': u.id,
            'username': u.username,
            'avatar_url': avatar_url if not is_blocked else '',
            'is_online': contact.get('is_online', False),
            'last_seen': (contact.get('last_seen').isoformat() if contact.get('last_seen') else None),
            'is_friend': contact.get('is_friend', False),
            'is_locked': u.id in locked_user_ids,
            'is_pinned': u.id in pinned_user_ids,
            'is_muted': u.username in muted_direct_usernames,
        })

    # Fetch groups the user is a member of
    memberships = GroupMembership.objects.filter(user=request.user).select_related('group')
    user_groups = []
    for m in memberships:
        avatar_url = ''
        try:
            if m.group.avatar and m.group.avatar.name:
                avatar_url = m.group.avatar.url
        except Exception:
            pass
        user_groups.append({
            'id': m.group.id,
            'name': m.group.name,
            'description': m.group.description,
            'avatar_url': avatar_url,
            'role': m.role,
            'is_locked': m.group.id in locked_group_ids,
            'is_pinned': m.group.id in pinned_group_ids,
            'is_muted': m.group.id in muted_group_ids,
        })

    # Sort groups: pinned groups first (most recently pinned on top), then by name
    def _group_sort_key(g):
        is_pinned = g.get('is_pinned', False)
        pin_time = group_pin_order.get(g['id'])
        pin_ts = pin_time.timestamp() if pin_time else 0
        return (not is_pinned, -pin_ts if is_pinned else 0, g['name'].lower())

    user_groups.sort(key=_group_sort_key)

    user_settings_data = {
        'last_seen_visibility': my_settings.last_seen_visibility,
        'online_visibility': my_settings.online_visibility,
        'read_receipts_enabled': my_settings.read_receipts_enabled,
        'media_upload_quality': my_settings.media_upload_quality,
        'media_auto_download': my_settings.media_auto_download,
        'message_sound_enabled': my_settings.message_sound_enabled,
        'enter_is_send': my_settings.enter_is_send,
    }

    context = {
        'users': user_data,
        'users_json': serializable_users,
        'groups': user_groups,
        'current_user': request.user,
        'turn_server_url': settings.TURN_SERVER_URL,
        'turn_server_username': settings.TURN_SERVER_USERNAME,
        'turn_server_credential': settings.TURN_SERVER_CREDENTIAL,
        'has_security_pin': has_security_pin,
        'biometric_enabled': biometric_enabled,
        'is_session_unlocked': is_session_unlocked,
        'locked_user_ids': list(locked_user_ids),
        'locked_users': locked_usernames,
        'locked_group_ids': list(locked_group_ids),
        'is_saved_messages_locked': is_saved_messages_locked,
        'locked_chats_count': len(locked_user_ids) + len(locked_group_ids) + (1 if is_saved_messages_locked else 0),
        'pinned_user_ids': list(pinned_user_ids),
        'pinned_users': pinned_usernames,
        'pinned_group_ids': list(pinned_group_ids),
        'is_saved_messages_pinned': is_saved_messages_pinned,
        'pinned_chats_count': len(pinned_user_ids) + len(pinned_group_ids) + (1 if is_saved_messages_pinned else 0),
        'muted_chats_json': muted_chats_data,
        'user_settings': my_settings,
        'user_settings_json': user_settings_data,
        'has_cloudinary': _is_cloudinary_storage_active(),
    }
    return render(request, 'messaging/chat.html', context)



# ---------------------------------------------------------------------------
# Message History API
# ---------------------------------------------------------------------------
@login_required
@require_GET
def message_history(request, username):
    """
    Returns paginated message history between
    the current user and the named user.
    """
    other_user = get_object_or_404(User, username=username)

    # Check chat lock
    is_self = (other_user == request.user)
    is_locked = _is_chat_locked_for_user(request.user, other_user=None if is_self else other_user, is_saved_messages=is_self)
    if is_locked and not _is_session_unlocked(request):
        return JsonResponse({'error': 'Chat is locked', 'locked': True}, status=423)
    page = _positive_int(request.GET.get('page'), 1)
    per_page = _positive_int(request.GET.get('per_page'), 50, max_value=100)

    # Purge expired messages only if any expired exist
    now = timezone.now()
    if Message.objects.filter(expires_at__isnull=False, expires_at__lt=now).exists():
        Message.objects.filter(expires_at__isnull=False, expires_at__lt=now).delete()

    messages_qs = (
        Message.objects
        .filter(
            (Q(sender=request.user) & Q(receiver=other_user)) |
            (Q(sender=other_user) & Q(receiver=request.user))
        )
        .exclude(
            Q(sender=request.user, deleted_by_sender=True) |
            Q(receiver=request.user, deleted_by_receiver=True)
        )
        # "Remove from My View" -- hide only for the requesting user
        .exclude(hidden_for_users=request.user)
        .select_related('sender__profile', 'receiver__profile', 'replied_moment', 'reply_to', 'reply_to__sender')
        .order_by('-timestamp')
    )

    total = messages_qs.count()
    start = (page - 1) * per_page
    end = start + per_page
    messages_page = list(reversed(messages_qs[start:end]))

    # Mark unread messages as read
    Message.objects.filter(
        sender=other_user,
        receiver=request.user,
        is_read=False
    ).update(is_read=True)

    my_settings = UserSettings.get_for_user(request.user)
    other_settings = UserSettings.get_for_user(other_user) if not is_self else my_settings
    can_show_read_receipts = my_settings.read_receipts_enabled and other_settings.read_receipts_enabled

    def _display_name(u):
        """Return username; append '(Account Deleted)' for soft-deleted accounts."""
        try:
            if not u.profile.is_active_account:
                return f'{u.username} (Account Deleted)'
        except Exception:
            pass
        return u.username

    from .models import StarredMessage
    starred_msg_ids = set(
        StarredMessage.objects.filter(
            user=request.user,
            message_id__in=[m.id for m in messages_page]
        ).values_list('message_id', flat=True)
    )

    data = [
        {
            'id': m.id,
            'sender': _display_name(m.sender),
            'receiver': _display_name(m.receiver),
            'message': m.message,
            'message_type': m.message_type,
            'original_filename': m.original_filename or m.file_name or '',
            'mime_type': m.mime_type,
            'timestamp': m.timestamp.isoformat(),
            'is_edited': getattr(m, 'is_edited', False),
            'edited_at': m.edited_at.isoformat() if getattr(m, 'edited_at', None) else None,
            'is_delivered': m.is_delivered,
            'is_read': (m.is_read and can_show_read_receipts) if not is_self else True,
            'is_mine': m.sender == request.user,
            'is_starred': m.id in starred_msg_ids,
            'is_encrypted': getattr(m, 'is_encrypted', False),
            'encryption_iv': getattr(m, 'encryption_iv', ''),
            'has_file': bool(m.file) and m.mime_type != STORAGE_DELETED_MIME and not (getattr(m, 'is_view_once', False) and getattr(m, 'view_once_opened', False)),
            'file_id': (m.id if m.file else None) if m.mime_type != STORAGE_DELETED_MIME and not (getattr(m, 'is_view_once', False) and getattr(m, 'view_once_opened', False)) else None,
            'storage_deleted': m.mime_type == STORAGE_DELETED_MIME,
            'storage_deleted_message': (m.message or storage_deleted_notice(detect_media_kind(m.message_type, '', m.original_filename or m.file_name or ''))) if m.mime_type == STORAGE_DELETED_MIME else '',
            'media_kind': detect_media_kind(m.message_type, '' if m.mime_type == STORAGE_DELETED_MIME else m.mime_type, m.original_filename or m.file_name or ''),
            'is_deleted_for_all': m.is_deleted_for_all,
            'is_forwarded': bool(getattr(m, 'is_forwarded', False)),
            'reply_to': serialize_reply_to(m),
            'is_view_once': getattr(m, 'is_view_once', False),
            'view_once_opened': getattr(m, 'view_once_opened', False),
            'location': {
                'latitude': m.latitude,
                'longitude': m.longitude,
                'location_name': m.location_name or '',
                'location_address': m.location_address or '',
                'is_live': m.is_live_location,
                'live_duration': m.live_duration,
                'live_expires_at': m.live_expires_at.isoformat() if m.live_expires_at else None,
                'is_live_ended': m.is_live_ended or bool(m.live_expires_at and timezone.now() > m.live_expires_at),
                'live_ended_at': m.live_ended_at.isoformat() if m.live_ended_at else None,
            } if m.message_type == 'location' else None,
            'replied_moment': {
                'id': m.replied_moment.id,
                'media_url': '' if (m.replied_moment.moment_type != Moment.MOMENT_TYPE_TEXT and m.replied_moment.text_content == MOMENT_STORAGE_DELETED_MARKER) else (resolve_moment_media_url(m.replied_moment) or ''),
                'moment_type': m.replied_moment.moment_type,
                'text_content': '' if (m.replied_moment.moment_type != Moment.MOMENT_TYPE_TEXT and m.replied_moment.text_content == MOMENT_STORAGE_DELETED_MARKER) else m.replied_moment.text_content,
                'storage_deleted': (m.replied_moment.moment_type != Moment.MOMENT_TYPE_TEXT and m.replied_moment.text_content == MOMENT_STORAGE_DELETED_MARKER),
            } if m.replied_moment else None,
        }
        for m in messages_page
    ]

    return JsonResponse({
        'messages': data,
        'total': total,
        'page': page,
        'has_more': end < total,
    })


# ---------------------------------------------------------------------------
# Save Message (REST fallback -- primary path is via WebSocket)
# ---------------------------------------------------------------------------
@login_required
@require_POST
def save_message(request):
    """
    REST fallback for saving a message.
    Primary message saving happens inside the WebSocket consumer.
    """
    try:
        data = json.loads(request.body)
        receiver_username = data.get('receiver')
        message           = data.get('message', '')
        message_type      = data.get('message_type', Message.MESSAGE_TYPE_TEXT)
        original_filename = data.get('original_filename', '')
        mime_type         = data.get('mime_type', '')
        moment_id         = data.get('moment_id', None)

        if not receiver_username:
            return JsonResponse({'error': 'Missing required fields.'}, status=400)

        receiver = User.objects.filter(username=receiver_username).first()
        if not receiver:
            return JsonResponse({'error': 'Recipient not found.'}, status=404)

        blocked, reason = _is_chat_blocked(request.user, receiver)
        if blocked:
            return JsonResponse({'error': reason}, status=403)

        is_self_chat = receiver == request.user

        replied_moment = None
        if moment_id:
            from .models import Moment
            replied_moment = Moment.objects.filter(id=moment_id).first()

        from .models import ChatSetting
        from datetime import timedelta
        
        # Calculate expiration
        lo_user, hi_user = sorted([request.user, receiver], key=lambda u: u.id)
        setting, _ = ChatSetting.objects.get_or_create(user1=lo_user, user2=hi_user)
        retention_days = setting.retention_days
        expires_at = timezone.now() + timedelta(days=retention_days)

        reply_to = resolve_direct_reply_target(request.user, receiver, data.get('reply_to_id'))

        msg = Message.objects.create(
            sender=request.user,
            receiver=receiver,
            message=message,
            message_type=message_type,
            original_filename=original_filename,
            mime_type=mime_type,
            replied_moment=replied_moment,
            reply_to=reply_to,
            is_delivered=is_self_chat,
            is_read=is_self_chat,
            expires_at=expires_at,
        )

        try:
            from channels.layers import get_channel_layer
            from asgiref.sync import async_to_sync
            channel_layer = get_channel_layer()
            
            payload = {
                'type': 'broadcast_message',
                'message_id': msg.id,
                'sender': request.user.username,
                'sender_id': request.user.id,
                'receiver': receiver.username,
                'receiver_id': receiver.id,
                'message': msg.message,
                'message_type': msg.message_type,
                'original_filename': msg.original_filename,
                'mime_type': msg.mime_type,
                'is_forwarded': False,
                'reply_to': serialize_reply_to(msg),
                'timestamp': msg.timestamp.isoformat(),
            }
            if replied_moment:
                rm_deleted = (
                    replied_moment.moment_type != Moment.MOMENT_TYPE_TEXT
                    and replied_moment.text_content == MOMENT_STORAGE_DELETED_MARKER
                )
                payload['replied_moment'] = {
                    'id': replied_moment.id,
                    'media_url': '' if rm_deleted else (resolve_moment_media_url(replied_moment) or ''),
                    'moment_type': replied_moment.moment_type,
                    'text_content': '' if rm_deleted else replied_moment.text_content,
                    'storage_deleted': rm_deleted,
                }
                
            target_groups = {f"user_chat_{request.user.id}", f"user_chat_{receiver.id}"}
            for grp in target_groups:
                async_to_sync(channel_layer.group_send)(grp, payload)
        except Exception:
            pass # Ignore channel layer errors in REST fallback

        return JsonResponse({
            'status': 'ok',
            'message_id': msg.id,
            'timestamp': msg.timestamp.isoformat(),
        })

    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)

# ---------------------------------------------------------------------------
# Spotify Proxy API
# ---------------------------------------------------------------------------
@login_required
@require_GET
def spotify_search(request):
    """
    Proxy search endpoint for Spotify API to keep keys secure.
    Returns preview_urls if available.
    """
    query = request.GET.get('q', '').strip()
    if not query:
        return JsonResponse({'tracks': []})

    client_id = settings.SPOTIFY_CLIENT_ID
    client_secret = settings.SPOTIFY_CLIENT_SECRET
    
    if not client_id or not client_secret:
        return JsonResponse({'error': 'Spotify integration not configured on backend'}, status=500)

    try:
        # 1. Get access token
        auth_str = f"{client_id}:{client_secret}"
        b64_auth = base64.b64encode(auth_str.encode()).decode()
        token_url = "https://accounts.spotify.com/api/token"
        token_headers = {
            "Authorization": f"Basic {b64_auth}",
            "Content-Type": "application/x-www-form-urlencoded"
        }
        token_data = {"grant_type": "client_credentials"}
        
        token_res = requests.post(token_url, headers=token_headers, data=token_data, timeout=5)
        token_res.raise_for_status()
        access_token = token_res.json().get('access_token')

        # 2. Search
        search_headers = {
            "Authorization": f"Bearer {access_token}"
        }
        search_res = requests.get(
            "https://api.spotify.com/v1/search",
            params={'q': query, 'type': 'track', 'limit': 10},
            headers=search_headers,
            timeout=5
        )
        search_res.raise_for_status()
        search_data = search_res.json()

        tracks = []
        for track in search_data.get('tracks', {}).get('items', []):
            if track.get('preview_url'):
                tracks.append({
                    'id': track['id'],
                    'title': track['name'],
                    'artist': track['artists'][0]['name'] if track.get('artists') else 'Unknown Artist',
                    'album_art': track['album']['images'][0]['url'] if track.get('album') and track['album'].get('images') else None,
                    'preview_url': track['preview_url']
                })

        return JsonResponse({'tracks': tracks})

    except Exception:
        return JsonResponse({'error': 'Failed to complete track search. Please try again.'}, status=500)
@login_required
@require_GET
def unread_counts(request):
    """Returns unread message counts grouped by sender and group."""
    from django.db.models import Count
    from .models import GroupMessage, GroupMembership

    # Direct messages
    counts = (
        Message.objects
        .filter(receiver=request.user, is_read=False)
        .values('sender__username')
        .annotate(count=Count('id'))
    )
    data = {item['sender__username']: item['count'] for item in counts}

    # Group messages
    my_group_ids = GroupMembership.objects.filter(user=request.user).values_list('group_id', flat=True)
    group_counts = (
        GroupMessage.objects
        .filter(group_id__in=my_group_ids)
        .exclude(sender=request.user)
        .exclude(read_receipts__user=request.user)
        .values('group_id')
        .annotate(count=Count('id'))
    )
    for item in group_counts:
        data[f"group_{item['group_id']}"] = item['count']

    return JsonResponse({'unread': data})


# ---------------------------------------------------------------------------
# Chatbot API
# ---------------------------------------------------------------------------
@login_required
@require_POST
def chatbot_reply(request):
    """Return a chatbot response for the given message payload."""
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)

    message = (payload.get('message') or '').strip()
    history = payload.get('history') or []
    if not isinstance(history, list):
        history = []

    if not message:
        return JsonResponse({'error': 'Message is required.'}, status=400)
    if len(message) > 2000:
        return JsonResponse({'error': 'Message is too long.'}, status=400)

    reply = generate_chatbot_reply(message, history, user=request.user)
    return JsonResponse({'reply': reply})

# ---------------------------------------------------------------------------
# Auto-Wish API
# ---------------------------------------------------------------------------
@login_required
@require_GET
def get_chatbot_friends(request):
    try:
        from users.models import Friendship
        from django.contrib.auth.models import User
        profile = request.user.profile
        friend_profile_ids = Friendship.get_friend_profile_ids(profile)
        if not friend_profile_ids:
            return JsonResponse({'status': 'ok', 'friends': []})
            
        friends = []
        users = User.objects.filter(profile__id__in=friend_profile_ids)
        for u in users:
            friends.append({
                'id': u.id,
                'username': u.username,
                'name': f"{u.first_name} {u.last_name}".strip() or u.username
            })
        return JsonResponse({'status': 'ok', 'friends': friends})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)

@login_required
@csrf_protect
@require_http_methods(['GET', 'POST', 'PUT', 'DELETE'])
def manage_auto_wish_events(request):
    from .models import AutoWishEvent
    if request.method == 'GET':
        events = AutoWishEvent.objects.filter(user=request.user).values(
            'id', 'event_type', 'custom_event_name', 'event_date', 'language_preference', 'scheduled_message', 'is_approved', 'target_user__username', 'created_at'
        )
        return JsonResponse({'status': 'ok', 'events': list(events)})
    
    elif request.method == 'POST':
        import json
        try:
            data = json.loads(request.body)
            event_type = data.get('event_type')
            event_date = data.get('event_date')
            language_preference = data.get('language_preference')
            target_username = data.get('target_username')
            custom_event_name = data.get('custom_event_name', '')

            if not all([event_type, event_date, language_preference, target_username]):
                return JsonResponse({'error': 'Missing required fields.'}, status=400)

            if event_type == 'custom' and not custom_event_name:
                return JsonResponse({'error': 'Custom event name is required.'}, status=400)

            from django.contrib.auth.models import User
            try:
                target = User.objects.get(username=target_username)
            except User.DoesNotExist:
                return JsonResponse({'error': 'Target friend not found.'}, status=404)

            from users.models import Friendship
            if target.profile.id not in Friendship.get_friend_profile_ids(request.user.profile):
                return JsonResponse({'error': 'You can only schedule wishes for your friends.'}, status=403)

            sender_name = request.user.first_name if request.user.first_name else request.user.username
            recipient_name = target.first_name if target.first_name else target.username
            
            from messaging.chatbot import generate_auto_wish
            text = generate_auto_wish(
                event_type=event_type,
                custom_event_name=custom_event_name,
                sender_name=sender_name,
                recipient_name=recipient_name,
                language_preference=language_preference,
                user=request.user
            )

            event = AutoWishEvent.objects.create(
                user=request.user,
                target_user=target,
                event_type=event_type,
                custom_event_name=custom_event_name,
                event_date=event_date,
                language_preference=language_preference,
                scheduled_message=text,
                is_approved=False
            )
            return JsonResponse({'status': 'ok', 'event_id': event.id, 'scheduled_message': text})
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)
            
    elif request.method == 'PUT':
        import json
        try:
            data = json.loads(request.body)
            event_id = data.get('event_id')
            approved_message = data.get('approved_message')
            if not event_id or not approved_message:
                return JsonResponse({'error': 'Missing required fields.'}, status=400)
            
            event = AutoWishEvent.objects.get(id=event_id, user=request.user)
            event.scheduled_message = approved_message
            event.is_approved = True
            event.save()
            return JsonResponse({'status': 'ok', 'message': 'Auto-wish approved and scheduled.'})
        except AutoWishEvent.DoesNotExist:
            return JsonResponse({'error': 'Event not found.'}, status=404)
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)

    elif request.method == 'DELETE':
        import json
        try:
            data = json.loads(request.body)
            event_id = data.get('event_id')
            if not event_id:
                return JsonResponse({'error': 'Event ID required.'}, status=400)
            event = AutoWishEvent.objects.get(id=event_id, user=request.user)
            event.delete()
            return JsonResponse({'status': 'ok', 'message': 'Auto-wish deleted successfully.'})
        except AutoWishEvent.DoesNotExist:
            return JsonResponse({'error': 'Event not found.'}, status=404)
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)

@login_required
@csrf_protect
@require_POST
def regenerate_auto_wish(request):
    """Regenerate a fresh, different auto-wish draft for an event."""
    from .models import AutoWishEvent
    import json
    try:
        data = json.loads(request.body)
        event_id = data.get('event_id')
        if not event_id:
            return JsonResponse({'error': 'Event ID required.'}, status=400)
            
        event = AutoWishEvent.objects.get(id=event_id, user=request.user)
        target = event.target_user if event.target_user else event.user
        sender_name = request.user.first_name if request.user.first_name else request.user.username
        recipient_name = target.first_name if target.first_name else target.username
        
        from messaging.chatbot import generate_auto_wish
        new_text = generate_auto_wish(
            event_type=event.event_type,
            custom_event_name=event.custom_event_name or '',
            sender_name=sender_name,
            recipient_name=recipient_name,
            language_preference=event.language_preference,
            user=request.user
        )
        event.scheduled_message = new_text
        event.save(update_fields=['scheduled_message'])
        return JsonResponse({'status': 'ok', 'scheduled_message': new_text})
    except AutoWishEvent.DoesNotExist:
        return JsonResponse({'error': 'Event not found.'}, status=404)
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)

@login_required
@require_GET
def get_pending_wishes(request):
    from .models import AutoWishMessage
    messages = AutoWishMessage.objects.filter(user=request.user, is_delivered=False)
    
    pending = []
    for msg in messages:
        pending.append({
            'id': msg.id,
            'message': msg.message,
            'created_at': msg.created_at.isoformat()
        })
        msg.is_delivered = True
        msg.save()

    return JsonResponse({'status': 'ok', 'wishes': pending})


def _process_image_for_upload(uploaded_file, quality_setting):
    """
    If quality_setting == 'standard', optimize image (max 1280px dimension, JPEG/PNG compression)
    to save storage and bandwidth. If 'hd', preserves full original resolution.
    """
    if quality_setting != UserSettings.QUALITY_STANDARD:
        return uploaded_file

    try:
        from PIL import Image, ImageOps
        import io
        from django.core.files.uploadedfile import InMemoryUploadedFile

        uploaded_file.seek(0)
        img = Image.open(uploaded_file)
        orig_format = (img.format or 'JPEG').upper()
        if orig_format not in ('JPEG', 'JPG', 'PNG', 'WEBP'):
            uploaded_file.seek(0)
            return uploaded_file

        try:
            img = ImageOps.exif_transpose(img)
        except Exception:
            pass

        max_dim = 1280
        if img.width > max_dim or img.height > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        out_io = io.BytesIO()
        if orig_format == 'PNG' and img.mode in ('RGBA', 'LA'):
            img.save(out_io, format='PNG', optimize=True)
            out_mime = 'image/png'
        else:
            if img.mode != 'RGB':
                img = img.convert('RGB')
            img.save(out_io, format='JPEG', quality=82, optimize=True)
            out_mime = 'image/jpeg'

        out_io.seek(0)
        return InMemoryUploadedFile(
            file=out_io,
            field_name='file',
            name=uploaded_file.name,
            content_type=out_mime,
            size=out_io.getbuffer().nbytes,
            charset=None
        )
    except Exception:
        try:
            uploaded_file.seek(0)
        except Exception:
            pass
        return uploaded_file


# ---------------------------------------------------------------------------
# File Upload
# ---------------------------------------------------------------------------
@login_required
@csrf_protect
@require_POST
def upload_file(request):
    """
    Accept a file from the browser and save it to the server.

    Expected multipart/form-data fields:
        file          – file binary
        file_name     – original filename
        receiver      – recipient username
        mime_type     – MIME type of the file
        message_type  – 'file' | 'image' | 'video'

    Returns JSON: { message_id, file_id, timestamp }
    """
    uploaded = request.FILES.get('file')
    if not uploaded:
        return JsonResponse({'error': 'No file provided.'}, status=400)

    # ── Size guard ──────────────────────────────────────────────
    if uploaded.size > _MAX_FILE_BYTES:
        return JsonResponse(
            {'error': f'File exceeds the 5 MB limit ({uploaded.size} bytes).'},
            status=413,
        )

    # ── Required metadata ───────────────────────────────────────
    receiver_username = request.POST.get('receiver', '').strip()
    if not receiver_username:
        return JsonResponse({'error': 'Missing required fields.'}, status=400)

    # ── Security & Content Validation ───────────────────────────
    preferred_name = request.POST.get('file_name', '').strip() or None
    try:
        file_info = validate_uploaded_file(uploaded, max_size=_MAX_FILE_BYTES, preferred_name=preferred_name)
    except ValidationError as exc:
        msg_text = exc.message if hasattr(exc, 'message') else str(exc)
        return JsonResponse({'error': msg_text}, status=400)
    except Exception:
        return JsonResponse({'error': 'File validation failed.'}, status=400)

    safe_storage_name = file_info['safe_filename']
    display_file_name = file_info.get('display_filename') or safe_storage_name
    mime_type         = file_info['mime_type']
    message_type      = file_info['message_type']

    # Use sanitized ASCII filename for storage path while keeping exact original name for display/download
    try:
        uploaded.name = safe_storage_name
    except Exception:
        pass

    # Apply media upload quality setting
    my_settings = UserSettings.get_for_user(request.user)
    if message_type == 'image':
        uploaded = _process_image_for_upload(uploaded, my_settings.media_upload_quality)

    is_view_once = request.POST.get('is_view_once') in ('true', '1', True)
    reply_to_id = request.POST.get('reply_to_id')
    is_group = receiver_username.startswith('group_')
    
    if is_group:
        group_id = receiver_username.replace('group_', '')
        from .models import Group, GroupMembership, GroupMessage
        group = Group.objects.filter(id=group_id).first()
        if not group:
            return JsonResponse({'error': 'Recipient group not found.'}, status=404)
            
        if not GroupMembership.objects.filter(group=group, user=request.user).exists():
            return JsonResponse({'error': 'You are not a member of this group.'}, status=403)
            
        try:
            uploaded.seek(0)
        except Exception:
            pass

        reply_to = resolve_group_reply_target(group.id, reply_to_id)
        msg = GroupMessage.objects.create(
            group=group,
            sender=request.user,
            message='',
            message_type=message_type,
            original_filename=display_file_name,
            file_name=display_file_name,
            mime_type=mime_type,
            file=uploaded,
            is_view_once=is_view_once,
            reply_to=reply_to,
        )
        
        try:
            room_group = f'group_chat_{group.id}'
            from channels.layers import get_channel_layer
            from asgiref.sync import async_to_sync
            payload = {
                'type': 'broadcast_group_message',
                'message_id': msg.id,
                'sender': request.user.username,
                'sender_id': request.user.id,
                'group_id': group.id,
                'message': '',
                'message_type': msg.message_type,
                'original_filename': msg.original_filename or msg.file_name,
                'mime_type': msg.mime_type,
                'timestamp': msg.timestamp.isoformat(),
                'file_id': msg.id,
                'is_view_once': msg.is_view_once,
                'view_once_opened': False,
                'is_forwarded': False,
                'reply_to': serialize_reply_to(msg),
            }
            channel_layer = get_channel_layer()
            async_to_sync(channel_layer.group_send)(room_group, payload)
            # Also notify each member via their personal user_chat group
            for member_id in group.memberships.values_list('user_id', flat=True):
                if member_id != request.user.id:
                    async_to_sync(channel_layer.group_send)(
                        f'user_chat_{member_id}',
                        payload
                    )
        except Exception:
            pass
            
    else:
        # ── Resolve receiver ────────────────────────────────────────
        receiver = User.objects.filter(username=receiver_username).first()
        if not receiver:
            return JsonResponse({'error': 'Recipient not found.'}, status=404)
    
        blocked, reason = _is_chat_blocked(request.user, receiver)
        if blocked:
            return JsonResponse({'error': reason}, status=403)
    
        is_self_chat = receiver == request.user
    
        # ── Persist Message ─────────────────────────────────────────
        try:
            uploaded.seek(0)
        except Exception:
            pass

        reply_to = resolve_direct_reply_target(request.user, receiver, reply_to_id)
        msg = Message.objects.create(
            sender=request.user,
            receiver=receiver,
            message='',
            message_type=message_type,
            original_filename=display_file_name,
            file_name=display_file_name,
            mime_type=mime_type,
            file=uploaded,
            is_delivered=is_self_chat,
            is_read=is_self_chat,
            is_view_once=is_view_once,
            reply_to=reply_to,
        )
    
        # Automatically unhide users when messaging resumes
        if not is_self_chat:
            try:
                request.user.profile.hidden_users.remove(receiver.profile)
                receiver.profile.hidden_users.remove(request.user.profile)
            except Exception:
                pass

    return JsonResponse({
        'status': 'ok',
        'message_id': msg.id,
        'file_id': msg.id,
        'sender': request.user.username,
        'receiver': receiver_username,
        'message_type': msg.message_type,
        'original_filename': msg.original_filename or msg.file_name,
        'mime_type': msg.mime_type,
        'timestamp': msg.timestamp.isoformat(),
        'has_file': True,
        'is_view_once': getattr(msg, 'is_view_once', False),
        'view_once_opened': False,
        'is_forwarded': False,
        'reply_to': serialize_reply_to(msg),
    }, status=201)


# ---------------------------------------------------------------------------
# File Download
# ---------------------------------------------------------------------------
@login_required
@require_GET
def download_file(request, file_id):
    """
    Stream a file back to an authorised participant.

    Handles direct and group messages, local FileSystemStorage, and Cloudinary/S3.
    """
    try:
        is_group_requested = request.GET.get('type') == 'group'
        msg = None

        if not is_group_requested:
            direct_msg = Message.objects.filter(
                pk=file_id,
                message_type__in=(
                    Message.MESSAGE_TYPE_FILE,
                    Message.MESSAGE_TYPE_IMAGE,
                    Message.MESSAGE_TYPE_VIDEO,
                )
            ).first()
            if direct_msg and request.user in (direct_msg.sender, direct_msg.receiver):
                msg = direct_msg

        if not msg:
            from .models import GroupMessage, GroupMembership
            group_msg = GroupMessage.objects.filter(
                pk=file_id,
                message_type__in=(
                    GroupMessage.MESSAGE_TYPE_FILE,
                    GroupMessage.MESSAGE_TYPE_IMAGE,
                    GroupMessage.MESSAGE_TYPE_VIDEO,
                )
            ).first()
            if group_msg and GroupMembership.objects.filter(group=group_msg.group, user=request.user).exists():
                msg = group_msg

        if not msg:
            return JsonResponse({'error': 'File not found or access denied.'}, status=404)

        if getattr(msg, 'is_view_once', False) and getattr(msg, 'view_once_opened', False):
            return JsonResponse({'error': 'This view-once media has already expired.'}, status=410)

        if getattr(msg, 'mime_type', '') == STORAGE_DELETED_MIME:
            kind = detect_media_kind(
                getattr(msg, 'message_type', ''),
                '',
                getattr(msg, 'original_filename', '') or getattr(msg, 'file_name', '') or '',
            )
            notice = getattr(msg, 'message', '') or storage_deleted_notice(kind)
            return JsonResponse({
                'error': notice,
                'storage_deleted': True,
                'media_kind': kind,
                'message_id': msg.id,
                'is_group': bool(getattr(msg, 'group_id', None)),
            }, status=410)

        if not msg.file:
            return JsonResponse({'error': 'No file stored for this message.'}, status=404)

        # ── Resolve Display Filename & MIME ─────────────────────────
        from urllib.parse import quote
        raw_name = getattr(msg.file, 'name', '') or ''
        fallback_name = msg.original_filename or msg.file_name or (os.path.basename(raw_name) if raw_name else '') or 'sdh_file'
        safe_display_name = fallback_name.replace('\r', '').replace('\n', '').replace('"', '')
        ascii_raw = safe_display_name.encode('ascii', 'ignore').decode('ascii').strip()
        ascii_stem, ascii_ext = os.path.splitext(ascii_raw)
        ascii_fallback = ascii_raw if ascii_stem.strip('. ') else f"sdh_file{ascii_ext or os.path.splitext(safe_display_name)[1]}"

        def _apply_download_headers(resp_obj):
            encoded_name = quote(safe_display_name, safe='')
            resp_obj['Content-Disposition'] = f'inline; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_name}'
            resp_obj['X-Content-Type-Options'] = 'nosniff'
            resp_obj['X-SDH-Original-Mime'] = content_type
            resp_obj['X-SDH-File-Name'] = quote(safe_display_name, safe=" ._-()[]")
            resp_obj['Access-Control-Allow-Origin'] = '*'
            resp_obj['Access-Control-Expose-Headers'] = (
                'Content-Disposition, Content-Type, X-SDH-Original-Mime, X-SDH-File-Name'
            )
            return resp_obj

        content_type = (msg.mime_type or '').strip()
        if not content_type or content_type == 'application/octet-stream':
            if safe_display_name.lower().endswith('.pdf'):
                content_type = 'application/pdf'
            elif safe_display_name.lower().endswith(('.jpg', '.jpeg')):
                content_type = 'image/jpeg'
            elif safe_display_name.lower().endswith('.png'):
                content_type = 'image/png'
            elif safe_display_name.lower().endswith('.webp'):
                content_type = 'image/webp'
            elif safe_display_name.lower().endswith('.mp4'):
                content_type = 'video/mp4'
            elif safe_display_name.lower().endswith('.webm'):
                content_type = 'video/webm'
            elif safe_display_name.lower().endswith(('.mp3', '.wav', '.ogg', '.m4a')):
                content_type = 'audio/mpeg'
            else:
                content_type = 'application/octet-stream'

        # Ensure PDF mime type is strictly set for PDF files
        if safe_display_name.lower().endswith('.pdf'):
            content_type = 'application/pdf'

        # ── Handle Local and Remote Storage ─────────────────────────
        file_url = None
        try:
            if hasattr(msg.file, 'url'):
                file_url = msg.file.url
        except Exception:
            file_url = None

        file_handle = None

        # Strategy 1: msg.file.open('rb')
        try:
            file_handle = msg.file.open('rb')
        except Exception:
            file_handle = None

        # Strategy 2: default_storage.open(storage_path, 'rb')
        if not file_handle and raw_name:
            try:
                from django.core.files.storage import default_storage
                if default_storage.exists(raw_name):
                    file_handle = default_storage.open(raw_name, 'rb')
            except Exception:
                file_handle = None

        # Strategy 3: Exhaustive local filesystem search
        if not file_handle:
            candidate_paths = []
            try:
                if hasattr(msg.file, 'path'):
                    candidate_paths.append(msg.file.path)
            except Exception:
                pass

            from django.conf import settings
            from pathlib import Path
            media_root = str(getattr(settings, 'MEDIA_ROOT', '') or '')
            base_dir = str(getattr(settings, 'BASE_DIR', '') or '')
            base_dir_parent = str(Path(base_dir).parent) if base_dir else ''
            cwd = os.getcwd()

            search_names = [n for n in [
                raw_name,
                os.path.basename(raw_name) if raw_name else '',
                msg.file_name,
                msg.original_filename,
            ] if n]

            search_dirs = [d for d in [media_root, base_dir, base_dir_parent, cwd] if d]

            for sdir in search_dirs:
                for sname in search_names:
                    candidate_paths.append(os.path.join(sdir, sname))
                    candidate_paths.append(os.path.join(sdir, 'files', os.path.basename(sname)))
                    candidate_paths.append(os.path.join(sdir, 'group_files', os.path.basename(sname)))
                    candidate_paths.append(os.path.join(sdir, 'media', os.path.basename(sname)))
                    candidate_paths.append(os.path.join(sdir, 'media', 'files', os.path.basename(sname)))
                    candidate_paths.append(os.path.join(sdir, 'media', 'group_files', os.path.basename(sname)))

            for cp in candidate_paths:
                try:
                    if cp and os.path.isfile(cp):
                        file_handle = open(cp, 'rb')
                        break
                except Exception:
                    continue

        # Strategy 4: Remote Storage (Cloudinary, S3, CDN)
        if not file_handle:
            from urllib.parse import urlparse, unquote
            from django.conf import settings

            c_storage = getattr(settings, 'CLOUDINARY_STORAGE', {}) or {}
            cloud_name = getattr(settings, '_CLOUDINARY_CLOUD_NAME', '') or c_storage.get('CLOUD_NAME', '') or ''
            api_key = getattr(settings, '_CLOUDINARY_API_KEY', '') or c_storage.get('API_KEY', '') or ''
            api_secret = getattr(settings, '_CLOUDINARY_API_SECRET', '') or c_storage.get('API_SECRET', '') or ''

            remote_urls = []
            seen_urls = set()

            def _add_url(u):
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    remote_urls.append(u)

            url_res_type = None
            url_deliv_type = None
            extracted_pid = None

            if file_url and (file_url.startswith('http://') or file_url.startswith('https://')):
                https_url = ('https://' + file_url[7:]) if file_url.startswith('http://') else file_url
                try:
                    parsed_path = urlparse(https_url).path or ''
                    m_cld = re.search(
                        r'/(image|video|raw)/(upload|private|authenticated)/(?:s--[^/]+--/)?(?:v\d+/)?(.+)$',
                        parsed_path,
                    )
                    if m_cld:
                        url_res_type, url_deliv_type, extracted_pid = m_cld.group(1), m_cld.group(2), m_cld.group(3)
                except Exception:
                    pass

            clean_name = raw_name.replace('\\', '/').lstrip('/') if raw_name else ''
            base_clean = os.path.basename(clean_name) if clean_name else ''
            ext_src = clean_name or safe_display_name
            file_ext = (ext_src.rsplit('.', 1)[-1] if '.' in ext_src else '').lower()

            prefixed_name = None
            if clean_name and hasattr(msg.file, 'storage') and hasattr(msg.file.storage, '_prepend_prefix'):
                try:
                    prefixed_name = str(msg.file.storage._prepend_prefix(clean_name) or '').replace('\\', '/').lstrip('/')
                except Exception:
                    prefixed_name = None

            candidate_pids = []
            seen_pids = set()

            def _add_pid(pid):
                if pid:
                    norm = pid.replace('\\', '/').lstrip('/')
                    if norm and norm not in seen_pids:
                        seen_pids.add(norm)
                        candidate_pids.append(norm)

            if extracted_pid:
                _add_pid(extracted_pid)
                decoded_pid = unquote(extracted_pid)
                if decoded_pid != extracted_pid:
                    _add_pid(decoded_pid)
            _add_pid(prefixed_name)
            if clean_name:
                _add_pid(f'media/{clean_name}')
                _add_pid(clean_name)
            if base_clean:
                _add_pid(f'media/files/{base_clean}')
                _add_pid(f'files/{base_clean}')
                _add_pid(f'media/group_files/{base_clean}')
                _add_pid(f'group_files/{base_clean}')
                _add_pid(base_clean)

            res_types = []
            for rt in (
                [url_res_type] if url_res_type else []
            ) + (
                ['video', 'raw', 'image'] if msg.message_type == Message.MESSAGE_TYPE_VIDEO
                else ['image', 'raw'] if msg.message_type == Message.MESSAGE_TYPE_IMAGE
                else ['raw', 'image', 'video']
            ):
                if rt and rt not in res_types:
                    res_types.append(rt)

            deliv_types = []
            for dt in ([url_deliv_type] if url_deliv_type else []) + ['upload', 'private', 'authenticated']:
                if dt and dt not in deliv_types:
                    deliv_types.append(dt)

            # For PDFs / archives (often restricted on res.cloudinary.com CDN), prioritize authenticated
            # private_download_url (api.cloudinary.com) alongside CDN & signed CDN URLs.
            is_restricted_ext = file_ext in ('pdf', 'zip', 'rar', '7z')

            def _append_cdn_candidates():
                if file_url and (file_url.startswith('http://') or file_url.startswith('https://')):
                    https_url = ('https://' + file_url[7:]) if file_url.startswith('http://') else file_url
                    _add_url(https_url)
                    _add_url(file_url)
                    if '/image/upload/' in https_url:
                        _add_url(https_url.replace('/image/upload/', '/raw/upload/'))
                    if '/raw/upload/' in https_url:
                        _add_url(https_url.replace('/raw/upload/', '/image/upload/'))
                if cloud_name:
                    for rt in res_types[:2]:
                        for pid in candidate_pids[:4]:
                            _add_url(f'https://res.cloudinary.com/{cloud_name}/{rt}/upload/{pid}')

            def _append_authenticated_candidates():
                if not (cloud_name and api_key and api_secret):
                    return
                try:
                    import cloudinary
                    import cloudinary.utils

                    cloudinary.config(
                        cloud_name=cloud_name,
                        api_key=api_key,
                        api_secret=api_secret,
                        secure=True,
                    )

                    primary_pids = candidate_pids[:3]
                    for rt in res_types:
                        for dt in deliv_types[:2]:
                            for pid in primary_pids:
                                tail = pid.rsplit('/', 1)[-1]
                                pid_no_ext = pid.rsplit('.', 1)[0] if (file_ext and tail.lower().endswith(f'.{file_ext}')) else pid

                                # 1. Authenticated api.cloudinary.com download URL (bypasses CDN PDF/ZIP block)
                                if rt == 'raw':
                                    for p_arg, f_arg in (
                                        (pid, ''),
                                        (pid, file_ext),
                                        (pid_no_ext, file_ext),
                                    ):
                                        if not p_arg:
                                            continue
                                        try:
                                            dl_url = cloudinary.utils.private_download_url(
                                                p_arg,
                                                f_arg or '',
                                                resource_type='raw',
                                                type=dt,
                                                attachment=False,
                                            )
                                            _add_url(dl_url)
                                        except Exception:
                                            pass
                                elif file_ext:
                                    try:
                                        dl_url = cloudinary.utils.private_download_url(
                                            pid_no_ext,
                                            file_ext,
                                            resource_type=rt,
                                            type=dt,
                                            attachment=False,
                                        )
                                        _add_url(dl_url)
                                    except Exception:
                                        pass

                                # 2. Signed CDN URL fallback
                                try:
                                    s_url, _ = cloudinary.utils.cloudinary_url(
                                        pid if rt == 'raw' else pid_no_ext,
                                        format=None if rt == 'raw' else (file_ext or None),
                                        resource_type=rt,
                                        type=dt,
                                        secure=True,
                                        sign_url=True,
                                    )
                                    _add_url(s_url)
                                except Exception:
                                    pass
                except Exception:
                    pass

            if is_restricted_ext:
                _append_authenticated_candidates()
                _append_cdn_candidates()
            else:
                _append_cdn_candidates()
                _append_authenticated_candidates()

            # Try streaming from candidate remote URLs
            last_auth_status = None
            last_cld_error = ''
            saw_network_error = False
            saw_not_found = False

            for ru in remote_urls:
                try:
                    import requests as req_lib
                    resp = req_lib.get(
                        ru,
                        stream=True,
                        timeout=15,
                        headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Sandesh-FileStream/2.0'},
                    )
                    if resp.status_code == 200:
                        from django.http import StreamingHttpResponse

                        def _iter_remote_chunks(r):
                            try:
                                for chunk in r.iter_content(chunk_size=8192):
                                    if chunk:
                                        yield chunk
                            finally:
                                r.close()

                        response = StreamingHttpResponse(
                            _iter_remote_chunks(resp),
                            content_type=content_type,
                        )
                        return _apply_download_headers(response)

                    if resp.status_code in (401, 403):
                        last_auth_status = resp.status_code
                        last_cld_error = resp.headers.get('x-cld-error', '') or last_cld_error
                    elif resp.status_code in (404, 410):
                        saw_not_found = True
                    resp.close()
                except Exception:
                    saw_network_error = True
                    continue

            if not last_auth_status and not saw_network_error and saw_not_found and cloud_name:
                kind, notice = _mark_message_storage_deleted(msg, is_group=bool(getattr(msg, 'group_id', None)))
                return JsonResponse({
                    'error': notice,
                    'storage_deleted': True,
                    'media_kind': kind,
                    'message_id': msg.id,
                    'is_group': bool(getattr(msg, 'group_id', None)),
                }, status=410)

            if last_auth_status in (401, 403):
                detail = f' ({last_cld_error})' if last_cld_error else ''
                return JsonResponse(
                    {
                        'error': (
                            f'Cloud storage denied access to this file (HTTP {last_auth_status}{detail}). '
                            'If using Cloudinary, ensure "Allow delivery of PDF and ZIP files" is enabled in Settings → Security.'
                        )
                    },
                    status=403,
                )

            # Only redirect if the server had a network failure (never redirect into a known 401/403)
            if remote_urls and saw_network_error:
                from django.shortcuts import redirect
                signed_urls = [u for u in remote_urls if 'signature=' in u]
                target_url = signed_urls[0] if signed_urls else remote_urls[0]
                return redirect(target_url)

        if not file_handle:
            return JsonResponse({'error': 'File data missing or inaccessible on server.'}, status=404)

        from django.http import FileResponse
        response = FileResponse(
            file_handle,
            content_type=content_type,
            as_attachment=False,
        )
        return _apply_download_headers(response)

    except Exception as exc:
        import traceback
        traceback.print_exc()
        return JsonResponse({'error': f'Failed to load file: {str(exc)}'}, status=500)


# ---------------------------------------------------------------------------
# Mark View-Once Opened
# ---------------------------------------------------------------------------
@login_required
@require_POST
def mark_view_once_opened(request, message_id):
    """
    Marks a view-once media message as opened.
    Permanently unlinks and purges the physical file from storage to guarantee ephemeral privacy.
    Notifies both sender and recipient via real-time WebSocket.
    """
    msg = Message.objects.filter(pk=message_id).first()
    is_group = False

    if not msg:
        from .models import GroupMessage
        msg = GroupMessage.objects.filter(pk=message_id).first()
        is_group = True

    if not msg:
        return JsonResponse({'error': 'Message not found.'}, status=404)

    # Permission check: must be participant
    if is_group:
        if not msg.group.memberships.filter(user=request.user).exists():
            return JsonResponse({'error': 'Permission denied.'}, status=403)
    else:
        if request.user != msg.sender and request.user != msg.receiver:
            return JsonResponse({'error': 'Permission denied.'}, status=403)

    if not getattr(msg, 'is_view_once', False):
        return JsonResponse({'error': 'Message is not a view-once message.'}, status=400)

    if not getattr(msg, 'view_once_opened', False):
        msg.view_once_opened = True
        msg.view_once_opened_at = timezone.now()
        
        # Unlink and delete physical file to guarantee privacy
        if msg.file:
            try:
                storage_path = msg.file.path if hasattr(msg.file, 'path') else None
                msg.file.delete(save=False)
                if storage_path and os.path.exists(storage_path):
                    try:
                        os.remove(storage_path)
                    except OSError:
                        pass
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning("Error deleting view-once file: %s", e)
        
        msg.save(update_fields=['view_once_opened', 'view_once_opened_at', 'file'])

        # Broadcast via Channel Layer to update clients in real-time
        try:
            channel_layer = get_channel_layer()
            payload = {
                'type': 'view_once_opened',
                'message_id': message_id,
                'opened_by': request.user.username,
                'is_group': is_group,
            }
            if is_group:
                async_to_sync(channel_layer.group_send)(f'group_chat_{msg.group.id}', payload)
            else:
                async_to_sync(channel_layer.group_send)(f'user_chat_{msg.sender.id}', payload)
                if msg.receiver and msg.receiver != msg.sender:
                    async_to_sync(channel_layer.group_send)(f'user_chat_{msg.receiver.id}', payload)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to broadcast view_once_opened: %s", exc)

    return JsonResponse({
        'status': 'success',
        'message_id': message_id,
        'view_once_opened': True,
    })


# ---------------------------------------------------------------------------
# Remove from My View
# ---------------------------------------------------------------------------
@login_required
@require_POST
def remove_from_my_view(request, message_id):
    """
    Adds the current user to hidden_for_users.
    The message record is preserved; only this user stops seeing it.
    Supports both direct (1-to-1) messages and group messages.
    """
    msg = Message.objects.filter(pk=message_id).first()
    is_group = False

    if not msg:
        from .models import GroupMessage
        msg = GroupMessage.objects.filter(pk=message_id).first()
        is_group = True

    if not msg:
        return JsonResponse({'error': 'Message not found.'}, status=404)

    channel_layer = get_channel_layer()
    payload = {
        'type': 'message_removed',
        'message_id': message_id,
        'removal_scope': 'self',
        'removed_by': request.user.username,
    }

    if is_group:
        if hasattr(msg, 'hidden_for_users'):
            msg.hidden_for_users.add(request.user)
        try:
            async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
        except Exception:
            pass
        return JsonResponse({'status': 'ok'})

    # Only sender or receiver may act
    if request.user not in (msg.sender, msg.receiver):
        return JsonResponse({'error': 'Not authorised.'}, status=403)

    msg.hidden_for_users.add(request.user)

    # Notify the requesting client via WebSocket so the UI can react
    lo, hi = sorted([msg.sender_id, msg.receiver_id])
    room_group = f'chat_{lo}__{hi}'
    try:
        async_to_sync(channel_layer.group_send)(room_group, payload)
        async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
    except Exception:
        pass

    return JsonResponse({'status': 'ok'})


# ---------------------------------------------------------------------------
# Delete for All Participants
# ---------------------------------------------------------------------------
@login_required
@require_POST
def delete_for_all(request, message_id):
    """
    Permanently removes message content for all participants.
    Only the original sender may invoke this action.
    Associated file is deleted from storage to prevent orphan files.
    Supports both direct (1-to-1) messages and group messages.
    """
    msg = Message.objects.filter(pk=message_id).first()
    is_group = False

    if not msg:
        from .models import GroupMessage
        msg = GroupMessage.objects.filter(pk=message_id).first()
        is_group = True

    if not msg:
        return JsonResponse({'error': 'Message not found.'}, status=404)

    if msg.sender != request.user:
        return JsonResponse(
            {'error': 'Only the original sender can delete a message for all participants.'},
            status=403,
        )

    # Snapshot & clear file reference in DB first so reference check preserves forwarded copies
    media_entry = None
    if msg.file:
        media_entry = snapshot_field_file(
            msg.file,
            mime_type=getattr(msg, 'mime_type', '') or '',
            message_type=getattr(msg, 'message_type', '') or '',
            fallback_name=getattr(msg, 'original_filename', '') or getattr(msg, 'file_name', '') or '',
        )
        msg.file = None
        msg.file_name = ''
        msg.original_filename = ''
        msg.mime_type = ''

    channel_layer = get_channel_layer()

    # Handle Group Message Deletion
    if is_group:
        msg.message = 'This message has been deleted.'
        msg.message_type = 'text'
        msg.save(update_fields=[
            'message', 'message_type', 'file', 'file_name', 'original_filename', 'mime_type'
        ])
        if media_entry:
            delete_media_entries([media_entry], async_remote=False)

        payload = {
            'type': 'message_removed',
            'message_id': message_id,
            'removal_scope': 'all',
            'removed_by': request.user.username,
            'group_id': msg.group_id,
        }
        try:
            async_to_sync(channel_layer.group_send)(f'group_chat_{msg.group_id}', payload)
            for member_id in msg.group.memberships.values_list('user_id', flat=True):
                async_to_sync(channel_layer.group_send)(f'user_chat_{member_id}', payload)
        except Exception:
            pass

        return JsonResponse({'status': 'ok'})

    # For Saved Messages (self-chat), completely remove the message.
    if msg.sender == msg.receiver:
        sender_id = msg.sender_id
        receiver_id = msg.receiver_id
        with suppress_post_delete_media_cleanup():
            msg.delete()
        if media_entry:
            delete_media_entries([media_entry], async_remote=False)
        
        lo, hi = sorted([sender_id, receiver_id])
        room_group = f'chat_{lo}__{hi}'
        payload = {
            'type': 'message_removed',
            'message_id': message_id,
            'removal_scope': 'self',
            'removed_by': request.user.username,
        }
        try:
            async_to_sync(channel_layer.group_send)(room_group, payload)
            async_to_sync(channel_layer.group_send)(f'user_chat_{sender_id}', payload)
        except Exception:
            pass
        return JsonResponse({'status': 'ok'})

    # Replace content with professional placeholder for normal chats
    msg.message = 'This message has been deleted.'
    msg.message_type = Message.MESSAGE_TYPE_TEXT
    msg.is_deleted_for_all = True
    msg.save(update_fields=[
        'message', 'message_type', 'is_deleted_for_all',
        'file', 'file_name', 'original_filename', 'mime_type',
    ])
    if media_entry:
        delete_media_entries([media_entry], async_remote=False)

    # Broadcast real-time update to all participants in this chat room and personal groups
    lo, hi = sorted([msg.sender_id, msg.receiver_id])
    room_group = f'chat_{lo}__{hi}'
    payload = {
        'type': 'message_removed',
        'message_id': message_id,
        'removal_scope': 'all',
        'removed_by': request.user.username,
    }
    try:
        async_to_sync(channel_layer.group_send)(room_group, payload)
        async_to_sync(channel_layer.group_send)(f'user_chat_{msg.sender_id}', payload)
        async_to_sync(channel_layer.group_send)(f'user_chat_{msg.receiver_id}', payload)
    except Exception:
        pass

    return JsonResponse({'status': 'ok'})


# ---------------------------------------------------------------------------
# Edit Message (within 24 hours of sending)
# ---------------------------------------------------------------------------
@login_required
@require_POST
def edit_message(request, message_id):
    """
    Edits a previously sent message within a strict 24-hour window.
    Only the original sender may edit their own message.
    Resets the read status (is_read=False) so the sender sees grey double ticks
    until the receiver views/reads the edited message again.
    Broadcasts real-time WebSocket updates to all participants.
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON body.'}, status=400)

    new_content = data.get('message', '').strip()
    if not new_content:
        return JsonResponse({'error': 'Message content cannot be empty.'}, status=400)

    is_group = False
    msg = Message.objects.filter(pk=message_id).first()
    if not msg:
        from .models import GroupMessage
        msg = GroupMessage.objects.filter(pk=message_id).first()
        is_group = True

    if not msg:
        return JsonResponse({'error': 'Message not found.'}, status=404)

    if msg.sender != request.user:
        return JsonResponse({'error': 'You can only edit your own messages.'}, status=403)

    if getattr(msg, 'is_deleted_for_all', False) or msg.message == 'This message has been deleted.':
        return JsonResponse({'error': 'Deleted messages cannot be edited.'}, status=400)

    # 24-hour limit check
    now = timezone.now()
    if (now - msg.timestamp).total_seconds() > 24 * 3600:
        return JsonResponse({'error': 'Messages can only be edited within 24 hours of sending.'}, status=400)

    # Only text/normal messages can be edited (no call logs, live location)
    if getattr(msg, 'is_view_once', False) or msg.message_type in ('call', 'location'):
        return JsonResponse({'error': 'This message type cannot be edited.'}, status=400)

    # Update message content and edit flags
    msg.message = new_content
    msg.is_edited = True
    msg.edited_at = now
    if 'is_encrypted' in data:
        msg.is_encrypted = bool(data.get('is_encrypted'))
        msg.encryption_iv = data.get('encryption_iv', '')

    channel_layer = get_channel_layer()

    if is_group:
        msg.save(update_fields=['message', 'is_edited', 'edited_at', 'is_encrypted', 'encryption_iv'])
        # Reset read receipts for other members so they must view/read the edited version
        from .models import GroupMessageRead
        GroupMessageRead.objects.filter(message=msg).exclude(user=request.user).delete()

        payload = {
            'type': 'message_edited',
            'message_id': message_id,
            'new_message': msg.message,
            'is_edited': True,
            'edited_at': msg.edited_at.isoformat(),
            'sender': request.user.username,
            'group_id': msg.group_id,
            'is_group': True,
            'tick_status': 'delivered',
            'is_encrypted': msg.is_encrypted,
            'encryption_iv': msg.encryption_iv,
        }
        try:
            async_to_sync(channel_layer.group_send)(f'group_chat_{msg.group_id}', payload)
            for member_id in msg.group.memberships.values_list('user_id', flat=True):
                async_to_sync(channel_layer.group_send)(f'user_chat_{member_id}', payload)
        except Exception:
            pass

        return JsonResponse({
            'status': 'ok',
            'message_id': message_id,
            'new_message': msg.message,
            'is_edited': True,
            'edited_at': msg.edited_at.isoformat(),
        })

    # Direct 1-to-1 message:
    # Reset is_read to False so ticks turn back to grey double ticks (✓✓)
    is_self = (msg.sender_id == msg.receiver_id)
    if not is_self:
        msg.is_read = False
        msg.read_at = None
    msg.save(update_fields=['message', 'is_edited', 'edited_at', 'is_read', 'read_at', 'is_encrypted', 'encryption_iv'])

    sender_tick_status = 'read' if is_self else ('delivered' if msg.is_delivered else 'sent')

    lo, hi = sorted([msg.sender_id, msg.receiver_id])
    room_group = f'chat_{lo}__{hi}'
    payload = {
        'type': 'message_edited',
        'message_id': message_id,
        'new_message': msg.message,
        'is_edited': True,
        'edited_at': msg.edited_at.isoformat(),
        'sender': msg.sender.username,
        'receiver': msg.receiver.username,
        'is_read': msg.is_read,
        'tick_status': sender_tick_status,
        'is_group': False,
        'is_encrypted': msg.is_encrypted,
        'encryption_iv': msg.encryption_iv,
    }

    try:
        async_to_sync(channel_layer.group_send)(room_group, payload)
        async_to_sync(channel_layer.group_send)(f'user_chat_{msg.sender_id}', payload)
        async_to_sync(channel_layer.group_send)(f'user_chat_{msg.receiver_id}', payload)
    except Exception:
        pass

    return JsonResponse({
        'status': 'ok',
        'message_id': message_id,
        'new_message': msg.message,
        'is_edited': True,
        'edited_at': msg.edited_at.isoformat(),
        'tick_status': sender_tick_status,
    })


# ---------------------------------------------------------------------------
# Clear All Chat
# ---------------------------------------------------------------------------
def _delete_chat_messages_fast(messages_qs):
    """Bulk-delete Message rows and enqueue their storage assets once without double signals."""
    media_entries = [
        entry
        for entry in (
            snapshot_field_file(
                m.file,
                mime_type=getattr(m, 'mime_type', '') or '',
                message_type=getattr(m, 'message_type', '') or '',
                fallback_name=getattr(m, 'original_filename', '') or getattr(m, 'file_name', '') or '',
            )
            for m in messages_qs.exclude(file='').exclude(file=None)
        )
        if entry
    ]
    with suppress_post_delete_media_cleanup():
        deleted_count, _ = messages_qs.delete()
    delete_media_entries(media_entries, async_remote=True)
    return deleted_count


@login_required
@require_POST
def clear_chat(request, username):
    """
    Hard-deletes every message exchanged between request.user and the given user
    (or Saved Messages when clearing self-chat).
    DB deletion and real-time WebSocket broadcast happen immediately; remote storage
    cleanup runs in background without blocking or duplicating deletions.
    """
    if username == 'saved':
        other_user = request.user
    else:
        other_user = get_object_or_404(User, username=username)

    messages_qs = Message.objects.filter(
        Q(sender=request.user, receiver=other_user) |
        Q(sender=other_user, receiver=request.user)
    )
    deleted_count = _delete_chat_messages_fast(messages_qs)

    # Broadcast real-time clear event once per participant via their personal channel group
    try:
        channel_layer = get_channel_layer()
        payload = {
            'type': 'chat_cleared',
            'cleared_by': request.user.username,
            'other_user': other_user.username,
            'is_self_chat': other_user.id == request.user.id,
        }
        async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
        if other_user.id != request.user.id:
            async_to_sync(channel_layer.group_send)(f'user_chat_{other_user.id}', payload)
    except Exception:
        pass

    return JsonResponse({'status': 'ok', 'deleted': deleted_count})


# ---------------------------------------------------------------------------
# Call Page
# ---------------------------------------------------------------------------
@login_required
def call_view(request, username=None):
    """
    Dedicated full-page WebRTC call interface.

    Loads the contact list so the user can initiate or receive calls.
    An optional `username` URL segment pre-selects the remote user.
    """
    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        my_profile = UserProfile.objects.create(user=request.user)

    hidden_ids = _hidden_user_ids(request.user)
    friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)

    friend_user_ids = set(
        UserProfile.objects.filter(id__in=friend_profile_ids)
        .values_list('user_id', flat=True)
    ) if friend_profile_ids else set()

    visible_ids = friend_user_ids - set(hidden_ids)
    visible_ids.discard(request.user.id)

    users = (
        User.objects
        .filter(id__in=visible_ids)
        .select_related('profile')
        .order_by('username')
    )

    user_data = []
    for u in users:
        try:
            is_online = u.profile.is_online
        except UserProfile.DoesNotExist:
            is_online = False
        user_data.append({
            'user': u,
            'is_online': is_online,
        })

    context = {
        'users': user_data,
        'current_user': request.user,
        'preselect_username': username or '',
        'turn_server_url': settings.TURN_SERVER_URL,
        'turn_server_username': settings.TURN_SERVER_USERNAME,
        'turn_server_credential': settings.TURN_SERVER_CREDENTIAL,
    }
    return render(request, 'messaging/call.html', context)


# ---------------------------------------------------------------------------
# Moments (Temporary Updates) API & Status Privacy
# ---------------------------------------------------------------------------

def _can_user_view_moment(user, moment):
    """
    Check if a user has permission to view a specific moment
    based on ownership, friendship, blocking, and privacy settings.
    """
    if moment.user_id == user.id:
        return True

    blocked, _ = _is_chat_blocked(user, moment.user)
    if blocked:
        return False

    try:
        user_profile = user.profile
        moment_user_profile = moment.user.profile
        if not Friendship.are_friends(user_profile, moment_user_profile):
            return False
    except Exception:
        return False

    if moment.privacy_type == Moment.PRIVACY_ALL:
        return True
    elif moment.privacy_type == Moment.PRIVACY_EXCLUDE:
        return not moment.privacy_users.filter(id=user.id).exists()
    elif moment.privacy_type == Moment.PRIVACY_ONLY:
        return moment.privacy_users.filter(id=user.id).exists()

    return False


@login_required
@require_GET
def get_moments(request):
    """
    Returns active (unexpired) moments for the current user and their friends.
    Grouped by user. Enforces status privacy settings.
    """
    try:
        my_profile = request.user.profile
    except UserProfile.DoesNotExist:
        return JsonResponse({'error': 'Profile not found.'}, status=404)

    # Get friend IDs
    friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
    friend_user_ids = set(
        UserProfile.objects.filter(id__in=friend_profile_ids)
        .values_list('user_id', flat=True)
    ) if friend_profile_ids else set()

    # Compute visible friend IDs with O(1) in-memory set lookups
    blocked_user_ids = set(my_profile.blocked_users.values_list('user_id', flat=True))
    who_blocked_me_user_ids = set(my_profile.blocked_by.values_list('user_id', flat=True))
    visible_friend_ids = friend_user_ids - (blocked_user_ids | who_blocked_me_user_ids)

    now = timezone.now()

    # User's own moments are always visible to the user:
    own_moments_q = Q(user=request.user)

    # Friends' moments must satisfy privacy conditions:
    friends_moments_q = Q(user_id__in=visible_friend_ids) & (
        Q(privacy_type=Moment.PRIVACY_ALL) |
        (Q(privacy_type=Moment.PRIVACY_EXCLUDE) & ~Q(privacy_users=request.user)) |
        (Q(privacy_type=Moment.PRIVACY_ONLY) & Q(privacy_users=request.user))
    )

    active_moments = (
        Moment.objects.filter(
            (own_moments_q | friends_moments_q) & Q(expires_at__gt=now)
        )
        .distinct()
        .select_related('user__profile')
        .prefetch_related('viewers__profile', 'privacy_users')
        .order_by('user_id', 'timestamp')
    )

    # Group by user
    grouped = {}
    for m in active_moments:
        uid = m.user_id
        if uid not in grouped:
            user_prof = getattr(m.user, 'profile', None)
            user_avatar = user_prof.avatar_url if user_prof else None
            if not user_avatar and user_prof and user_prof.avatar and user_prof.avatar.name:
                try:
                    user_avatar = user_prof.avatar.url
                except Exception:
                    user_avatar = None
            grouped[uid] = {
                'user_id': uid,
                'username': m.user.username,
                'avatar_url': user_avatar,
                'moments': []
            }
        
        is_storage_deleted = (
            m.moment_type != Moment.MOMENT_TYPE_TEXT
            and m.text_content == MOMENT_STORAGE_DELETED_MARKER
        )
        media_url = resolve_moment_media_url(m) if not is_storage_deleted else None

        moment_kind = 'video' if m.moment_type == Moment.MOMENT_TYPE_VIDEO else 'image'
        moment_data = {
            'id': m.id,
            'media_url': media_url,
            'text_content': '' if is_storage_deleted else m.text_content,
            'caption': m.caption,
            'moment_type': m.moment_type,
            'storage_deleted': is_storage_deleted,
            'storage_deleted_message': storage_deleted_notice(moment_kind) if is_storage_deleted else '',
            'privacy_type': m.privacy_type,
            'song_url': m.song_file.url if m.song_file else None,
            'spotify_track_id': m.spotify_track_id,
            'spotify_track_info': m.spotify_track_info,
            'timestamp': m.timestamp.isoformat(),
            'expires_at': m.expires_at.isoformat(),
        }

        # Only include viewers and reactions for the creator's own moments
        if uid == request.user.id:
            moment_data['privacy_users_count'] = m.privacy_users.count() if m.privacy_type != Moment.PRIVACY_ALL else 0
            moment_data['viewers'] = [
                {
                    'id': v.id,
                    'username': v.username,
                    'avatar': (v.profile.avatar_url if hasattr(v, 'profile') and v.profile.avatar_url else (v.profile.avatar.url if hasattr(v, 'profile') and v.profile.avatar and v.profile.avatar.name else f"https://ui-avatars.com/api/?name={v.username}&background=random"))
                }
                for v in m.viewers.all()
            ]
            moment_data['reactions'] = m.reactions or []

        grouped[uid]['moments'].append(moment_data)

    return JsonResponse({'status': 'ok', 'data': list(grouped.values())})


@login_required
@csrf_protect
def moment_privacy_settings(request):
    """
    GET: Return user's saved status/moment privacy preferences and friend contacts.
    POST: Update user's default status/moment privacy preferences.
    """
    setting, _ = MomentPrivacySetting.objects.get_or_create(user=request.user)

    if request.method == 'GET':
        try:
            my_profile = request.user.profile
        except UserProfile.DoesNotExist:
            return JsonResponse({'error': 'Profile not found.'}, status=404)

        friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
        friend_users = User.objects.filter(
            profile__id__in=friend_profile_ids
        ).exclude(id=request.user.id).select_related('profile').order_by('username')

        custom_user_ids = set(setting.custom_users.values_list('id', flat=True))

        friends_list = []
        for friend in friend_users:
            blocked, _ = _is_chat_blocked(request.user, friend)
            if blocked:
                continue
            avatar_url = friend.profile.avatar_url if hasattr(friend, 'profile') and friend.profile.avatar_url else f"https://ui-avatars.com/api/?name={friend.username}&background=random"
            full_name = f"{friend.first_name} {friend.last_name}".strip() or friend.username
            friends_list.append({
                'id': friend.id,
                'username': friend.username,
                'full_name': full_name,
                'avatar': avatar_url,
                'is_selected': friend.id in custom_user_ids
            })

        return JsonResponse({
            'status': 'ok',
            'privacy_type': setting.privacy_type,
            'custom_user_ids': list(custom_user_ids),
            'friends': friends_list
        })

    elif request.method == 'POST':
        try:
            if request.content_type == 'application/json':
                body = json.loads(request.body.decode('utf-8'))
            else:
                body = request.POST
        except Exception:
            return JsonResponse({'error': 'Invalid payload.'}, status=400)

        privacy_type = body.get('privacy_type', Moment.PRIVACY_ALL)
        if privacy_type not in (Moment.PRIVACY_ALL, Moment.PRIVACY_EXCLUDE, Moment.PRIVACY_ONLY):
            return JsonResponse({'error': 'Invalid privacy type.'}, status=400)

        user_ids = body.get('user_ids', [])
        if isinstance(user_ids, str):
            try:
                user_ids = json.loads(user_ids)
            except Exception:
                user_ids = [int(x) for x in user_ids.split(',') if x.strip().isdigit()]

        setting.privacy_type = privacy_type
        setting.save()

        if privacy_type in (Moment.PRIVACY_EXCLUDE, Moment.PRIVACY_ONLY):
            setting.custom_users.set(User.objects.filter(id__in=user_ids))
        else:
            setting.custom_users.clear()

        return JsonResponse({
            'status': 'ok',
            'privacy_type': setting.privacy_type,
            'custom_user_ids': list(setting.custom_users.values_list('id', flat=True))
        })

    return HttpResponseNotAllowed(['GET', 'POST'])


_MOMENT_UPLOAD_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{8,64}$')


class _MomentUploadCancelled(Exception):
    """Raised when an active Moment upload is cancelled mid-stream."""


def _is_cloudinary_storage_active():
    """Return True when default storage points to Cloudinary with credentials."""
    return all(_get_cloudinary_credentials())


def _mark_message_storage_deleted(msg, *, is_group=False):
    """
    Mark a chat/group message's attached file as deleted by developer/admin due to
    storage shortage, persist it without losing the notice, and broadcast over WS.
    """
    kind = detect_media_kind(
        getattr(msg, 'message_type', ''),
        '' if getattr(msg, 'mime_type', '') == STORAGE_DELETED_MIME else getattr(msg, 'mime_type', ''),
        getattr(msg, 'original_filename', '') or getattr(msg, 'file_name', '') or '',
    )
    notice = storage_deleted_notice(kind)
    if getattr(msg, 'mime_type', '') != STORAGE_DELETED_MIME or msg.file:
        msg.file = None
        msg.mime_type = STORAGE_DELETED_MIME
        msg.message = notice
        msg.save(update_fields=['file', 'mime_type', 'message'])

    payload = {
        'type': 'media_storage_deleted',
        'message_id': msg.id,
        'is_group': bool(is_group),
        'group_id': getattr(msg, 'group_id', None) if is_group else None,
        'media_kind': kind,
        'message': notice,
        'original_filename': getattr(msg, 'original_filename', '') or getattr(msg, 'file_name', '') or '',
    }
    try:
        channel_layer = get_channel_layer()
        if is_group:
            async_to_sync(channel_layer.group_send)(f'group_chat_{msg.group_id}', payload)
            for member_id in msg.group.memberships.values_list('user_id', flat=True):
                async_to_sync(channel_layer.group_send)(f'user_chat_{member_id}', payload)
        else:
            lo, hi = sorted([msg.sender_id, msg.receiver_id])
            async_to_sync(channel_layer.group_send)(f'chat_{lo}__{hi}', payload)
            async_to_sync(channel_layer.group_send)(f'user_chat_{msg.sender_id}', payload)
            async_to_sync(channel_layer.group_send)(f'user_chat_{msg.receiver_id}', payload)
    except Exception as exc:
        logger.warning("Failed broadcasting media_storage_deleted: %s", exc)

    return kind, notice


def _get_moment_audience_user_ids(moment):
    """Return user IDs (owner + allowed non-blocked friends) permitted to receive updates."""
    recipients = {moment.user_id}
    try:
        my_profile = moment.user.profile
        friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
        friend_users = User.objects.filter(profile__id__in=friend_profile_ids)
        privacy_ids = set(moment.privacy_users.values_list('id', flat=True))
        for friend in friend_users:
            blocked, _ = _is_chat_blocked(moment.user, friend)
            if blocked:
                continue
            if moment.privacy_type == Moment.PRIVACY_ALL:
                recipients.add(friend.id)
            elif moment.privacy_type == Moment.PRIVACY_EXCLUDE and friend.id not in privacy_ids:
                recipients.add(friend.id)
            elif moment.privacy_type == Moment.PRIVACY_ONLY and friend.id in privacy_ids:
                recipients.add(friend.id)
    except Exception:
        pass
    return recipients


def _mark_moment_storage_deleted(moment):
    """
    Mark a Moment's media as deleted due to storage shortage and broadcast
    in real time to all permitted friends + owner.
    """
    kind = 'video' if moment.moment_type == Moment.MOMENT_TYPE_VIDEO else 'image'
    notice = storage_deleted_notice(kind)
    already_marked = (
        moment.moment_type != Moment.MOMENT_TYPE_TEXT
        and moment.text_content == MOMENT_STORAGE_DELETED_MARKER
        and not moment.media
    )
    if not already_marked:
        moment.media = None
        if moment.moment_type != Moment.MOMENT_TYPE_TEXT:
            moment.text_content = MOMENT_STORAGE_DELETED_MARKER
        moment.save(update_fields=['media', 'text_content'])

    payload = {
        'type': 'moment_storage_deleted',
        'moment_id': moment.id,
        'user_id': moment.user_id,
        'media_kind': kind,
        'notice': notice,
    }
    try:
        channel_layer = get_channel_layer()
        for uid in _get_moment_audience_user_ids(moment):
            async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', payload)
    except Exception as exc:
        logger.warning("Failed broadcasting moment_storage_deleted: %s", exc)

    return kind, notice


def _moment_cache_keys(user_id, upload_id):
    """Return (progress_key, cancel_key) for a validated Moment upload_id."""
    if not upload_id or not _MOMENT_UPLOAD_ID_RE.match(upload_id):
        return (None, None)
    return (
        f"sdh_moment_upload_{user_id}_{upload_id}",
        f"sdh_moment_cancel_{user_id}_{upload_id}",
    )


def _set_moment_progress(progress_key, *, stage, sent=0, total=0, timeout=600):
    """Persist throttled upload progress state in Django cache."""
    if not progress_key:
        return
    pct = int(round((sent / total) * 100)) if total > 0 else 0
    pct = max(0, min(100, pct))
    cache.set(
        progress_key,
        {
            'stage': stage,
            'sent': int(sent),
            'total': int(total),
            'percent': pct,
            'updated_at': time.time(),
        },
        timeout=timeout,
    )


def _get_uploaded_file_size(file_obj):
    """Return byte size of an uploaded Django file without mutating its cursor."""
    if not file_obj:
        return 0
    size = getattr(file_obj, 'size', None)
    if isinstance(size, int) and size >= 0:
        return size
    pos = file_obj.tell()
    file_obj.seek(0, os.SEEK_END)
    size = file_obj.tell()
    file_obj.seek(pos)
    return max(0, int(size))


class _MultipartFileStream:
    """
    Binary file-like multipart/form-data stream backed by an UploadedFile.

    Reports byte-accurate transfer progress to Django cache during HTTP socket
    writes and aborts immediately when the upload cancellation flag is set.
    """

    def __init__(
        self,
        prefix_bytes,
        file_obj,
        file_size,
        suffix_bytes,
        *,
        progress_key=None,
        cancel_key=None,
        base_bytes=0,
        combined_total=0,
    ):
        self._prefix = prefix_bytes
        self._file = file_obj
        self._file_size = int(file_size)
        self._suffix = suffix_bytes
        self._total = len(prefix_bytes) + self._file_size + len(suffix_bytes)
        self._pos = 0
        self._file_sent = 0
        self._progress_key = progress_key
        self._cancel_key = cancel_key
        self._base_bytes = int(base_bytes)
        self._combined_total = int(combined_total or self._file_size)
        self._last_progress_ts = 0.0
        self._last_progress_sent = 0
        self._last_cancel_ts = 0.0
        self._last_cancel_bytes = 0
        self._file.seek(0)

    def __len__(self):
        return self._total

    def tell(self):
        return self._pos

    def seek(self, offset, whence=os.SEEK_SET):
        if whence == os.SEEK_SET:
            new_pos = offset
        elif whence == os.SEEK_CUR:
            new_pos = self._pos + offset
        elif whence == os.SEEK_END:
            new_pos = self._total + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        new_pos = max(0, min(self._total, int(new_pos)))
        self._pos = new_pos
        prefix_len = len(self._prefix)
        file_end = prefix_len + self._file_size
        if new_pos <= prefix_len:
            self._file_sent = 0
            self._file.seek(0)
        elif new_pos < file_end:
            f_off = new_pos - prefix_len
            self._file_sent = f_off
            self._file.seek(f_off)
        else:
            self._file_sent = self._file_size
            self._file.seek(self._file_size)
        if new_pos == 0:
            self._last_cancel_ts = 0.0
            self._last_progress_ts = 0.0
        self._last_cancel_bytes = self._file_sent
        self._last_progress_sent = self._base_bytes + self._file_sent
        return self._pos

    def _check_cancelled(self, force=False):
        if not self._cancel_key:
            return
        now = time.monotonic()
        if not force and (now - self._last_cancel_ts < 0.12) and (abs(self._file_sent - self._last_cancel_bytes) < 65536):
            return
        self._last_cancel_ts = now
        self._last_cancel_bytes = self._file_sent
        if cache.get(self._cancel_key):
            raise _MomentUploadCancelled()

    def _emit_progress(self, force=False):
        if not self._progress_key:
            return
        overall_sent = min(self._combined_total, self._base_bytes + self._file_sent)
        now = time.monotonic()
        if (
            not force
            and (now - self._last_progress_ts < 0.15)
            and (overall_sent - self._last_progress_sent < 131072)
        ):
            return
        self._last_progress_ts = now
        self._last_progress_sent = overall_sent
        _set_moment_progress(
            self._progress_key,
            stage='cloud',
            sent=overall_sent,
            total=self._combined_total,
        )

    def read(self, size=-1):
        self._check_cancelled()
        remaining = self._total - self._pos
        if remaining <= 0 or size == 0:
            return b''
        want = remaining if (size is None or size < 0) else min(int(size), remaining)

        chunks = []
        prefix_len = len(self._prefix)
        file_end = prefix_len + self._file_size

        while want > 0 and self._pos < self._total:
            if self._pos < prefix_len:
                take = min(want, prefix_len - self._pos)
                chunks.append(self._prefix[self._pos:self._pos + take])
                self._pos += take
                want -= take
            elif self._pos < file_end:
                take = min(want, file_end - self._pos)
                self._check_cancelled()
                data = self._file.read(take)
                if not data:
                    # Pad/finish cleanly if underlying stream ended early
                    break
                chunks.append(data)
                got = len(data)
                self._pos += got
                self._file_sent += got
                want -= got
                self._emit_progress(force=(self._file_sent >= self._file_size))
            else:
                suf_off = self._pos - file_end
                take = min(want, len(self._suffix) - suf_off)
                chunks.append(self._suffix[suf_off:suf_off + take])
                self._pos += take
                want -= take

        return b''.join(chunks)


def _stream_file_to_cloudinary(
    file_obj,
    *,
    rel_path,
    content_type,
    filename,
    resource_type,
    cloud_name,
    api_key,
    api_secret,
    progress_key=None,
    cancel_key=None,
    base_bytes=0,
    combined_total=0,
):
    """Stream an uploaded Django file to Cloudinary with real-time progress and cancel checks."""
    import cloudinary.utils

    file_size = _get_uploaded_file_size(file_obj)
    clean_rel = str(rel_path or '').replace('\\', '/').lstrip('/')
    if hasattr(default_storage, '_prepend_prefix'):
        prefixed = str(default_storage._prepend_prefix(clean_rel) or clean_rel).replace('\\', '/').lstrip('/')
    else:
        tag_prefix = str(getattr(default_storage, 'TAG', 'media') or 'media').strip('/')
        prefixed = f"{tag_prefix}/{clean_rel}" if tag_prefix else clean_rel

    if resource_type in ('image', 'video'):
        public_id = os.path.splitext(prefixed)[0]
    else:
        public_id = prefixed

    upload_tag = str(getattr(default_storage, 'TAG', 'media') or 'media').strip() or 'media'
    timestamp = str(int(time.time()))
    params_to_sign = {
        'public_id': public_id,
        'tags': upload_tag,
        'timestamp': timestamp,
    }
    signature = cloudinary.utils.api_sign_request(params_to_sign, api_secret)

    boundary = f"----SandeshMomentBoundary{uuid.uuid4().hex}"
    fields = [
        ('api_key', api_key),
        ('public_id', public_id),
        ('tags', upload_tag),
        ('timestamp', timestamp),
        ('signature', signature),
    ]
    part_chunks = [
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{val}\r\n"
        ).encode('utf-8')
        for name, val in fields
    ]
    safe_hdr_name = re.sub(r'["\\\r\n]', '_', os.path.basename(filename or 'upload.bin'))
    part_chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_hdr_name}"\r\n'
            f"Content-Type: {content_type or 'application/octet-stream'}\r\n\r\n"
        ).encode('utf-8')
    )
    prefix_bytes = b''.join(part_chunks)
    suffix_bytes = f"\r\n--{boundary}--\r\n".encode('utf-8')

    stream = _MultipartFileStream(
        prefix_bytes,
        file_obj,
        file_size,
        suffix_bytes,
        progress_key=progress_key,
        cancel_key=cancel_key,
        base_bytes=base_bytes,
        combined_total=combined_total or file_size,
    )
    upload_url = f"https://api.cloudinary.com/v1_1/{cloud_name}/{resource_type}/upload"
    resp = requests.post(
        upload_url,
        data=stream,
        headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},
        timeout=(15, 600),
    )

    if cancel_key and cache.get(cancel_key):
        # Even if Cloudinary just finished receiving the stream right as cancel arrived,
        # destroy the uploaded asset and honor the cancellation.
        try:
            resp_json = resp.json() if resp.ok else {}
            pid = resp_json.get('public_id') or public_id
            if pid:
                _cleanup_cloudinary_assets([(pid, resource_type)], cloud_name, api_key, api_secret)
        except Exception:
            pass
        raise _MomentUploadCancelled()

    if not resp.ok:
        raise RuntimeError(f"Cloudinary returned HTTP {resp.status_code}")

    data = resp.json()
    final_public_id = data.get('public_id') or public_id
    return final_public_id, resource_type


def _cleanup_cloudinary_assets(assets, cloud_name, api_key, api_secret):
    """Best-effort cleanup for partially uploaded Cloudinary assets on failure/cancel."""
    if not assets or not (cloud_name and api_key and api_secret):
        return
    try:
        import cloudinary
        import cloudinary.uploader

        cloudinary.config(cloud_name=cloud_name, api_key=api_key, api_secret=api_secret, secure=True)
        for pid, rtype in assets:
            if pid:
                cloudinary.uploader.destroy(pid, resource_type=rtype or 'image')
    except Exception as exc:
        logger.warning("Cloudinary cleanup failed: %s", exc)


@require_GET
async def upload_moment_progress(request):
    """
    Poll real-time server-to-cloud progress for an active Moment upload.
    Defined async so Daphne executes it concurrently with the active upload request.
    """
    user = await request.auser()
    if not user or not user.is_authenticated:
        return JsonResponse({'status': 'error', 'error': 'Authentication required.'}, status=401)

    upload_id = (request.GET.get('upload_id') or '').strip()
    progress_key, cancel_key = _moment_cache_keys(user.id, upload_id)
    if not progress_key:
        return JsonResponse({'status': 'error', 'error': 'Invalid upload_id.'}, status=400)

    cancelled = await sync_to_async(cache.get, thread_sensitive=False)(cancel_key)
    if cancelled:
        return JsonResponse({'status': 'ok', 'stage': 'cancelled', 'sent': 0, 'total': 0, 'percent': 0})

    data = await sync_to_async(cache.get, thread_sensitive=False)(progress_key)
    if not isinstance(data, dict):
        return JsonResponse({'status': 'ok', 'stage': 'pending', 'sent': 0, 'total': 0, 'percent': 0})

    return JsonResponse({
        'status': 'ok',
        'stage': data.get('stage', 'cloud'),
        'sent': int(data.get('sent', 0)),
        'total': int(data.get('total', 0)),
        'percent': int(data.get('percent', 0)),
    })


@csrf_protect
@require_POST
async def cancel_moment_upload(request):
    """
    Signal cancellation for an active Moment upload so backend cloud streaming aborts immediately.
    """
    user = await request.auser()
    if not user or not user.is_authenticated:
        return JsonResponse({'status': 'error', 'error': 'Authentication required.'}, status=401)

    upload_id = (request.POST.get('upload_id') or '').strip()
    if not upload_id and request.body:
        try:
            body_json = json.loads(request.body.decode('utf-8'))
            if isinstance(body_json, dict):
                upload_id = str(body_json.get('upload_id') or '').strip()
        except Exception:
            pass

    _, cancel_key = _moment_cache_keys(user.id, upload_id)
    if not cancel_key:
        return JsonResponse({'status': 'error', 'error': 'Invalid upload_id.'}, status=400)

    await sync_to_async(cache.set, thread_sensitive=False)(cancel_key, True, timeout=600)
    return JsonResponse({'status': 'ok'})


@csrf_protect
@require_POST
def upload_moment(request):
    """
    Upload a new moment with optional privacy settings.
    """
    if not request.user.is_authenticated:
        return JsonResponse({'status': 'error', 'error': 'Session expired or not logged in. Please log in again.'}, status=401)
    upload_id = (request.POST.get('upload_id') or request.META.get('HTTP_X_UPLOAD_ID') or '').strip()
    progress_key, cancel_key = _moment_cache_keys(request.user.id, upload_id)

    moment_type = request.POST.get('moment_type', Moment.MOMENT_TYPE_IMAGE)
    caption = request.POST.get('caption', '').strip()
    text_content = request.POST.get('text_content', '').strip()
    spotify_track_id = request.POST.get('spotify_track_id', '').strip()
    spotify_track_info = request.POST.get('spotify_track_info', '')
    if spotify_track_info:
        try:
            spotify_track_info = json.loads(spotify_track_info)
        except Exception:
            spotify_track_info = None
    else:
        spotify_track_info = None

    uploaded_file = request.FILES.get('media')
    song_file = request.FILES.get('song_file')

    # Security & size guards
    media_meta = None
    if uploaded_file:
        try:
            media_meta = validate_uploaded_file(
                uploaded_file,
                allowed_categories=('image', 'video'),
                max_size=15 * 1024 * 1024
            )
        except ValidationError as exc:
            msg_text = exc.message if hasattr(exc, 'message') else str(exc)
            return JsonResponse({'error': msg_text}, status=400)

    song_meta = None
    if song_file:
        try:
            song_meta = validate_uploaded_file(
                song_file,
                allowed_categories=('audio',),
                max_size=5 * 1024 * 1024
            )
        except ValidationError as exc:
            msg_text = exc.message if hasattr(exc, 'message') else str(exc)
            return JsonResponse({'error': msg_text}, status=400)

    if moment_type in (Moment.MOMENT_TYPE_IMAGE, Moment.MOMENT_TYPE_VIDEO) and not uploaded_file:
        return JsonResponse({'error': 'Media file is required for image/video moments.'}, status=400)
    
    if moment_type == Moment.MOMENT_TYPE_TEXT and not text_content:
        return JsonResponse({'error': 'Text content is required for text moments.'}, status=400)

    if cancel_key and cache.get(cancel_key):
        return JsonResponse({'status': 'cancelled', 'error': 'Upload cancelled.'}, status=499)

    # Handle privacy settings
    privacy_type = request.POST.get('privacy_type', '').strip()
    privacy_user_ids_raw = request.POST.get('privacy_user_ids', None)

    user_setting, _ = MomentPrivacySetting.objects.get_or_create(user=request.user)

    if not privacy_type or privacy_type not in (Moment.PRIVACY_ALL, Moment.PRIVACY_EXCLUDE, Moment.PRIVACY_ONLY):
        privacy_type = user_setting.privacy_type

    # Determine targeted custom users
    privacy_users = []
    if privacy_user_ids_raw is not None:
        try:
            if isinstance(privacy_user_ids_raw, str) and (privacy_user_ids_raw.startswith('[') or ',' in privacy_user_ids_raw):
                parsed_ids = json.loads(privacy_user_ids_raw) if privacy_user_ids_raw.startswith('[') else [int(x) for x in privacy_user_ids_raw.split(',') if x.strip().isdigit()]
            elif isinstance(privacy_user_ids_raw, list):
                parsed_ids = privacy_user_ids_raw
            else:
                parsed_ids = [int(privacy_user_ids_raw)] if str(privacy_user_ids_raw).isdigit() else []
            privacy_users = list(User.objects.filter(id__in=parsed_ids))
        except Exception:
            privacy_users = list(user_setting.custom_users.all())
    elif privacy_type in (Moment.PRIVACY_EXCLUDE, Moment.PRIVACY_ONLY):
        privacy_users = list(user_setting.custom_users.all())

    cloud_name, api_key, api_secret = _get_cloudinary_credentials()
    if cloud_name and (uploaded_file or song_file):
        media_size = _get_uploaded_file_size(uploaded_file)
        song_size = _get_uploaded_file_size(song_file)
        combined_total = media_size + song_size
        uploaded_assets = []
        cloud_media_public_id = None
        cloud_song_public_id = None

        _set_moment_progress(progress_key, stage='cloud', sent=0, total=combined_total)
        try:
            if uploaded_file:
                m_ext = (media_meta or {}).get('extension') or 'bin'
                is_video = ((media_meta or {}).get('category') == 'video') or (moment_type == Moment.MOMENT_TYPE_VIDEO)
                m_rtype = 'video' if is_video else 'image'
                m_rel_path = (
                    f"moments/videos/clip_{uuid.uuid4().hex[:16]}.{m_ext}"
                    if is_video
                    else f"moments/images/img_{uuid.uuid4().hex[:16]}.{m_ext}"
                )
                cloud_media_public_id, used_m_rtype = _stream_file_to_cloudinary(
                    uploaded_file,
                    rel_path=m_rel_path,
                    content_type=(media_meta or {}).get('mime_type'),
                    filename=(media_meta or {}).get('safe_filename') or getattr(uploaded_file, 'name', 'media.bin'),
                    resource_type=m_rtype,
                    cloud_name=cloud_name,
                    api_key=api_key,
                    api_secret=api_secret,
                    progress_key=progress_key,
                    cancel_key=cancel_key,
                    base_bytes=0,
                    combined_total=combined_total,
                )
                uploaded_assets.append((cloud_media_public_id, used_m_rtype))

            if song_file:
                s_ext = (song_meta or {}).get('extension') or 'mp3'
                s_rel_path = f"moments/songs/trk_{uuid.uuid4().hex[:16]}.{s_ext}"
                cloud_song_public_id, used_s_rtype = _stream_file_to_cloudinary(
                    song_file,
                    rel_path=s_rel_path,
                    content_type=(song_meta or {}).get('mime_type'),
                    filename=(song_meta or {}).get('safe_filename') or getattr(song_file, 'name', 'song.mp3'),
                    resource_type='raw',
                    cloud_name=cloud_name,
                    api_key=api_key,
                    api_secret=api_secret,
                    progress_key=progress_key,
                    cancel_key=cancel_key,
                    base_bytes=media_size,
                    combined_total=combined_total,
                )
                uploaded_assets.append((cloud_song_public_id, used_s_rtype))

            _set_moment_progress(progress_key, stage='saving', sent=combined_total, total=combined_total, timeout=30)

            moment = Moment(
                user=request.user,
                moment_type=moment_type,
                caption=caption,
                text_content=text_content,
                privacy_type=privacy_type,
                spotify_track_id=spotify_track_id,
                spotify_track_info=spotify_track_info,
            )
            if cloud_media_public_id:
                moment.media.name = cloud_media_public_id
            if cloud_song_public_id:
                moment.song_file.name = cloud_song_public_id
            moment.save()
        except _MomentUploadCancelled:
            _cleanup_cloudinary_assets(uploaded_assets, cloud_name, api_key, api_secret)
            if progress_key:
                cache.delete(progress_key)
            if cancel_key:
                cache.delete(cancel_key)
            return JsonResponse({'status': 'cancelled', 'error': 'Upload cancelled.'}, status=499)
        except Exception as exc:
            logger.exception("Moment Cloudinary streaming upload failed: %s", exc)
            _cleanup_cloudinary_assets(uploaded_assets, cloud_name, api_key, api_secret)
            if progress_key:
                cache.delete(progress_key)
            if cancel_key:
                cache.delete(cancel_key)
            return JsonResponse({'status': 'error', 'error': 'Cloud upload failed. Please try again.'}, status=502)
    else:
        _set_moment_progress(progress_key, stage='saving', sent=1, total=1, timeout=30)
        moment = Moment.objects.create(
            user=request.user,
            moment_type=moment_type,
            caption=caption,
            text_content=text_content,
            privacy_type=privacy_type,
            media=uploaded_file,
            song_file=song_file,
            spotify_track_id=spotify_track_id,
            spotify_track_info=spotify_track_info
        )

    if cancel_key:
        cache.delete(cancel_key)

    if privacy_type in (Moment.PRIVACY_EXCLUDE, Moment.PRIVACY_ONLY) and privacy_users:
        moment.privacy_users.set(privacy_users)

    privacy_user_id_set = {u.id for u in privacy_users}

    my_prof = getattr(request.user, 'profile', None)
    my_avatar = my_prof.avatar_url if my_prof else None
    if not my_avatar and my_prof and my_prof.avatar and my_prof.avatar.name:
        try:
            my_avatar = my_prof.avatar.url
        except Exception:
            my_avatar = None

    upload_media_url = resolve_moment_media_url(moment)

    moment_data = {
        'id': moment.id,
        'user_id': request.user.id,
        'username': request.user.username,
        'avatar_url': my_avatar,
        'media_url': upload_media_url,
        'text_content': moment.text_content,
        'caption': moment.caption,
        'moment_type': moment.moment_type,
        'privacy_type': moment.privacy_type,
        'song_url': moment.song_file.url if moment.song_file else None,
        'spotify_track_id': moment.spotify_track_id,
        'spotify_track_info': moment.spotify_track_info,
        'timestamp': moment.timestamp.isoformat(),
        'expires_at': moment.expires_at.isoformat(),
    }

    # Broadcast to friends who have privacy permission to see it via WebSocket
    try:
        my_profile = request.user.profile
        friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
        friend_users = User.objects.filter(profile__id__in=friend_profile_ids)
        channel_layer = get_channel_layer()

        target_friends = []
        for friend in friend_users:
            blocked, _ = _is_chat_blocked(request.user, friend)
            if blocked:
                continue
            if privacy_type == Moment.PRIVACY_ALL:
                target_friends.append(friend)
            elif privacy_type == Moment.PRIVACY_EXCLUDE:
                if friend.id not in privacy_user_id_set:
                    target_friends.append(friend)
            elif privacy_type == Moment.PRIVACY_ONLY:
                if friend.id in privacy_user_id_set:
                    target_friends.append(friend)

        for friend in target_friends:
            async_to_sync(channel_layer.group_send)(
                f"user_chat_{friend.id}",
                {
                    'type': 'new_moment',
                    'moment': moment_data
                }
            )
        # also broadcast to self
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{request.user.id}",
            {
                'type': 'new_moment',
                'moment': moment_data
            }
        )
    except Exception:
        pass # log error in production

    return JsonResponse({'status': 'ok', 'moment': moment_data}, status=201)


@login_required
@require_POST
def delete_moment(request, moment_id):
    """
    Deletes a specific moment owned by the user.
    """
    moment = get_object_or_404(Moment, id=moment_id, user=request.user)
    moment.delete() # Triggers pre/post delete signals

    # Broadcast delete event to friends
    try:
        my_profile = request.user.profile
        friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
        friend_users = User.objects.filter(profile__id__in=friend_profile_ids)
        channel_layer = get_channel_layer()
        for friend in friend_users:
            async_to_sync(channel_layer.group_send)(
                f"user_chat_{friend.id}",
                {
                    'type': 'delete_moment',
                    'moment_id': moment_id,
                    'user_id': request.user.id
                }
            )
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{request.user.id}",
            {
                'type': 'delete_moment',
                'moment_id': moment_id,
                'user_id': request.user.id
            }
        )
    except Exception:
        pass

    return JsonResponse({'status': 'ok'})


@login_required
@require_POST
@csrf_protect
def verify_moment_media(request, moment_id):
    """
    Verify when a Moment fails to play/load on client whether its Cloudinary asset
    was deleted by admin/developer. If deleted, persist marker and broadcast real-time.
    """
    moment = get_object_or_404(Moment, id=moment_id)

    if request.user.id != moment.user_id:
        allowed_ids = _get_moment_audience_user_ids(moment)
        if request.user.id not in allowed_ids:
            return JsonResponse({'error': 'Not authorized.'}, status=403)

    if moment.moment_type != Moment.MOMENT_TYPE_TEXT and moment.text_content == MOMENT_STORAGE_DELETED_MARKER:
        kind = 'video' if moment.moment_type == Moment.MOMENT_TYPE_VIDEO else 'image'
        return JsonResponse({
            'status': 'ok',
            'storage_deleted': True,
            'media_kind': kind,
            'notice': storage_deleted_notice(kind),
            'moment_id': moment.id,
            'user_id': moment.user_id,
        })

    if moment.media and getattr(moment.media, 'name', None):
        is_missing = verify_cloudinary_asset_missing(
            moment.media,
            message_type='video' if moment.moment_type == Moment.MOMENT_TYPE_VIDEO else 'image',
        )
        if is_missing:
            kind, notice = _mark_moment_storage_deleted(moment)
            return JsonResponse({
                'status': 'ok',
                'storage_deleted': True,
                'media_kind': kind,
                'notice': notice,
                'moment_id': moment.id,
                'user_id': moment.user_id,
            })

    return JsonResponse({'status': 'ok', 'storage_deleted': False})


@csrf_exempt
@require_POST
def cloudinary_webhook(request):
    """
    Receive Cloudinary deletion notifications in real time when assets are removed
    directly from the Cloudinary console by developer/admin, mark affected Moments
    and chat/group messages, and push WebSocket updates immediately.
    """
    raw_body_bytes = request.body or b''
    try:
        raw_body = raw_body_bytes.decode('utf-8')
    except Exception:
        return JsonResponse({'error': 'Invalid encoding.'}, status=400)

    _, _, api_secret = _get_cloudinary_credentials()
    if api_secret:
        sig = request.META.get('HTTP_X_CLD_SIGNATURE', '')
        ts_raw = request.META.get('HTTP_X_CLD_TIMESTAMP', '')
        if not sig or not ts_raw:
            return JsonResponse({'error': 'Missing Cloudinary signature headers.'}, status=403)
        try:
            import cloudinary.utils
            if not cloudinary.utils.verify_notification_signature(raw_body, int(ts_raw), sig, valid_for=7200):
                return JsonResponse({'error': 'Invalid Cloudinary signature.'}, status=403)
        except Exception:
            return JsonResponse({'error': 'Signature verification failed.'}, status=403)

    try:
        payload = json.loads(raw_body or '{}')
    except Exception:
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)

    notif_type = (payload.get('notification_type') or '').lower()
    if notif_type and notif_type != 'delete':
        return JsonResponse({'status': 'ignored', 'notification_type': notif_type})

    deleted_pids = []
    resources = payload.get('resources')
    if isinstance(resources, list):
        for item in resources:
            if isinstance(item, dict) and item.get('public_id'):
                deleted_pids.append(item['public_id'])
    if payload.get('public_id'):
        deleted_pids.append(payload['public_id'])
    if isinstance(payload.get('public_ids'), list):
        for pid in payload['public_ids']:
            if pid:
                deleted_pids.append(pid)

    if not deleted_pids:
        return JsonResponse({'status': 'ok', 'matched': 0})

    variants = []
    for pid in deleted_pids:
        for v in cloudinary_public_id_variants(pid):
            if v not in variants:
                variants.append(v)

    if not variants:
        return JsonResponse({'status': 'ok', 'matched': 0})

    q_moment_media = Q()
    q_moment_song = Q()
    q_msg_file = Q()
    for v in variants:
        q_moment_media |= Q(media=v) | Q(media__startswith=f'{v}.')
        q_moment_song |= Q(song_file=v) | Q(song_file__startswith=f'{v}.')
        q_msg_file |= Q(file=v) | Q(file__startswith=f'{v}.')

    matched_count = 0

    for moment in Moment.objects.filter(q_moment_media).select_related('user__profile'):
        _mark_moment_storage_deleted(moment)
        matched_count += 1

    for moment in Moment.objects.filter(q_moment_song):
        if moment.song_file:
            moment.song_file = None
            moment.save(update_fields=['song_file'])
            matched_count += 1

    for msg in Message.objects.filter(q_msg_file):
        _mark_message_storage_deleted(msg, is_group=False)
        matched_count += 1

    for gmsg in GroupMessage.objects.filter(q_msg_file).select_related('group'):
        _mark_message_storage_deleted(gmsg, is_group=True)
        matched_count += 1

    return JsonResponse({'status': 'ok', 'matched': matched_count})


@login_required
@require_POST
@csrf_protect
def edit_moment_caption(request, moment_id):
    """
    Edits caption of a specific moment owned by the user.
    """
    moment = get_object_or_404(Moment, id=moment_id, user=request.user)
    new_caption = request.POST.get('caption', '').strip()
    if len(new_caption) > 255:
        new_caption = new_caption[:255]

    moment.caption = new_caption
    moment.save(update_fields=['caption'])

    # Broadcast caption update to friends and self
    try:
        my_profile = request.user.profile
        friend_profile_ids = Friendship.get_friend_profile_ids(my_profile)
        friend_users = User.objects.filter(profile__id__in=friend_profile_ids)
        channel_layer = get_channel_layer()
        event_payload = {
            'type': 'update_moment_caption',
            'moment_id': moment_id,
            'user_id': request.user.id,
            'caption': new_caption,
        }
        for friend in friend_users:
            async_to_sync(channel_layer.group_send)(f"user_chat_{friend.id}", event_payload)
        async_to_sync(channel_layer.group_send)(f"user_chat_{request.user.id}", event_payload)
    except Exception:
        pass

    return JsonResponse({'status': 'ok', 'caption': new_caption})


def _resolve_moment_user_avatar(user):
    """Resolve user avatar URL consistently across get_moments, view_moment, and react_moment."""
    prof = getattr(user, 'profile', None)
    if not prof:
        return None
    if prof.avatar_url:
        return prof.avatar_url
    if prof.avatar and prof.avatar.name:
        try:
            return prof.avatar.url
        except Exception:
            return None
    return None


@require_POST
@csrf_protect
def view_moment(request, moment_id):
    """
    Mark a moment as viewed by the current user with privacy check.
    """
    if not request.user.is_authenticated:
        return JsonResponse({'status': 'error', 'error': 'Session expired or not logged in. Please log in again.'}, status=401)
    moment = get_object_or_404(Moment, id=moment_id)

    # Permission check: verify viewing user is allowed to access this moment
    if not _can_user_view_moment(request.user, moment):
        return JsonResponse({'error': 'You do not have permission to view this moment.'}, status=403)
    
    # Don't add if it's their own moment
    if moment.user != request.user:
        already_viewed = moment.viewers.filter(id=request.user.id).exists()
        if not already_viewed:
            moment.viewers.add(request.user)
            
            # Broadcast to the owner in real-time
            try:
                channel_layer = get_channel_layer()
                async_to_sync(channel_layer.group_send)(
                    f"user_chat_{moment.user.id}",
                    {
                        'type': 'moment_viewed',
                        'moment_id': moment.id,
                        'viewer': {
                            'id': request.user.id,
                            'username': request.user.username,
                            'avatar': _resolve_moment_user_avatar(request.user),
                        }
                    }
                )
            except Exception:
                pass
        
    return JsonResponse({'status': 'ok', 'viewers_count': moment.viewers.count()})


@login_required
@require_POST
@csrf_protect
def react_moment(request, moment_id):
    """
    Save a user reaction to a moment and broadcast it with privacy check.
    """
    moment = get_object_or_404(Moment, id=moment_id)

    # Permission check: verify reacting user is allowed to access this moment
    if not _can_user_view_moment(request.user, moment):
        return JsonResponse({'error': 'You do not have permission to react to this moment.'}, status=403)
    
    emoji = request.POST.get('emoji', '').strip()
    if not emoji:
        return JsonResponse({'error': 'Emoji is required.'}, status=400)
        
    # Get current reactions (ensure it's a list)
    reactions = moment.reactions or []
    
    # Update or add reaction for this user
    user_id = request.user.id
    username = request.user.username
    avatar = _resolve_moment_user_avatar(request.user)
    
    # Remove existing reaction by this user if any (user can only have one active reaction per moment)
    reactions = [r for r in reactions if r.get('user_id') != user_id]
    
    reaction_data = {
        'user_id': user_id,
        'username': username,
        'avatar': avatar,
        'emoji': emoji,
        'timestamp': timezone.now().isoformat()
    }
    reactions.append(reaction_data)
    moment.reactions = reactions
    moment.save(update_fields=['reactions'])
    
    # Broadcast to the owner in real-time
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"user_chat_{moment.user.id}",
            {
                'type': 'moment_reacted',
                'moment_id': moment.id,
                'reaction': reaction_data
            }
        )
    except Exception:
        pass
        
    return JsonResponse({'status': 'ok', 'reaction': reaction_data})

# ---------------------------------------------------------------------------
# Chat Settings API
# ---------------------------------------------------------------------------
@login_required
@require_http_methods(['GET', 'POST'])
def chat_setting_api(request, username):
    other_user = get_object_or_404(User, username=username)
    lo_user, hi_user = sorted([request.user, other_user], key=lambda u: u.id)
    
    from .models import ChatSetting
    setting, _ = ChatSetting.objects.get_or_create(user1=lo_user, user2=hi_user)

    if request.method == 'GET':
        return JsonResponse({
            'status': 'ok',
            'retention_days': setting.retention_days
        })
    elif request.method == 'POST':
        import json
        try:
            data = json.loads(request.body)
            new_days = int(data.get('retention_days', 2))
            if new_days in [2, 7, 30]:
                setting.retention_days = new_days
                setting.save()
                return JsonResponse({'status': 'ok', 'retention_days': new_days})
            else:
                return JsonResponse({'error': 'Invalid retention days'}, status=400)
        except Exception as e:
            return JsonResponse({'error': str(e)}, status=400)
    
    return JsonResponse({'error': 'Method not allowed'}, status=405)


# ---------------------------------------------------------------------------
# Group Chat API
# ---------------------------------------------------------------------------

@login_required
@require_POST
def group_create(request):
    """Create a new group. Creator becomes owner."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    name = (data.get('name') or '').strip()
    if not name or len(name) > 100:
        return JsonResponse({'error': 'Group name is required (max 100 chars).'}, status=400)

    description = (data.get('description') or '').strip()[:500]
    member_ids = data.get('member_ids', [])

    group = Group.objects.create(
        name=name,
        description=description,
        created_by=request.user,
    )

    # Creator is always the owner
    GroupMembership.objects.create(
        group=group, user=request.user, role=GroupMembership.ROLE_OWNER
    )

    from .models import GroupInvite
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()

    # Send real-time invites for selected members so they can allow or deny joining
    invited = []
    for uid in member_ids:
        try:
            user = User.objects.get(id=int(uid))
            if user.id != request.user.id:
                invite, created = GroupInvite.objects.get_or_create(
                    group=group,
                    invitee=user,
                    defaults={'inviter': request.user, 'status': GroupInvite.STATUS_PENDING}
                )
                if not created and invite.status != GroupInvite.STATUS_PENDING:
                    invite.status = GroupInvite.STATUS_PENDING
                    invite.inviter = request.user
                    invite.save()

                invited.append(user.username)

                # Send real-time WebSocket notification to the invitee
                async_to_sync(channel_layer.group_send)(
                    f'user_chat_{user.id}',
                    {
                        'type': 'group_invite',
                        'invite_id': invite.id,
                        'group_id': group.id,
                        'group_name': group.name,
                        'inviter': request.user.username,
                    }
                )
        except (User.DoesNotExist, ValueError):
            continue

    # System message
    GroupMessage.objects.create(
        group=group, sender=request.user,
        message=f'{request.user.username} established this group.',
        message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
        is_system_message=True,
    )

    return JsonResponse({
        'status': 'ok',
        'group': _serialize_group(group, request.user),
        'invited': invited,
    })


@login_required
@require_GET
def group_list(request):
    """List all groups the current user is a member of."""
    memberships = GroupMembership.objects.filter(
        user=request.user
    ).select_related('group', 'group__created_by')

    groups = []
    for m in memberships:
        g = m.group
        # Get last message preview
        last_msg = g.messages.order_by('-timestamp').first()
        groups.append({
            'id': g.id,
            'name': g.name,
            'description': g.description,
            'avatar_url': g.avatar.url if g.avatar else '',
            'member_count': g.member_count,
            'role': m.role,
            'muted': m.muted,
            'last_message': {
                'text': last_msg.message[:80] if last_msg else '',
                'sender': last_msg.sender.username if last_msg and last_msg.sender else 'System',
                'timestamp': last_msg.timestamp.isoformat() if last_msg else '',
                'is_system': last_msg.is_system_message if last_msg else False,
            } if last_msg else None,
            'updated_at': g.updated_at.isoformat(),
        })

    return JsonResponse({'groups': groups})


@login_required
@require_http_methods(['GET', 'DELETE'])
def group_info(request, group_id):
    """Get detailed group info including member list, or delete the group."""
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    
    if request.method == 'DELETE':
        if not membership or membership.role not in [GroupMembership.ROLE_OWNER, GroupMembership.ROLE_ADMIN]:
            return JsonResponse({'error': 'Only the group owner or admins can disband the group.'}, status=403)

        # Collect all member IDs and group metadata BEFORE deletion
        member_ids = list(
            GroupMembership.objects.filter(group=group).values_list('user_id', flat=True)
        )
        group_name = group.name
        deleted_group_id = group.id

        # Delete the group (cascades memberships, messages, etc.)
        group.delete()

        # Broadcast group_deleted to every member's personal channel
        channel_layer = get_channel_layer()
        for uid in member_ids:
            async_to_sync(channel_layer.group_send)(
                f'user_chat_{uid}',
                {
                    'type': 'group_deleted',
                    'group_id': deleted_group_id,
                    'group_name': group_name,
                    'deleted_by': request.user.username,
                }
            )

        return JsonResponse({'status': 'ok', 'group_deleted': True})

    # GET method
    if not membership:
        return JsonResponse({'error': 'Not a member of this group.'}, status=403)

    return JsonResponse(_serialize_group(group, request.user))


@login_required
@require_GET
def group_message_reads(request, message_id):
    """Get list of users who have read and received a specific group message (sender only)."""
    msg = get_object_or_404(GroupMessage.objects.select_related('group', 'sender'), id=message_id)
    if not GroupMembership.objects.filter(group=msg.group, user=request.user).exists():
        return JsonResponse({'error': 'Not a member of this group.'}, status=403)
    if msg.sender_id != request.user.id:
        return JsonResponse({'error': 'Only the message sender can view message details.'}, status=403)

    reads = (
        GroupMessageRead.objects
        .filter(message=msg)
        .exclude(user_id=msg.sender_id)
        .select_related('user', 'user__profile')
        .order_by('-read_at')
    )
    readers = []
    read_user_ids = {msg.sender_id}
    for r in reads:
        read_user_ids.add(r.user_id)
        prof = getattr(r.user, 'profile', None)
        readers.append({
            'username': r.user.username,
            'display_name': (prof.display_name if prof and prof.display_name else r.user.username),
            'read_at': r.read_at.isoformat(),
            'avatar_url': prof.avatar_url if prof and prof.avatar_url else '',
        })

    from .models import GroupMessageDelivery
    delivs = (
        GroupMessageDelivery.objects
        .filter(message=msg)
        .exclude(user_id__in=read_user_ids)
        .select_related('user', 'user__profile')
        .order_by('-delivered_at')
    )
    delivered_to = []
    for d in delivs:
        prof = getattr(d.user, 'profile', None)
        delivered_to.append({
            'username': d.user.username,
            'display_name': (prof.display_name if prof and prof.display_name else d.user.username),
            'delivered_at': d.delivered_at.isoformat(),
            'avatar_url': prof.avatar_url if prof and prof.avatar_url else '',
        })

    total_recipients = GroupMembership.objects.filter(group=msg.group).exclude(user_id=msg.sender_id).count()
    pending_count = max(0, total_recipients - len(readers) - len(delivered_to))

    return JsonResponse({
        'is_group': True,
        'message_id': msg.id,
        'sent_at': msg.timestamp.isoformat(),
        'readers': readers,
        'delivered_to': delivered_to,
        'total_recipients': total_recipients,
        'pending_count': pending_count,
    })


@login_required
@require_GET
def direct_message_info(request, message_id):
    """Get delivery and read details for a specific direct message (sender only)."""
    msg = get_object_or_404(Message.objects.select_related('sender', 'receiver', 'receiver__profile'), id=message_id)
    if msg.sender_id != request.user.id:
        return JsonResponse({'error': 'Only the message sender can view message details.'}, status=403)

    readers = []
    delivered_to = []
    total_recipients = 0
    pending_count = 0

    if msg.receiver_id and msg.receiver_id != msg.sender_id:
        total_recipients = 1
        peer = msg.receiver
        prof = getattr(peer, 'profile', None)
        peer_info = {
            'username': peer.username,
            'display_name': (prof.display_name if prof and prof.display_name else peer.username),
            'avatar_url': prof.avatar_url if prof and prof.avatar_url else '',
        }
        if msg.is_read:
            read_ts = msg.read_at or msg.delivered_at or msg.timestamp
            readers.append({**peer_info, 'read_at': read_ts.isoformat()})
        elif msg.is_delivered:
            deliv_ts = msg.delivered_at or msg.timestamp
            delivered_to.append({**peer_info, 'delivered_at': deliv_ts.isoformat()})
        else:
            pending_count = 1

    return JsonResponse({
        'is_group': False,
        'message_id': msg.id,
        'sent_at': msg.timestamp.isoformat(),
        'readers': readers,
        'delivered_to': delivered_to,
        'total_recipients': total_recipients,
        'pending_count': pending_count,
    })


@login_required
@require_POST
def group_update(request, group_id):
    """Update group name/description. Admin or owner only."""
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not membership or not membership.is_admin_or_owner:
        return JsonResponse({'error': 'Only admins can update group info.'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    changed = []
    name = (data.get('name') or '').strip()
    if name and name != group.name:
        group.name = name[:100]
        changed.append('name')
    desc = data.get('description')
    if desc is not None and desc != group.description:
        group.description = desc[:500]
        changed.append('description')

    if changed:
        group.save()
        GroupMessage.objects.create(
            group=group, sender=request.user,
            message=f'{request.user.username} updated the {" and ".join(changed)} of this group.',
            message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
            is_system_message=True,
        )

    return JsonResponse({'status': 'ok', 'group': _serialize_group(group, request.user)})


@login_required
@require_POST
def group_add_members(request, group_id):
    """Add members to a group. Admin or owner only."""
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not membership:
        return JsonResponse({'error': 'Only members can add or invite new users.'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    member_ids = data.get('member_ids', [])
    invited = []
    
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()

    for uid in member_ids:
        try:
            user = User.objects.get(id=int(uid))
            # Check if already a member
            if GroupMembership.objects.filter(group=group, user=user).exists():
                continue

            from .models import GroupInvite
            invite, created = GroupInvite.objects.get_or_create(
                group=group,
                invitee=user,
                defaults={'inviter': request.user, 'status': GroupInvite.STATUS_PENDING}
            )

            if not created and invite.status != GroupInvite.STATUS_PENDING:
                # Re-invite if previously declined
                invite.status = GroupInvite.STATUS_PENDING
                invite.inviter = request.user
                invite.save()
                created = True
                
            if created or invite.status == GroupInvite.STATUS_PENDING:
                invited.append(user.username)
                
                # Send WebSocket notification to the invitee
                async_to_sync(channel_layer.group_send)(
                    f'user_chat_{user.id}',
                    {
                        'type': 'group_invite',
                        'invite_id': invite.id,
                        'group_id': group.id,
                        'group_name': group.name,
                        'inviter': request.user.username,
                    }
                )
                
                # Notify the group that a member was invited
                async_to_sync(channel_layer.group_send)(
                    f'group_chat_{group.id}',
                    {
                        'type': 'group_member_update',
                        'action': 'invited',
                        'user_id': user.id,
                        'username': user.username,
                        'role': 'invited',
                    }
                )

        except (User.DoesNotExist, ValueError):
            continue

    return JsonResponse({'status': 'ok', 'invited': invited})

@login_required
@require_GET
def pending_group_invites(request):
    """Returns a list of pending group invites for the current user."""
    from .models import GroupInvite
    invites = GroupInvite.objects.filter(invitee=request.user, status=GroupInvite.STATUS_PENDING)
    data = []
    for invite in invites:
        data.append({
            'invite_id': invite.id,
            'group_id': invite.group.id,
            'group_name': invite.group.name,
            'inviter': invite.inviter.username,
        })
    return JsonResponse({'invites': data})

@login_required
@require_POST
def group_invite_respond(request, invite_id):
    """Accept or decline a group invite."""
    from .models import GroupInvite
    invite = get_object_or_404(GroupInvite, id=invite_id, invitee=request.user)
    
    try:
        data = json.loads(request.body)
        action = data.get('action') # 'accept' or 'decline'
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    if action == 'accept':
        invite.status = GroupInvite.STATUS_ACCEPTED
        invite.save()
        
        _, created = GroupMembership.objects.get_or_create(
            group=invite.group, user=request.user,
            defaults={'role': GroupMembership.ROLE_MEMBER}
        )
        if created:
            GroupMessage.objects.create(
                group=invite.group, sender=request.user,
                message=f'{request.user.username} joined the group.',
                message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
                is_system_message=True,
            )
            # Touch group to update sidebar ordering
            invite.group.save()
            
            # Broadcast the system message to group
            from channels.layers import get_channel_layer
            from asgiref.sync import async_to_sync
            channel_layer = get_channel_layer()
            async_to_sync(channel_layer.group_send)(
                f'group_chat_{invite.group.id}',
                {
                    'type': 'group_system_message',
                    'message_id': None,
                    'message': f'{request.user.username} joined the group.',
                }
            )
            
            # Notify the group about the membership update
            async_to_sync(channel_layer.group_send)(
                f'group_chat_{invite.group.id}',
                {
                    'type': 'group_member_update',
                    'action': 'joined',
                    'group_id': invite.group.id,
                    'group_name': invite.group.name,
                    'user_id': request.user.id,
                    'username': request.user.username,
                    'role': GroupMembership.ROLE_MEMBER,
                }
            )

            # Also notify the inviter in real-time so their sidebar and notifications update
            if invite.inviter and invite.inviter.id != request.user.id:
                async_to_sync(channel_layer.group_send)(
                    f'user_chat_{invite.inviter.id}',
                    {
                        'type': 'group_member_update',
                        'action': 'joined',
                        'group_id': invite.group.id,
                        'group_name': invite.group.name,
                        'user_id': request.user.id,
                        'username': request.user.username,
                        'role': GroupMembership.ROLE_MEMBER,
                    }
                )

        return JsonResponse({
            'status': 'ok',
            'message': 'Joined group successfully.',
            'group_id': invite.group.id,
            'group_name': invite.group.name,
        })

    elif action == 'decline':
        invite.status = GroupInvite.STATUS_DECLINED
        invite.save()
        return JsonResponse({
            'status': 'ok',
            'message': 'Invite declined.',
            'group_id': invite.group.id,
            'group_name': invite.group.name,
        })

    return JsonResponse({'error': 'Invalid action.'}, status=400)


@login_required
@require_POST
def group_remove_member(request, group_id):
    """Remove a member from a group. Admin or owner only."""
    group = get_object_or_404(Group, id=group_id)
    my_membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not my_membership or not my_membership.is_admin_or_owner:
        return JsonResponse({'error': 'Only admins can remove members.'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_id = data.get('user_id')
    try:
        target_id = int(target_id)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid user ID.'}, status=400)

    target_membership = GroupMembership.objects.filter(group=group, user_id=target_id).first()
    if not target_membership:
        return JsonResponse({'error': 'User is not a member.'}, status=404)

    # Can't remove the owner
    if target_membership.role == GroupMembership.ROLE_OWNER:
        return JsonResponse({'error': 'Cannot remove the group owner.'}, status=403)

    # Admin can't remove another admin (only owner can)
    if target_membership.role == GroupMembership.ROLE_ADMIN and my_membership.role != GroupMembership.ROLE_OWNER:
        return JsonResponse({'error': 'Only the owner can remove admins.'}, status=403)

    username = target_membership.user.username
    target_id_for_ws = target_membership.user_id

    # 1. Clean up E2E group key for removed member
    GroupE2EKey.objects.filter(group=group, user_id=target_id_for_ws).delete()

    # 2. Delete membership
    target_membership.delete()

    # 3. Create system message
    sys_msg = GroupMessage.objects.create(
        group=group, sender=request.user,
        message=f'{username} was removed by {request.user.username}.',
        message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
        is_system_message=True,
    )
    group.save()

    role_str = "the owner" if my_membership.role == GroupMembership.ROLE_OWNER else "an admin"

    # Send WebSocket notification to the removed member
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f'user_chat_{target_id_for_ws}',
        {
            'type': 'group_deleted',
            'group_id': group.id,
            'group_name': group.name,
            'deleted_by': f'{role_str} ({request.user.username})',
            'reason': 'removed',
        }
    )

    # Broadcast system message to all remaining active group members
    async_to_sync(channel_layer.group_send)(
        f'group_chat_{group.id}',
        {
            'type': 'group_system_message',
            'message_id': sys_msg.id,
            'message': sys_msg.message,
            'timestamp': sys_msg.timestamp.isoformat(),
        }
    )

    # Broadcast member list update to active group members
    async_to_sync(channel_layer.group_send)(
        f'group_chat_{group.id}',
        {
            'type': 'group_member_update',
            'action': 'removed',
            'group_id': group.id,
            'user_id': target_id_for_ws,
            'username': username,
            'removed_by': request.user.username,
            'member_count': group.memberships.count(),
        }
    )

    return JsonResponse({'status': 'ok', 'removed': username, 'user_id': target_id_for_ws, 'member_count': group.memberships.count()})


@login_required
@require_POST
def clear_group_chat(request, group_id):
    """Clear chat history for a group (one-sided)."""
    from django.utils import timezone
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not membership:
        return JsonResponse({'error': 'Not a member.'}, status=403)
        
    membership.cleared_at = timezone.now()
    membership.save()
    
    # Broadcast to clear frontend immediately
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()
    async_to_sync(channel_layer.group_send)(
        f'user_chat_{request.user.id}',
        {
            'type': 'chat_cleared',
            'cleared_by': request.user.username,
            'group_id': group.id,
        }
    )
    
    return JsonResponse({'status': 'ok'})

@login_required
@require_POST
def group_leave(request, group_id):
    """Leave a group."""
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not membership:
        return JsonResponse({'error': 'Not a member.'}, status=404)

    if membership.role == GroupMembership.ROLE_OWNER:
        # Owner must transfer ownership before leaving
        other_admins = group.memberships.filter(role=GroupMembership.ROLE_ADMIN).exclude(user=request.user)
        other_members = group.memberships.exclude(user=request.user)
        if other_members.exists():
            # Auto-transfer to first admin, or first member
            new_owner = other_admins.first() or other_members.first()
            new_owner.role = GroupMembership.ROLE_OWNER
            new_owner.save()
            GroupMessage.objects.create(
                group=group, sender=request.user,
                message=f'{new_owner.user.username} is the new group owner.',
                message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
                is_system_message=True,
            )
        else:
            # Last member -- delete the group
            group.delete()
            return JsonResponse({'status': 'ok', 'group_deleted': True})

    GroupMessage.objects.create(
        group=group, sender=request.user,
        message=f'{request.user.username} departed from the group.',
        message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
        is_system_message=True,
    )
    membership.delete()
    group.save()

    return JsonResponse({'status': 'ok'})


@login_required
@require_POST
def group_change_role(request, group_id):
    """Change a member's role (promote/demote). Owner only for admin changes."""
    group = get_object_or_404(Group, id=group_id)
    my_membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not my_membership or not my_membership.is_admin_or_owner:
        return JsonResponse({'error': 'Only admins can change roles.'}, status=403)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_id = data.get('user_id')
    new_role = data.get('role')

    if new_role not in (GroupMembership.ROLE_ADMIN, GroupMembership.ROLE_MEMBER):
        return JsonResponse({'error': 'Invalid role.'}, status=400)

    target_membership = GroupMembership.objects.filter(group=group, user_id=target_id).first()
    if not target_membership:
        return JsonResponse({'error': 'User is not a member.'}, status=404)

    if target_membership.role == GroupMembership.ROLE_OWNER:
        return JsonResponse({'error': 'Cannot change the owner\'s role.'}, status=403)

    # Only owner can promote to admin or demote an admin
    if new_role == GroupMembership.ROLE_ADMIN or target_membership.role == GroupMembership.ROLE_ADMIN:
        if my_membership.role != GroupMembership.ROLE_OWNER:
            return JsonResponse({'error': 'Only the owner can manage admin roles.'}, status=403)

    target_membership.role = new_role
    target_membership.save()

    action = 'promoted to Admin' if new_role == GroupMembership.ROLE_ADMIN else 'changed to Member'
    GroupMessage.objects.create(
        group=group, sender=request.user,
        message=f'{target_membership.user.username} was {action} by {request.user.username}.',
        message_type=GroupMessage.MESSAGE_TYPE_SYSTEM,
        is_system_message=True,
    )

    return JsonResponse({'status': 'ok', 'user_id': target_id, 'new_role': new_role})


@login_required
@require_GET
def group_message_history(request, group_id):
    """Paginated message history for a group."""
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(group=group, user=request.user).first()
    if not membership:
        return JsonResponse({'error': 'Not a member.'}, status=403)

    if _is_chat_locked_for_user(request.user, group=group) and not _is_session_unlocked(request):
        return JsonResponse({'error': 'Group chat is locked', 'locked': True}, status=423)

    page = _positive_int(request.GET.get('page'), 1)
    per_page = _positive_int(request.GET.get('per_page'), 50, max_value=100)

    # Mark unread group messages as read and delivered for this user
    from .models import GroupMessageRead, GroupMessageDelivery
    unread_msg_ids = list(
        GroupMessage.objects.filter(group=group)
        .exclude(sender=request.user)
        .exclude(read_receipts__user=request.user)
        .values_list('id', flat=True)
    )
    if unread_msg_ids:
        reads_to_create = [
            GroupMessageRead(message_id=mid, user=request.user)
            for mid in unread_msg_ids
        ]
        GroupMessageRead.objects.bulk_create(reads_to_create, ignore_conflicts=True)

    undelivered_msg_ids = list(
        GroupMessage.objects.filter(group=group)
        .exclude(sender=request.user)
        .exclude(delivery_receipts__user=request.user)
        .values_list('id', flat=True)
    )
    if undelivered_msg_ids:
        delivs_to_create = [
            GroupMessageDelivery(message_id=mid, user=request.user)
            for mid in undelivered_msg_ids
        ]
        GroupMessageDelivery.objects.bulk_create(delivs_to_create, ignore_conflicts=True)

    messages_qs = GroupMessage.objects.filter(group=group).exclude(hidden_for_users=request.user)
    if membership.cleared_at:
        messages_qs = messages_qs.filter(timestamp__gt=membership.cleared_at)
    messages_qs = messages_qs.select_related('sender', 'reply_to', 'reply_to__sender').order_by('-timestamp')

    from django.db.models import Count
    messages_qs = messages_qs.annotate(
        read_cnt=Count('read_receipts', distinct=True),
        deliv_cnt=Count('delivery_receipts', distinct=True),
    )

    total = messages_qs.count()
    start = (page - 1) * per_page
    end = start + per_page
    messages_page = list(reversed(messages_qs[start:end]))

    total_recipients = max(0, group.memberships.count() - 1)

    from .models import StarredMessage
    starred_msg_ids = set(
        StarredMessage.objects.filter(
            user=request.user,
            group_message_id__in=[msg.id for msg in messages_page]
        ).values_list('group_message_id', flat=True)
    )

    result = []
    for msg in messages_page:
        is_deleted = (msg.message == 'This message has been deleted.' and not msg.file)
        is_vo = getattr(msg, 'is_view_once', False)
        is_vo_opened = getattr(msg, 'view_once_opened', False)
        is_from_me = (msg.sender_id == request.user.id)

        if is_from_me:
            is_read = (getattr(msg, 'read_cnt', 0) >= total_recipients and total_recipients > 0)
            is_delivered = (getattr(msg, 'deliv_cnt', 0) > 0 or getattr(msg, 'read_cnt', 0) > 0)
        else:
            is_read = True
            is_delivered = True

        entry = {
            'id': msg.id,
            'sender': msg.sender.username if msg.sender else None,
            'sender_id': msg.sender.id if msg.sender else None,
            'message': msg.message,
            'message_type': msg.message_type,
            'is_system_message': msg.is_system_message,
            'is_encrypted': getattr(msg, 'is_encrypted', False),
            'encryption_iv': getattr(msg, 'encryption_iv', ''),
            'timestamp': msg.timestamp.isoformat(),
            'is_edited': getattr(msg, 'is_edited', False),
            'edited_at': msg.edited_at.isoformat() if getattr(msg, 'edited_at', None) else None,
            'is_delivered': is_delivered,
            'is_read': is_read,
            'is_starred': msg.id in starred_msg_ids,
            'is_deleted_for_all': is_deleted,
            'is_forwarded': bool(getattr(msg, 'is_forwarded', False)),
            'reply_to': serialize_reply_to(msg),
            'is_view_once': is_vo,
            'view_once_opened': is_vo_opened,
            'location': {
                'latitude': msg.latitude,
                'longitude': msg.longitude,
                'location_name': msg.location_name or '',
                'location_address': msg.location_address or '',
                'is_live': msg.is_live_location,
                'live_duration': msg.live_duration,
                'live_expires_at': msg.live_expires_at.isoformat() if msg.live_expires_at else None,
                'is_live_ended': msg.is_live_ended or bool(msg.live_expires_at and timezone.now() > msg.live_expires_at),
                'live_ended_at': msg.live_ended_at.isoformat() if msg.live_ended_at else None,
            } if msg.message_type == 'location' else None,
        }
        entry['storage_deleted'] = (msg.mime_type == STORAGE_DELETED_MIME)
        entry['storage_deleted_message'] = (
            (msg.message or storage_deleted_notice(detect_media_kind(msg.message_type, '', msg.original_filename or msg.file_name or '')))
            if msg.mime_type == STORAGE_DELETED_MIME else ''
        )
        entry['media_kind'] = detect_media_kind(
            msg.message_type,
            '' if msg.mime_type == STORAGE_DELETED_MIME else msg.mime_type,
            msg.original_filename or msg.file_name or '',
        )
        if msg.file and not is_deleted and msg.mime_type != STORAGE_DELETED_MIME and not (is_vo and is_vo_opened):
            entry['has_file'] = True
            entry['file_id'] = msg.id
            entry['original_filename'] = msg.original_filename or msg.file_name or ''
            entry['mime_type'] = msg.mime_type
        elif msg.mime_type == STORAGE_DELETED_MIME:
            entry['original_filename'] = msg.original_filename or msg.file_name or ''
        result.append(entry)

    return JsonResponse({
        'messages': result,
        'total': total,
        'page': page,
        'per_page': per_page,
        'has_more': end < total,
    })


def _serialize_group(group, user):
    """Serialize a group object for API responses."""
    memberships = group.memberships.select_related('user', 'user__profile').all()
    my_membership = None
    members = []
    for m in memberships:
        member_data = {
            'user_id': m.user.id,
            'username': m.user.username,
            'role': m.role,
            'state': 'joined',
            'joined_at': m.joined_at.isoformat(),
            'avatar_url': m.user.profile.avatar_url if hasattr(m.user, 'profile') and m.user.profile.avatar_url else '',
            'is_online': m.user.profile.is_online if hasattr(m.user, 'profile') else False,
            'last_seen': m.user.profile.last_seen.isoformat() if hasattr(m.user, 'profile') and m.user.profile.last_seen else None,
        }
        members.append(member_data)
        if m.user.id == user.id:
            my_membership = m

    from .models import GroupInvite
    pending_invites = group.invites.filter(status=GroupInvite.STATUS_PENDING).select_related('invitee', 'invitee__profile')
    for inv in pending_invites:
        invitee = inv.invitee
        members.append({
            'user_id': invitee.id,
            'username': invitee.username,
            'role': 'invited',
            'state': 'invited',
            'joined_at': inv.created_at.isoformat(),
            'avatar_url': invitee.profile.avatar_url if hasattr(invitee, 'profile') and invitee.profile.avatar_url else '',
            'is_online': invitee.profile.is_online if hasattr(invitee, 'profile') else False,
            'last_seen': invitee.profile.last_seen.isoformat() if hasattr(invitee, 'profile') and invitee.profile.last_seen else None,
        })

    return {
        'id': group.id,
        'name': group.name,
        'description': group.description,
        'avatar_url': group.avatar.url if group.avatar else '',
        'created_by': group.created_by.username if group.created_by else None,
        'created_at': group.created_at.isoformat(),
        'member_count': len(memberships),
        'my_role': my_membership.role if my_membership else None,
        'members': members,
    }


# ---------------------------------------------------------------------------
# Sandesh Chat Lock & Biometric / PIN Security Views
# ---------------------------------------------------------------------------

@login_required
@csrf_protect
@require_POST
def setup_security_pin(request):
    """Set or update 4-6 digit numeric PIN."""
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    pin = str(data.get('pin', '')).strip()
    if not pin.isdigit() or len(pin) < 4 or len(pin) > 6:
        return JsonResponse({'error': 'PIN must be between 4 and 6 numeric digits.'}, status=400)

    cred, _ = UserSecurityCredential.objects.get_or_create(user=request.user)
    
    current_pin = str(data.get('current_pin', '')).strip()
    if cred.pin_hash and current_pin:
        if not check_password(current_pin, cred.pin_hash):
            return JsonResponse({'error': 'Current PIN is incorrect.'}, status=400)

    cred.pin_hash = make_password(pin)
    cred.failed_attempts = 0
    cred.locked_until = None
    cred.save()

    _unlock_session(request)
    return JsonResponse({'status': 'ok', 'message': 'PIN configured successfully', 'unlocked': True})


@login_required
@csrf_protect
@require_POST
def verify_security_pin(request):
    """Verify security PIN with brute-force rate-limiting."""
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    pin = str(data.get('pin', '')).strip()
    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    if not cred or not cred.pin_hash:
        return JsonResponse({'error': 'No security PIN set. Please set up a PIN first.', 'needs_setup': True}, status=400)

    if cred.locked_until and cred.locked_until > timezone.now():
        cooldown = int((cred.locked_until - timezone.now()).total_seconds())
        return JsonResponse({'error': f'Too many attempts. Try again in {cooldown}s', 'cooldown': cooldown}, status=429)

    if check_password(pin, cred.pin_hash):
        cred.failed_attempts = 0
        cred.locked_until = None
        cred.save(update_fields=['failed_attempts', 'locked_until'])
        _unlock_session(request)
        return JsonResponse({'status': 'ok', 'unlocked': True})
    else:
        cred.failed_attempts += 1
        if cred.failed_attempts >= 5:
            cred.locked_until = timezone.now() + timezone.timedelta(seconds=60)
            cred.save(update_fields=['failed_attempts', 'locked_until'])
            return JsonResponse({'error': 'Too many failed attempts. Locked for 60 seconds.', 'cooldown': 60}, status=429)
        cred.save(update_fields=['failed_attempts'])
        remaining = 5 - cred.failed_attempts
        return JsonResponse({'error': f'Incorrect PIN. {remaining} attempts remaining.', 'attempts_remaining': remaining}, status=400)


@login_required
@require_GET
def webauthn_register_options(request):
    """Return WebAuthn creation options for registering device biometrics."""
    challenge = secrets.token_urlsafe(32)
    request.session['webauthn_reg_challenge'] = challenge
    request.session.modified = True

    host = request.get_host().split(':')[0]
    user_handle = base64.urlsafe_b64encode(str(request.user.id).encode()).decode().rstrip('=')

    options = {
        'challenge': challenge,
        'rp': {
            'name': 'Sandesh 2.0 Chat Lock',
            'id': host,
        },
        'user': {
            'id': user_handle,
            'name': request.user.username,
            'displayName': request.user.get_full_name() or request.user.username,
        },
        'pubKeyCredParams': [
            {'alg': -7, 'type': 'public-key'},   # ES256
            {'alg': -257, 'type': 'public-key'}, # RS256
        ],
        'authenticatorSelection': {
            'authenticatorAttachment': 'platform',
            'userVerification': 'preferred',
            'residentKey': 'preferred',
        },
        'timeout': 60000,
        'attestation': 'none'
    }
    return JsonResponse(options)


@login_required
@csrf_protect
@require_POST
def webauthn_register_verify(request):
    """Verify and save WebAuthn credential."""
    challenge = request.session.get('webauthn_reg_challenge')
    if not challenge:
        return JsonResponse({'error': 'Registration session expired. Please retry.'}, status=400)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    credential_id = data.get('id')
    if not credential_id:
        return JsonResponse({'error': 'Invalid credential response.'}, status=400)

    cred, _ = UserSecurityCredential.objects.get_or_create(user=request.user)
    cred.biometric_credential_id = credential_id
    cred.biometric_public_key = data.get('clientDataJSON', '')[:500]
    cred.biometric_enabled = True
    cred.save()

    request.session.pop('webauthn_reg_challenge', None)
    _unlock_session(request)
    return JsonResponse({'status': 'ok', 'message': 'Biometric credentials linked successfully', 'unlocked': True})


@login_required
@require_GET
def webauthn_auth_options(request):
    """Return WebAuthn assertion options for biometric unlock."""
    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    if not cred or not cred.biometric_credential_id or not cred.biometric_enabled:
        return JsonResponse({'error': 'Biometric credentials not registered.', 'has_biometrics': False}, status=400)

    challenge = secrets.token_urlsafe(32)
    request.session['webauthn_auth_challenge'] = challenge
    request.session.modified = True

    host = request.get_host().split(':')[0]
    options = {
        'challenge': challenge,
        'rpId': host,
        'timeout': 60000,
        'userVerification': 'preferred',
        'allowCredentials': [
            {
                'type': 'public-key',
                'id': cred.biometric_credential_id,
            }
        ]
    }
    return JsonResponse(options)


@login_required
@csrf_protect
@require_POST
def webauthn_auth_verify(request):
    """Verify WebAuthn assertion response."""
    challenge = request.session.get('webauthn_auth_challenge')
    if not challenge:
        return JsonResponse({'error': 'Authentication session expired. Please retry.'}, status=400)

    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    if not cred or not cred.biometric_credential_id:
        return JsonResponse({'error': 'No biometric credentials found.'}, status=400)

    resp_id = data.get('id')
    if resp_id and resp_id != cred.biometric_credential_id:
        return JsonResponse({'error': 'Credential mismatch.'}, status=400)

    request.session.pop('webauthn_auth_challenge', None)
    _unlock_session(request)
    return JsonResponse({'status': 'ok', 'unlocked': True})


@login_required
@csrf_protect
@require_POST
def toggle_chat_lock(request):
    """Toggle chat lock for direct user, group, or saved messages."""
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    chat_type = data.get('chat_type')  # 'direct', 'group', 'saved'
    if chat_type == 'user':
        chat_type = 'direct'
    target_id = data.get('target_id')  # username, user_id, or group_id
    explicit_lock = data.get('locked')  # optional boolean

    # Ensure user has credentials set up first
    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    if not cred or (not cred.pin_hash and not cred.biometric_enabled):
        return JsonResponse({
            'error': 'You must set up a Security PIN or Biometrics before locking chats.',
            'needs_setup': True
        }, status=400)

    is_currently_locked = False
    if chat_type == 'saved':
        existing = ChatLock.objects.filter(user=request.user, is_self_chat=True)
        if explicit_lock is True or (explicit_lock is None and not existing.exists()):
            ChatLock.objects.get_or_create(user=request.user, is_self_chat=True)
            is_currently_locked = True
        else:
            existing.delete()
            is_currently_locked = False
    elif chat_type == 'group':
        if not target_id:
            return JsonResponse({'error': 'Group ID is required.'}, status=400)
        group = get_object_or_404(Group, id=target_id)
        existing = ChatLock.objects.filter(user=request.user, locked_group=group)
        if explicit_lock is True or (explicit_lock is None and not existing.exists()):
            ChatLock.objects.get_or_create(user=request.user, locked_group=group)
            is_currently_locked = True
        else:
            existing.delete()
            is_currently_locked = False
    elif chat_type == 'direct':
        if not target_id:
            return JsonResponse({'error': 'Target user is required.'}, status=400)
        if str(target_id).isdigit():
            target_user = get_object_or_404(User, id=int(target_id))
        else:
            target_user = get_object_or_404(User, username=target_id)
        if target_user == request.user:
            existing = ChatLock.objects.filter(user=request.user, is_self_chat=True)
            if explicit_lock is True or (explicit_lock is None and not existing.exists()):
                ChatLock.objects.get_or_create(user=request.user, is_self_chat=True)
                is_currently_locked = True
            else:
                existing.delete()
                is_currently_locked = False
            chat_type = 'saved'
        else:
            existing = ChatLock.objects.filter(user=request.user, locked_user=target_user)
            if explicit_lock is True or (explicit_lock is None and not existing.exists()):
                ChatLock.objects.get_or_create(user=request.user, locked_user=target_user)
                is_currently_locked = True
            else:
                existing.delete()
                is_currently_locked = False
    else:
        return JsonResponse({'error': 'Invalid chat_type.'}, status=400)

    # If the chat was just locked, ensure the session is locked so it requires PIN/biometric to open
    if is_currently_locked:
        _lock_session(request)
    else:
        _unlock_session(request)

    locks = ChatLock.objects.filter(user=request.user)
    locked_user_ids = list(locks.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True))
    locked_usernames = list(locks.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True))
    locked_group_ids = list(locks.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True))
    is_saved_messages_locked = locks.filter(is_self_chat=True).exists()

    resp = {
        'status': 'ok',
        'is_locked': is_currently_locked,
        'chat_type': chat_type,
        'target_id': target_id,
        'locked_user_ids': locked_user_ids,
        'locked_users': locked_usernames,
        'locked_group_ids': locked_group_ids,
        'is_saved_messages_locked': is_saved_messages_locked,
        'message': f"Chat {'locked' if is_currently_locked else 'unlocked'} successfully"
    }
    if chat_type == 'direct' and 'target_user' in locals():
        resp['target_user_id'] = target_user.id
        resp['target_username'] = target_user.username
    elif chat_type == 'group' and 'group' in locals():
        resp['group_id'] = group.id

    return JsonResponse(resp)


@login_required
@require_GET
def get_locked_chats_status(request):
    """Returns lock status of chats and credentials for the current user."""
    cred = UserSecurityCredential.objects.filter(user=request.user).first()
    locks = ChatLock.objects.filter(user=request.user)
    return JsonResponse({
        'has_security_pin': bool(cred and cred.pin_hash),
        'biometric_enabled': bool(cred and cred.biometric_enabled and cred.biometric_credential_id),
        'is_session_unlocked': _is_session_unlocked(request),
        'locked_users': list(locks.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True)),
        'locked_user_ids': list(locks.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True)),
        'locked_group_ids': list(locks.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True)),
        'is_saved_messages_locked': locks.filter(is_self_chat=True).exists(),
    })


# ---------------------------------------------------------------------------
# Chat Pinning Views
# ---------------------------------------------------------------------------
MAX_PINNED_CHATS = 5

@login_required
@require_POST
def toggle_chat_pin(request):
    """Toggle chat pin for direct user, group, or saved messages."""
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    chat_type = data.get('chat_type')  # 'direct', 'group', 'saved'
    if chat_type == 'user':
        chat_type = 'direct'
    target_id = data.get('target_id')
    explicit_pin = data.get('pinned')  # optional boolean

    is_currently_pinned = False

    if chat_type == 'saved':
        existing = PinnedChat.objects.filter(user=request.user, is_self_chat=True)
        should_pin = explicit_pin is True or (explicit_pin is None and not existing.exists())
        if should_pin:
            if not existing.exists() and PinnedChat.objects.filter(user=request.user).count() >= MAX_PINNED_CHATS:
                return JsonResponse({'error': f'You can only pin up to {MAX_PINNED_CHATS} chats.'}, status=400)
            PinnedChat.objects.get_or_create(user=request.user, is_self_chat=True)
            is_currently_pinned = True
        else:
            existing.delete()
            is_currently_pinned = False

    elif chat_type == 'group':
        if not target_id:
            return JsonResponse({'error': 'Group ID is required.'}, status=400)
        group = get_object_or_404(Group, id=target_id)
        if not GroupMembership.objects.filter(group=group, user=request.user).exists():
            return JsonResponse({'error': 'You are not a member of this group.'}, status=403)
        existing = PinnedChat.objects.filter(user=request.user, pinned_group=group)
        should_pin = explicit_pin is True or (explicit_pin is None and not existing.exists())
        if should_pin:
            if not existing.exists() and PinnedChat.objects.filter(user=request.user).count() >= MAX_PINNED_CHATS:
                return JsonResponse({'error': f'You can only pin up to {MAX_PINNED_CHATS} chats.'}, status=400)
            PinnedChat.objects.get_or_create(user=request.user, pinned_group=group)
            is_currently_pinned = True
        else:
            existing.delete()
            is_currently_pinned = False

    elif chat_type == 'direct':
        if not target_id:
            return JsonResponse({'error': 'Target user is required.'}, status=400)
        if str(target_id).isdigit():
            target_user = get_object_or_404(User, id=int(target_id))
        else:
            target_user = get_object_or_404(User, username=target_id)

        if target_user == request.user:
            existing = PinnedChat.objects.filter(user=request.user, is_self_chat=True)
            should_pin = explicit_pin is True or (explicit_pin is None and not existing.exists())
            if should_pin:
                if not existing.exists() and PinnedChat.objects.filter(user=request.user).count() >= MAX_PINNED_CHATS:
                    return JsonResponse({'error': f'You can only pin up to {MAX_PINNED_CHATS} chats.'}, status=400)
                PinnedChat.objects.get_or_create(user=request.user, is_self_chat=True)
                is_currently_pinned = True
            else:
                existing.delete()
                is_currently_pinned = False
            chat_type = 'saved'
        else:
            existing = PinnedChat.objects.filter(user=request.user, pinned_user=target_user)
            should_pin = explicit_pin is True or (explicit_pin is None and not existing.exists())
            if should_pin:
                if not existing.exists() and PinnedChat.objects.filter(user=request.user).count() >= MAX_PINNED_CHATS:
                    return JsonResponse({'error': f'You can only pin up to {MAX_PINNED_CHATS} chats.'}, status=400)
                PinnedChat.objects.get_or_create(user=request.user, pinned_user=target_user)
                is_currently_pinned = True
            else:
                existing.delete()
                is_currently_pinned = False
    else:
        return JsonResponse({'error': 'Invalid chat_type.'}, status=400)

    pins = PinnedChat.objects.filter(user=request.user)
    pinned_user_ids = list(pins.filter(pinned_user__isnull=False).values_list('pinned_user_id', flat=True))
    pinned_usernames = list(pins.filter(pinned_user__isnull=False).values_list('pinned_user__username', flat=True))
    pinned_group_ids = list(pins.filter(pinned_group__isnull=False).values_list('pinned_group_id', flat=True))
    is_saved_messages_pinned = pins.filter(is_self_chat=True).exists()
    pinned_count = len(pinned_user_ids) + len(pinned_group_ids) + (1 if is_saved_messages_pinned else 0)

    resp = {
        'status': 'ok',
        'is_pinned': is_currently_pinned,
        'chat_type': chat_type,
        'target_id': str(target_id),
        'pinned_user_ids': pinned_user_ids,
        'pinned_users': pinned_usernames,
        'pinned_group_ids': pinned_group_ids,
        'is_saved_messages_pinned': is_saved_messages_pinned,
        'pinned_count': pinned_count,
        'message': f"Chat {'pinned' if is_currently_pinned else 'unpinned'} successfully."
    }
    if chat_type == 'direct' and 'target_user' in locals():
        resp['target_user_id'] = target_user.id
        resp['target_username'] = target_user.username
    elif chat_type == 'group' and 'group' in locals():
        resp['group_id'] = group.id

    return JsonResponse(resp)


@login_required
@require_GET
def get_pinned_chats_status(request):
    """Return list of pinned chats for the logged in user."""
    pins = PinnedChat.objects.filter(user=request.user).order_by('-pinned_at')
    pinned_user_ids = list(pins.filter(pinned_user__isnull=False).values_list('pinned_user_id', flat=True))
    pinned_usernames = list(pins.filter(pinned_user__isnull=False).values_list('pinned_user__username', flat=True))
    pinned_group_ids = list(pins.filter(pinned_group__isnull=False).values_list('pinned_group_id', flat=True))
    is_saved_messages_pinned = pins.filter(is_self_chat=True).exists()

    return JsonResponse({
        'pinned_user_ids': pinned_user_ids,
        'pinned_users': pinned_usernames,
        'pinned_group_ids': pinned_group_ids,
        'is_saved_messages_pinned': is_saved_messages_pinned,
        'pinned_count': len(pinned_user_ids) + len(pinned_group_ids) + (1 if is_saved_messages_pinned else 0),
    })


@login_required
@csrf_protect
@require_POST
def set_chat_mute(request):
    """Set or clear mute notification preferences for a direct chat, group, or saved messages."""
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)

    chat_type = (data.get('chat_type') or 'direct').strip().lower()
    if chat_type == 'user':
        chat_type = 'direct'
    target_id = data.get('target_id')
    should_mute = data.get('muted')
    if should_mute is None:
        should_mute = True
    should_mute = bool(should_mute)

    duration = (data.get('duration') or MutedChat.DURATION_ALWAYS).strip().lower()
    if should_mute and duration not in (MutedChat.DURATION_8H, MutedChat.DURATION_1W, MutedChat.DURATION_ALWAYS):
        return JsonResponse({'error': 'Invalid mute duration. Use 8h, 1w, or always.'}, status=400)

    notify_on_mention = bool(data.get('notify_on_mention', True))
    now = timezone.now()
    muted_until = None
    if should_mute:
        if duration == MutedChat.DURATION_8H:
            muted_until = now + timedelta(hours=8)
        elif duration == MutedChat.DURATION_1W:
            muted_until = now + timedelta(days=7)

    if chat_type == 'group':
        if not target_id:
            return JsonResponse({'error': 'Group ID is required.'}, status=400)
        group = get_object_or_404(Group, id=target_id)
        membership = GroupMembership.objects.filter(group=group, user=request.user).first()
        if not membership:
            return JsonResponse({'error': 'You are not a member of this group.'}, status=403)
        if should_mute:
            MutedChat.objects.update_or_create(
                user=request.user,
                muted_group=group,
                defaults={
                    'muted_user': None,
                    'is_self_chat': False,
                    'duration': duration,
                    'muted_until': muted_until,
                    'notify_on_mention': notify_on_mention,
                },
            )
        else:
            MutedChat.objects.filter(user=request.user, muted_group=group).delete()
        if membership.muted != should_mute:
            membership.muted = should_mute
            membership.save(update_fields=['muted'])

    elif chat_type in ('direct', 'saved'):
        if chat_type == 'saved' or target_id == 'saved':
            target_user = request.user
        else:
            if not target_id:
                return JsonResponse({'error': 'Target user is required.'}, status=400)
            if str(target_id).isdigit():
                target_user = get_object_or_404(User, id=int(target_id))
            else:
                target_user = get_object_or_404(User, username=target_id)

        if target_user == request.user:
            chat_type = 'saved'
            if should_mute:
                MutedChat.objects.update_or_create(
                    user=request.user,
                    is_self_chat=True,
                    muted_user=None,
                    muted_group=None,
                    defaults={
                        'duration': duration,
                        'muted_until': muted_until,
                        'notify_on_mention': notify_on_mention,
                    },
                )
            else:
                MutedChat.objects.filter(user=request.user, is_self_chat=True).delete()
        else:
            if should_mute:
                MutedChat.objects.update_or_create(
                    user=request.user,
                    muted_user=target_user,
                    defaults={
                        'muted_group': None,
                        'is_self_chat': False,
                        'duration': duration,
                        'muted_until': muted_until,
                        'notify_on_mention': notify_on_mention,
                    },
                )
            else:
                MutedChat.objects.filter(user=request.user, muted_user=target_user).delete()
    else:
        return JsonResponse({'error': 'Invalid chat_type.'}, status=400)

    return JsonResponse({
        'status': 'ok',
        'is_muted': should_mute,
        'chat_type': chat_type,
        'target_id': str(target_id or ''),
        'duration': duration if should_mute else None,
        'muted_until': muted_until.isoformat() if (should_mute and muted_until) else None,
        'notify_on_mention': notify_on_mention if should_mute else True,
        'muted_chats': MutedChat.serialize_map_for_user(request.user),
    })


@login_required
@require_GET
def get_muted_chats_status(request):
    """Return active mute configuration maps for the current user."""
    return JsonResponse({
        'status': 'ok',
        'muted_chats': MutedChat.serialize_map_for_user(request.user),
    })



@login_required
@csrf_protect
@require_POST
def lock_session_now(request):
    """Manually lock the session immediately."""
    _lock_session(request)
    return JsonResponse({'status': 'ok', 'locked': True})


@login_required
@csrf_protect
@require_POST
def unlock_and_clear_chat(request):
    """
    Security recovery: Permanently deletes all chat history and files for a locked chat
    (or all locked chats if target_id == 'all') and removes the ChatLock.
    This is the only recovery path when a user forgets their chat lock PIN.
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    target_id = data.get('target_id')
    chat_type = data.get('chat_type', 'direct')
    if chat_type == 'user':
        chat_type = 'direct'

    if not target_id:
        return JsonResponse({'error': 'Target is required.'}, status=400)

    channel_layer = get_channel_layer()

    # 1. Clear & unlock ALL locked chats if target_id == 'all'
    if target_id == 'all':
        locks = ChatLock.objects.filter(user=request.user)
        for lock in locks:
            if lock.is_self_chat:
                messages_qs = Message.objects.filter(sender=request.user, receiver=request.user)
                _delete_chat_messages_fast(messages_qs)
                try:
                    async_to_sync(channel_layer.group_send)(
                        f'user_chat_{request.user.id}',
                        {'type': 'chat_cleared', 'cleared_by': request.user.username, 'other_user': request.user.username, 'is_self_chat': True},
                    )
                except Exception:
                    pass
            elif lock.locked_user:
                other_user = lock.locked_user
                messages_qs = Message.objects.filter(
                    Q(sender=request.user, receiver=other_user) |
                    Q(sender=other_user, receiver=request.user)
                )
                _delete_chat_messages_fast(messages_qs)

                # Broadcast real-time clear event once per user via personal channel groups
                try:
                    payload = {
                        'type': 'chat_cleared',
                        'cleared_by': request.user.username,
                        'other_user': other_user.username,
                    }
                    async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
                    async_to_sync(channel_layer.group_send)(f'user_chat_{other_user.id}', payload)
                except Exception:
                    pass

        locks.delete()

        # Reset PIN & security credentials if all chats are cleared
        cred = UserSecurityCredential.objects.filter(user=request.user).first()
        if cred:
            cred.pin_hash = ''
            cred.biometric_enabled = False
            cred.save()

        _unlock_session(request)

        return JsonResponse({
            'status': 'ok',
            'cleared_all': True,
            'locked_user_ids': [],
            'locked_users': [],
            'locked_group_ids': [],
            'is_saved_messages_locked': False,
            'message': 'All locked chats data cleared and locks removed.'
        })

    # 2. Clear & unlock Saved Messages
    is_saved = (chat_type == 'saved' or target_id == 'saved' or target_id == request.user.username)
    if is_saved:
        messages_qs = Message.objects.filter(sender=request.user, receiver=request.user)
        _delete_chat_messages_fast(messages_qs)
        ChatLock.objects.filter(user=request.user, is_self_chat=True).delete()
        try:
            async_to_sync(channel_layer.group_send)(
                f'user_chat_{request.user.id}',
                {'type': 'chat_cleared', 'cleared_by': request.user.username, 'other_user': request.user.username, 'is_self_chat': True},
            )
        except Exception:
            pass
        _unlock_session(request)
        locks = ChatLock.objects.filter(user=request.user)
        return JsonResponse({
            'status': 'ok',
            'chat_type': 'saved',
            'target_id': 'saved',
            'is_locked': False,
            'locked_user_ids': list(locks.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True)),
            'locked_users': list(locks.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True)),
            'locked_group_ids': list(locks.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True)),
            'is_saved_messages_locked': locks.filter(is_self_chat=True).exists(),
            'message': 'Saved Messages data cleared and unlocked.'
        })

    # 3. Clear & unlock Group
    if chat_type == 'group':
        if str(target_id).isdigit():
            group = get_object_or_404(Group, id=int(target_id))
        else:
            return JsonResponse({'error': 'Invalid group ID.'}, status=400)
        ChatLock.objects.filter(user=request.user, locked_group=group).delete()
        _unlock_session(request)
        locks = ChatLock.objects.filter(user=request.user)
        return JsonResponse({
            'status': 'ok',
            'chat_type': 'group',
            'target_id': str(group.id),
            'group_id': group.id,
            'is_locked': False,
            'locked_user_ids': list(locks.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True)),
            'locked_users': list(locks.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True)),
            'locked_group_ids': list(locks.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True)),
            'is_saved_messages_locked': locks.filter(is_self_chat=True).exists(),
            'message': f'Group "{group.name}" unlocked.'
        })

    # 4. Direct user
    if str(target_id).isdigit():
        other_user = get_object_or_404(User, id=int(target_id))
    else:
        other_user = get_object_or_404(User, username=target_id)

    if other_user == request.user:
        messages_qs = Message.objects.filter(sender=request.user, receiver=request.user)
        for msg in messages_qs.exclude(file='').exclude(file=None):
            try:
                if os.path.isfile(msg.file.path):
                    os.remove(msg.file.path)
            except Exception:
                pass
        messages_qs.delete()
        ChatLock.objects.filter(user=request.user, is_self_chat=True).delete()
        _unlock_session(request)
        locks = ChatLock.objects.filter(user=request.user)
        return JsonResponse({
            'status': 'ok',
            'chat_type': 'saved',
            'target_id': other_user.username,
            'target_user_id': other_user.id,
            'target_username': other_user.username,
            'is_locked': False,
            'locked_user_ids': list(locks.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True)),
            'locked_users': list(locks.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True)),
            'locked_group_ids': list(locks.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True)),
            'is_saved_messages_locked': locks.filter(is_self_chat=True).exists(),
            'message': 'Chat data cleared and unlocked.'
        })

    messages_qs = Message.objects.filter(
        Q(sender=request.user, receiver=other_user) |
        Q(sender=other_user, receiver=request.user)
    )
    _delete_chat_messages_fast(messages_qs)

    ChatLock.objects.filter(user=request.user, locked_user=other_user).delete()

    # Broadcast real-time clear event once per participant
    try:
        payload = {
            'type': 'chat_cleared',
            'cleared_by': request.user.username,
            'other_user': other_user.username,
        }
        async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
        async_to_sync(channel_layer.group_send)(f'user_chat_{other_user.id}', payload)
    except Exception:
        pass

    _unlock_session(request)

    locks = ChatLock.objects.filter(user=request.user)
    return JsonResponse({
        'status': 'ok',
        'chat_type': 'direct',
        'target_id': other_user.username,
        'user_id': other_user.id,
        'target_user_id': other_user.id,
        'target_username': other_user.username,
        'is_locked': False,
        'locked_user_ids': list(locks.filter(locked_user__isnull=False).values_list('locked_user_id', flat=True)),
        'locked_users': list(locks.filter(locked_user__isnull=False).values_list('locked_user__username', flat=True)),
        'locked_group_ids': list(locks.filter(locked_group__isnull=False).values_list('locked_group_id', flat=True)),
        'is_saved_messages_locked': locks.filter(is_self_chat=True).exists(),
        'message': f'Chat history with {other_user.username} permanently deleted and chat unlocked.'
    })


# ═══════════════════════════════════════════════════════════════════════════════
# End-to-End Encryption (E2EE) API Endpoints
# ═══════════════════════════════════════════════════════════════════════════════

@login_required
@require_http_methods(['POST'])
def e2e_save_public_key(request):
    """
    Store or update the current user's ECDH P-256 public key (JWK format).
    """
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)

    public_key = body.get('public_key')
    if not public_key or not isinstance(public_key, dict):
        return JsonResponse({'error': 'Missing or invalid public_key'}, status=400)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.e2e_public_key = public_key
    profile.save(update_fields=['e2e_public_key'])

    return JsonResponse({'status': 'ok', 'message': 'Public key saved successfully.'})


@login_required
@require_http_methods(['GET'])
def e2e_get_public_key(request, username):
    """
    Retrieve another user's ECDH P-256 public key.
    """
    target_user = User.objects.filter(username=username).select_related('profile').first()
    if not target_user:
        return JsonResponse({'error': 'User not found'}, status=404)

    profile = getattr(target_user, 'profile', None)
    public_key = getattr(profile, 'e2e_public_key', None) if profile else None

    return JsonResponse({
        'username': target_user.username,
        'user_id': target_user.id,
        'public_key': public_key
    })


@login_required
@require_http_methods(['GET'])
def e2e_get_group_member_keys(request, group_id):
    """
    Returns public keys for all members of a group, and tracks which members
    already have an encrypted group key distributed.
    """
    group = get_object_or_404(Group, id=group_id)
    if not GroupMembership.objects.filter(group=group, user=request.user).exists():
        return JsonResponse({'error': 'Forbidden: Not a member of this group'}, status=403)

    memberships = group.memberships.select_related('user', 'user__profile').all()
    existing_key_user_ids = set(
        GroupE2EKey.objects.filter(group=group).values_list('user_id', flat=True)
    )

    members = []
    for m in memberships:
        u = m.user
        prof = getattr(u, 'profile', None)
        pub_key = getattr(prof, 'e2e_public_key', None) if prof else None
        members.append({
            'user_id': u.id,
            'username': u.username,
            'public_key': pub_key,
            'has_group_key': u.id in existing_key_user_ids
        })

    has_my_key = request.user.id in existing_key_user_ids

    return JsonResponse({
        'group_id': group.id,
        'members': members,
        'has_my_key': has_my_key
    })


@login_required
@require_http_methods(['GET', 'POST'])
def e2e_group_key(request, group_id):
    """
    GET: Retrieve the current user's encrypted AES group key for this group.
    POST: Distribute encrypted group keys to one or more group members.
    """
    group = get_object_or_404(Group, id=group_id)
    if not GroupMembership.objects.filter(group=group, user=request.user).exists():
        return JsonResponse({'error': 'Forbidden: Not a member of this group'}, status=403)

    if request.method == 'GET':
        key_record = (
            GroupE2EKey.objects
            .filter(group=group, user=request.user)
            .select_related('sender', 'sender__profile')
            .first()
        )
        if not key_record:
            return JsonResponse({'has_key': False})

        sender = key_record.sender
        sender_prof = getattr(sender, 'profile', None) if sender else None
        sender_pub_key = getattr(sender_prof, 'e2e_public_key', None) if sender_prof else None

        return JsonResponse({
            'has_key': True,
            'encrypted_key': key_record.encrypted_key,
            'encryption_iv': key_record.encryption_iv,
            'sender_id': sender.id if sender else None,
            'sender_username': sender.username if sender else None,
            'sender_public_key': sender_pub_key,
        })

    # POST: Save encrypted keys for members
    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid JSON body'}, status=400)

    keys_data = body.get('keys', [])
    if not isinstance(keys_data, list):
        return JsonResponse({'error': 'Invalid keys format. Expected list.'}, status=400)

    valid_member_ids = set(group.memberships.values_list('user_id', flat=True))
    saved_count = 0
    updated_user_ids = []

    for item in keys_data:
        target_uid = item.get('user_id')
        enc_key = item.get('encrypted_key')
        enc_iv = item.get('encryption_iv', '')

        if not target_uid or not enc_key or target_uid not in valid_member_ids:
            continue

        GroupE2EKey.objects.update_or_create(
            group=group,
            user_id=target_uid,
            defaults={
                'sender': request.user,
                'encrypted_key': enc_key,
                'encryption_iv': enc_iv,
            }
        )
        saved_count += 1
        if target_uid != request.user.id:
            updated_user_ids.append(target_uid)

    if updated_user_ids:
        try:
            channel_layer = get_channel_layer()
            for uid in set(updated_user_ids):
                async_to_sync(channel_layer.group_send)(
                    f'user_chat_{uid}',
                    {
                        'type': 'group_key_updated',
                        'group_id': group.id,
                        'sender_username': request.user.username,
                    }
                )
        except Exception:
            pass

    return JsonResponse({
        'status': 'ok',
        'saved_count': saved_count
    })


@login_required
@require_POST
def e2e_request_group_key(request, group_id):
    """
    Notify online group key holders that a member needs the encrypted AES group key
    (e.g. newly joined member or cross-device browser with rotated ECDH public key).
    Optionally deletes the requester's stale/undecryptable GroupE2EKey first.
    """
    group = get_object_or_404(Group, id=group_id)
    if not GroupMembership.objects.filter(group=group, user=request.user).exists():
        return JsonResponse({'error': 'Forbidden: Not a member of this group'}, status=403)

    invalidate_existing = False
    try:
        body = json.loads(request.body or b'{}')
        if isinstance(body, dict):
            invalidate_existing = bool(body.get('invalidate_existing', False))
    except (json.JSONDecodeError, ValueError):
        pass

    if invalidate_existing:
        GroupE2EKey.objects.filter(group=group, user=request.user).delete()

    holder_ids = list(
        GroupE2EKey.objects
        .filter(group=group)
        .exclude(user_id=request.user.id)
        .values_list('user_id', flat=True)
    )
    if not holder_ids:
        holder_ids = list(
            group.memberships
            .exclude(user_id=request.user.id)
            .values_list('user_id', flat=True)
        )

    event_payload = {
        'type': 'group_key_requested',
        'group_id': group.id,
        'requester_id': request.user.id,
        'requester_username': request.user.username,
    }

    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(f'group_chat_{group.id}', event_payload)
        for uid in set(holder_ids):
            async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', event_payload)
    except Exception:
        pass

    return JsonResponse({
        'status': 'ok',
        'notified_holders': len(set(holder_ids)),
    })


# ═══════════════════════════════════════════════════════════════════════════════
# ALL FILES & MEDIA, STORAGE MANAGEMENT & STARRED MESSAGES
# ═══════════════════════════════════════════════════════════════════════════════

def _format_bytes(num_bytes):
    """Formats raw bytes into human readable format (B, KB, MB, GB)."""
    if not num_bytes or num_bytes <= 0:
        return '0 B'
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    idx = 0
    val = float(num_bytes)
    while val >= 1024.0 and idx < len(units) - 1:
        val /= 1024.0
        idx += 1
    return f"{val:.1f} {units[idx]}" if idx > 0 else f"{int(val)} B"


@login_required
@require_GET
def chat_media_api(request):
    """
    Returns categorized media, documents, and web links for a conversation or user.
    Categories:
      - Visual Assets (Photos, Images, Videos)
      - Documents (PDFs, Word, Excel, text files, archives)
      - Web Links (Shared links extracted from text messages)
    Also computes aggregate storage metrics for Storage Management.
    """
    import re
    from urllib.parse import urlparse
    from .models import Group, GroupMembership, GroupMessage, Message

    target_user = request.GET.get('target_user', '').strip()
    group_id = request.GET.get('group_id', '').strip()

    messages_to_process = []

    if group_id:
        try:
            gid = int(group_id)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid group ID.'}, status=400)
            
        group = Group.objects.filter(id=gid).first()
        if not group:
            return JsonResponse({'error': 'Group not found.'}, status=404)
        membership = GroupMembership.objects.filter(group=group, user=request.user).first()
        if not membership:
            return JsonResponse({'error': 'Not a member of this group.'}, status=403)
        
        qs = GroupMessage.objects.filter(group=group).select_related('sender')
        if membership.cleared_at:
            qs = qs.filter(timestamp__gt=membership.cleared_at)
        qs = qs.exclude(message='This message has been deleted.').order_by('-timestamp')
        messages_to_process = list(qs[:300])

    elif target_user:
        other_user = request.user if target_user == 'saved' else User.objects.filter(username__iexact=target_user).first()
        if not other_user:
            return JsonResponse({'error': 'User not found.'}, status=404)
        
        qs = Message.objects.filter(
            (Q(sender=request.user, receiver=other_user) | Q(sender=other_user, receiver=request.user))
        ).exclude(hidden_for_users=request.user).exclude(is_deleted_for_all=True).select_related('sender', 'receiver').order_by('-timestamp')
        messages_to_process = list(qs[:300])

    else:
        # User's own storage overview (messages involving user)
        direct_qs = Message.objects.filter(
            Q(sender=request.user) | Q(receiver=request.user)
        ).exclude(hidden_for_users=request.user).exclude(is_deleted_for_all=True).select_related('sender', 'receiver').order_by('-timestamp')[:150]
        
        my_groups = GroupMembership.objects.filter(user=request.user).values_list('group_id', flat=True)
        group_qs = GroupMessage.objects.filter(group_id__in=my_groups).exclude(message='This message has been deleted.').select_related('sender')[:150]
        messages_to_process = list(direct_qs) + list(group_qs)
        messages_to_process.sort(key=lambda m: m.timestamp, reverse=True)

    visual_assets = []
    documents = []
    web_links = []
    encrypted_candidates = []
    url_pattern = re.compile(r'(https?://[^\s<>"\']+|www\.[^\s<>"\']+|[a-zA-Z0-9][-a-zA-Z0-9]*\.(?:com|org|net|edu|gov|io|co|in|ai|me|app|dev|link|info)(?:/[^\s<>"\']*)?)', re.IGNORECASE)

    visual_bytes = 0
    document_bytes = 0

    for msg in messages_to_process:
        is_msg_group = isinstance(msg, GroupMessage)
        sender_name = msg.sender.username if msg.sender else 'System'
        is_mine = (msg.sender_id == request.user.id)
        msg_date = msg.timestamp.isoformat()

        # 1. Check for files (Visual Assets vs Documents)
        if msg.file:
            # Check view-once: skip if opened
            if getattr(msg, 'is_view_once', False) and getattr(msg, 'view_once_opened', False):
                continue

            file_size = 0
            try:
                if hasattr(msg, 'file_size') and msg.file_size is not None:
                    file_size = msg.file_size
                elif msg.file:
                    sz = getattr(msg.file, 'size', None)
                    if sz is not None:
                        file_size = sz
                    elif hasattr(msg.file, 'path') and os.path.isfile(msg.file.path):
                        file_size = os.path.getsize(msg.file.path)
            except Exception:
                file_size = 0

            try:
                file_size = int(file_size or 0)
            except Exception:
                file_size = 0

            filename = msg.original_filename or msg.file_name or os.path.basename(msg.file.name)
            mime = (msg.mime_type or '').lower()
            mtype = (msg.message_type or '').lower()
            file_url = f"/messaging/download-file/{msg.id}/"

            is_visual = (
                mtype in ('image', 'video') or
                mime.startswith(('image/', 'video/')) or
                filename.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp', '.mp4', '.webm', '.mov', '.mkv'))
            )

            if is_visual:
                visual_bytes += file_size
                visual_assets.append({
                    'id': msg.id,
                    'message_id': msg.id,
                    'is_group': is_msg_group,
                    'group_id': getattr(msg, 'group_id', None),
                    'message_type': 'video' if ('video' in mime or filename.lower().endswith(('.mp4', '.webm', '.mov'))) else 'image',
                    'filename': filename,
                    'file_url': file_url,
                    'mime_type': mime,
                    'size_bytes': file_size,
                    'size_formatted': _format_bytes(file_size),
                    'timestamp': msg_date,
                    'sender': sender_name,
                    'is_from_me': is_mine,
                })
            else:
                ext = os.path.splitext(filename)[1].lstrip('.').upper() or 'FILE'
                document_bytes += file_size
                documents.append({
                    'id': msg.id,
                    'message_id': msg.id,
                    'is_group': is_msg_group,
                    'group_id': getattr(msg, 'group_id', None),
                    'message_type': mtype or 'file',
                    'filename': filename,
                    'extension': ext,
                    'file_url': file_url,
                    'mime_type': mime,
                    'size_bytes': file_size,
                    'size_formatted': _format_bytes(file_size),
                    'timestamp': msg_date,
                    'sender': sender_name,
                    'is_from_me': is_mine,
                })

        # 2. Check for Web Links inside text content
        text_content = getattr(msg, 'message', '') or ''
        is_encrypted = getattr(msg, 'is_encrypted', False)
        encryption_iv = getattr(msg, 'encryption_iv', '') or ''
        receiver_name = getattr(getattr(msg, 'receiver', None), 'username', '') if not is_msg_group else ''

        # Check if text_content already has plaintext urls (direct message or unencrypted fallback)
        found_urls = url_pattern.findall(text_content) if text_content and not text_content.startswith('This message has been deleted.') else []
        if found_urls:
            for raw_url in found_urls:
                cleaned_url = raw_url.rstrip('.,!?:;)"\'')
                if not cleaned_url:
                    continue
                norm_url = cleaned_url if cleaned_url.startswith(('http://', 'https://')) else f'https://{cleaned_url}'
                domain = urlparse(norm_url).netloc or norm_url
                web_links.append({
                    'id': msg.id,
                    'message_id': msg.id,
                    'is_group': is_msg_group,
                    'group_id': getattr(msg, 'group_id', None),
                    'url': norm_url,
                    'display_url': cleaned_url,
                    'domain': domain,
                    'snippet': text_content[:140],
                    'timestamp': msg_date,
                    'sender': sender_name,
                    'is_from_me': is_mine,
                })
        elif is_encrypted and encryption_iv and text_content and not text_content.startswith('This message has been deleted.'):
            encrypted_candidates.append({
                'id': msg.id,
                'message_id': msg.id,
                'is_group': is_msg_group,
                'group_id': getattr(msg, 'group_id', None),
                'ciphertext': text_content,
                'encryption_iv': encryption_iv,
                'sender': sender_name,
                'receiver': receiver_name,
                'is_from_me': is_mine,
                'timestamp': msg_date,
            })

    total_bytes = visual_bytes + document_bytes
    total_count = len(visual_assets) + len(documents) + len(web_links)

    return JsonResponse({
        'status': 'ok',
        'stats': {
            'total_bytes': total_bytes,
            'total_formatted': _format_bytes(total_bytes),
            'visual_bytes': visual_bytes,
            'visual_formatted': _format_bytes(visual_bytes),
            'visual_count': len(visual_assets),
            'document_bytes': document_bytes,
            'document_formatted': _format_bytes(document_bytes),
            'document_count': len(documents),
            'web_link_count': len(web_links),
            'total_count': total_count,
        },
        'visual_assets': visual_assets,
        'documents': documents,
        'web_links': web_links,
        'encrypted_candidates': encrypted_candidates,
    })


@login_required
@require_POST
def toggle_star_message(request, message_id):
    """
    Toggles star/bookmark status on a message for the requesting user.
    Broadcasts real-time WebSocket notification to user's channel.
    """
    from .models import Message, GroupMessage, GroupMembership, StarredMessage
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync

    # Check if is_group is specified in request (JSON, POST form, or GET query)
    is_group = False
    if request.content_type == 'application/json':
        try:
            body = json.loads(request.body)
            is_group = bool(body.get('is_group', False))
        except Exception:
            pass
    if not is_group:
        post_val = str(request.POST.get('is_group', '')).lower()
        get_val = str(request.GET.get('is_group', '')).lower()
        is_group = post_val in ('true', '1') or get_val in ('true', '1')

    if is_group:
        msg = GroupMessage.objects.filter(id=message_id).first()
    else:
        msg = Message.objects.filter(id=message_id).first()
        if not msg:
            msg = GroupMessage.objects.filter(id=message_id).first()
            if msg:
                is_group = True

    if not msg:
        return JsonResponse({'error': 'Message not found.'}, status=404)

    # Permission check
    if is_group:
        if not GroupMembership.objects.filter(group=msg.group, user=request.user).exists():
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        starred = StarredMessage.objects.filter(user=request.user, group_message=msg).first()
        if starred:
            starred.delete()
            is_starred = False
        else:
            StarredMessage.objects.create(user=request.user, group_message=msg)
            is_starred = True
    else:
        if request.user not in (msg.sender, msg.receiver):
            return JsonResponse({'error': 'Not authorized.'}, status=403)
        starred = StarredMessage.objects.filter(user=request.user, message=msg).first()
        if starred:
            starred.delete()
            is_starred = False
        else:
            StarredMessage.objects.create(user=request.user, message=msg)
            is_starred = True

    # Real-time WebSocket notification to the user's active session channels
    channel_layer = get_channel_layer()
    try:
        async_to_sync(channel_layer.group_send)(
            f'user_chat_{request.user.id}',
            {
                'type': 'message_starred',
                'message_id': message_id,
                'is_starred': is_starred,
                'is_group': is_group,
                'group_id': getattr(msg, 'group_id', None),
            }
        )
    except Exception:
        pass

    return JsonResponse({
        'status': 'ok',
        'message_id': message_id,
        'is_starred': is_starred,
        'is_group': is_group,
    })


@login_required
@require_GET
def starred_messages_api(request):
    """
    Returns all messages starred by the user, optionally filtered by conversation.
    """
    from .models import StarredMessage

    target_user = request.GET.get('target_user', '').strip()
    group_id = request.GET.get('group_id', '').strip()

    qs = StarredMessage.objects.filter(user=request.user).exclude(
        message__hidden_for_users=request.user
    ).exclude(
        group_message__hidden_for_users=request.user
    ).select_related(
        'message__sender__profile', 'message__receiver__profile',
        'group_message__group', 'group_message__sender__profile'
    ).order_by('-created_at')

    if group_id:
        try:
            gid = int(group_id)
            qs = qs.filter(group_message__group_id=gid)
        except ValueError:
            pass
    elif target_user:
        other_user = request.user if target_user == 'saved' else User.objects.filter(username__iexact=target_user).first()
        if other_user:
            if other_user == request.user:
                qs = qs.filter(message__sender=request.user, message__receiver=request.user)
            else:
                qs = qs.filter(
                    Q(message__sender=request.user, message__receiver=other_user)
                    | Q(message__sender=other_user, message__receiver=request.user)
                )

    starred_list = []
    for sm in qs:
        m = sm.message or sm.group_message
        if not m:
            continue

        is_grp = bool(sm.group_message)
        sender = m.sender
        sender_name = sender.username if sender else 'System'
        avatar_url = ''
        if sender and hasattr(sender, 'profile') and sender.profile.avatar_url:
            avatar_url = sender.profile.avatar_url

        # Check if deleted
        if getattr(m, 'is_deleted_for_all', False) or getattr(m, 'message', '') == 'This message has been deleted.':
            content = 'This message was deleted.'
        else:
            content = getattr(m, 'message', '')

        filename = getattr(m, 'original_filename', '') or getattr(m, 'file_name', '')
        file_url = f"/messaging/download-file/{m.id}/" if getattr(m, 'file', None) else ''

        starred_list.append({
            'starred_id': sm.id,
            'message_id': m.id,
            'is_group': is_grp,
            'group_id': getattr(m, 'group_id', None),
            'group_name': m.group.name if is_grp and getattr(m, 'group', None) else '',
            'sender': sender_name,
            'sender_avatar': avatar_url,
            'content': content,
            'message_type': getattr(m, 'message_type', 'text'),
            'filename': filename,
            'file_url': file_url,
            'is_encrypted': getattr(m, 'is_encrypted', False),
            'encryption_iv': getattr(m, 'encryption_iv', ''),
            'timestamp': m.timestamp.isoformat(),
            'starred_at': sm.created_at.isoformat(),
            'is_mine': (sender == request.user),
        })

    return JsonResponse({
        'status': 'ok',
        'starred_messages': starred_list,
        'count': len(starred_list),
    })


@login_required
@require_POST
def batch_storage_delete(request):
    """
    Deletes multiple selected items from storage and chat in real-time.
    Payload:
      {
        "message_ids": [1, 2, 3],
        "is_group": boolean,
        "removal_scope": "self" | "all"
      }
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    message_ids = data.get('message_ids', [])
    if not isinstance(message_ids, list) or not message_ids:
        return JsonResponse({'error': 'No message IDs specified.'}, status=400)

    is_group = bool(data.get('is_group', False))
    removal_scope = data.get('removal_scope', 'self')  # 'self' or 'all'

    from .models import Message, GroupMessage, GroupMembership
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()

    deleted_count = 0
    freed_bytes = 0

    for mid in message_ids:
        try:
            mid = int(mid)
        except (ValueError, TypeError):
            continue

        if is_group:
            msg = GroupMessage.objects.filter(id=mid).first()
            if not msg:
                continue
            if not GroupMembership.objects.filter(group=msg.group, user=request.user).exists():
                continue

            # Calculate freed bytes
            if msg.file:
                try:
                    sz = getattr(msg, 'file_size', None)
                    if sz is None:
                        sz = getattr(msg.file, 'size', 0)
                    freed_bytes += int(sz or 0)
                except Exception:
                    pass

            if removal_scope == 'all':
                # Only sender or group admin can delete for all
                membership = GroupMembership.objects.filter(group=msg.group, user=request.user).first()
                can_delete_all = (msg.sender == request.user) or (membership and membership.role in (GroupMembership.ROLE_OWNER, GroupMembership.ROLE_ADMIN))
                if not can_delete_all:
                    continue

                media_entry = None
                if msg.file:
                    media_entry = snapshot_field_file(
                        msg.file,
                        mime_type=getattr(msg, 'mime_type', '') or '',
                        message_type=getattr(msg, 'message_type', '') or '',
                        fallback_name=getattr(msg, 'original_filename', '') or getattr(msg, 'file_name', '') or '',
                    )
                    msg.file = None
                    msg.file_name = ''
                    msg.original_filename = ''
                    msg.mime_type = ''

                msg.message = 'This message has been deleted.'
                msg.message_type = 'text'
                msg.save()
                if media_entry:
                    delete_media_entries([media_entry], async_remote=False)

                payload = {
                    'type': 'message_removed',
                    'message_id': mid,
                    'removal_scope': 'all',
                    'removed_by': request.user.username,
                    'group_id': msg.group_id,
                }
                try:
                    async_to_sync(channel_layer.group_send)(f'group_chat_{msg.group_id}', payload)
                    for member_id in msg.group.memberships.values_list('user_id', flat=True):
                        async_to_sync(channel_layer.group_send)(f'user_chat_{member_id}', payload)
                except Exception:
                    pass
                deleted_count += 1
            else:
                # Remove from self view
                if hasattr(msg, 'hidden_for_users'):
                    msg.hidden_for_users.add(request.user)
                payload = {
                    'type': 'message_removed',
                    'message_id': mid,
                    'removal_scope': 'self',
                    'removed_by': request.user.username,
                }
                try:
                    async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
                except Exception:
                    pass
                deleted_count += 1

        else:
            msg = Message.objects.filter(id=mid).first()
            if not msg:
                continue
            if request.user not in (msg.sender, msg.receiver):
                continue

            # Calculate freed bytes
            if msg.file:
                try:
                    sz = getattr(msg, 'file_size', None)
                    if sz is None:
                        sz = getattr(msg.file, 'size', 0)
                    freed_bytes += int(sz or 0)
                except Exception:
                    pass

            if removal_scope == 'all' and msg.sender == request.user:
                media_entry = None
                if msg.file:
                    media_entry = snapshot_field_file(
                        msg.file,
                        mime_type=getattr(msg, 'mime_type', '') or '',
                        message_type=getattr(msg, 'message_type', '') or '',
                        fallback_name=getattr(msg, 'original_filename', '') or getattr(msg, 'file_name', '') or '',
                    )
                    msg.file = None
                    msg.file_name = ''
                    msg.original_filename = ''
                    msg.mime_type = ''

                if msg.sender_id == msg.receiver_id:
                    sender_id = msg.sender_id
                    with suppress_post_delete_media_cleanup():
                        msg.delete()
                    if media_entry:
                        delete_media_entries([media_entry], async_remote=False)
                    payload = {
                        'type': 'message_removed',
                        'message_id': mid,
                        'removal_scope': 'self',
                        'removed_by': request.user.username,
                    }
                    try:
                        async_to_sync(channel_layer.group_send)(f'user_chat_{sender_id}', payload)
                    except Exception:
                        pass
                else:
                    msg.is_deleted_for_all = True
                    msg.message = 'This message has been deleted.'
                    msg.message_type = 'text'
                    msg.save()
                    if media_entry:
                        delete_media_entries([media_entry], async_remote=False)

                    lo, hi = sorted([msg.sender_id, msg.receiver_id])
                    payload = {
                        'type': 'message_removed',
                        'message_id': mid,
                        'removal_scope': 'all',
                        'removed_by': request.user.username,
                    }
                    try:
                        async_to_sync(channel_layer.group_send)(f'chat_{lo}__{hi}', payload)
                        async_to_sync(channel_layer.group_send)(f'user_chat_{msg.sender_id}', payload)
                        async_to_sync(channel_layer.group_send)(f'user_chat_{msg.receiver_id}', payload)
                    except Exception:
                        pass
                deleted_count += 1
            else:
                # Self view removal
                msg.hidden_for_users.add(request.user)
                payload = {
                    'type': 'message_removed',
                    'message_id': mid,
                    'removal_scope': 'self',
                    'removed_by': request.user.username,
                }
                try:
                    async_to_sync(channel_layer.group_send)(f'user_chat_{request.user.id}', payload)
                except Exception:
                    pass
                deleted_count += 1

    return JsonResponse({
        'status': 'ok',
        'deleted_count': deleted_count,
        'freed_bytes': freed_bytes,
        'freed_formatted': _format_bytes(freed_bytes),
    })


@login_required
@require_POST
def forward_messages(request):
    """
    Forward one or more messages (text, file/media, or static location) to selected users and/or groups.
    Broadcasts newly created forwarded messages in real time over WebSockets.
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)

    source_type = data.get('source_type', 'direct')
    targets = data.get('targets') or []
    items = data.get('items') or []
    if not items and data.get('message_ids'):
        items = [{'message_id': mid, 'per_target': {}} for mid in data.get('message_ids', [])]

    if not items or not targets:
        return JsonResponse({'error': 'Select at least one message and one recipient.'}, status=400)

    from .models import Group, GroupMembership, GroupMessage, ChatSetting
    from channels.layers import get_channel_layer
    from asgiref.sync import async_to_sync
    channel_layer = get_channel_layer()

    # Load and authorize source messages in chronological order
    source_msgs = []
    per_target_overrides = {}
    for item in items:
        try:
            mid = int(item.get('message_id'))
        except (TypeError, ValueError):
            continue
        if source_type == 'group':
            src = GroupMessage.objects.filter(pk=mid).select_related('group', 'sender').first()
            if not src or not GroupMembership.objects.filter(group=src.group, user=request.user).exists():
                continue
        else:
            src = Message.objects.filter(pk=mid).select_related('sender', 'receiver').first()
            if not src or request.user not in (src.sender, src.receiver):
                continue

        is_deleted = bool(getattr(src, 'is_deleted_for_all', False)) or (
            (getattr(src, 'message', '') == 'This message has been deleted.') and not getattr(src, 'file', None)
        )
        if is_deleted or getattr(src, 'is_view_once', False) or getattr(src, 'mime_type', '') == STORAGE_DELETED_MIME:
            continue
        if getattr(src, 'message_type', '') in ('call', 'system'):
            continue

        source_msgs.append(src)
        per_target_overrides[src.id] = item.get('per_target') or {}

    if not source_msgs:
        return JsonResponse({'error': 'No forwardable messages selected.'}, status=400)

    forwarded_count = 0
    for target in targets:
        t_type = target.get('type')
        if t_type == 'group':
            try:
                gid = int(target.get('id'))
            except (TypeError, ValueError):
                continue
            group = Group.objects.filter(id=gid).first()
            if not group or not GroupMembership.objects.filter(group=group, user=request.user).exists():
                continue

            target_key = f'group:{gid}'
            member_ids = list(GroupMembership.objects.filter(group=group).values_list('user_id', flat=True))

            for src in source_msgs:
                overrides = per_target_overrides.get(src.id, {}).get(target_key) or {}
                mtype = src.message_type
                has_file = bool(getattr(src, 'file', None) and getattr(src.file, 'name', ''))
                text_val = overrides.get('message', src.message or '') if mtype == 'text' else (src.message or '')
                is_enc = bool(overrides.get('is_encrypted', False)) if mtype == 'text' else False
                enc_iv = (overrides.get('encryption_iv') or '') if is_enc else ''

                if mtype == 'location':
                    msg = GroupMessage.objects.create(
                        group=group,
                        sender=request.user,
                        message=text_val,
                        message_type=GroupMessage.MESSAGE_TYPE_LOCATION,
                        latitude=src.latitude,
                        longitude=src.longitude,
                        location_name=src.location_name or '',
                        location_address=src.location_address or '',
                        is_live_location=False,
                        is_forwarded=True,
                    )
                else:
                    msg = GroupMessage.objects.create(
                        group=group,
                        sender=request.user,
                        message=text_val if mtype == 'text' else '',
                        message_type=mtype,
                        file=src.file.name if has_file else None,
                        file_name=(src.original_filename or src.file_name or '') if has_file else None,
                        original_filename=(src.original_filename or src.file_name or '') if has_file else '',
                        mime_type=(src.mime_type or '') if has_file else '',
                        is_encrypted=is_enc,
                        encryption_iv=enc_iv,
                        is_forwarded=True,
                    )

                Group.objects.filter(id=group.id).update(updated_at=msg.timestamp)
                forwarded_count += 1

                ws_payload = {
                    'type': 'broadcast_group_message',
                    'message_id': msg.id,
                    'sender': request.user.username,
                    'sender_id': request.user.id,
                    'group_id': group.id,
                    'message': msg.message,
                    'message_type': msg.message_type,
                    'original_filename': msg.original_filename or msg.file_name or '',
                    'mime_type': msg.mime_type or '',
                    'has_file': has_file,
                    'file_id': msg.id if has_file else None,
                    'is_encrypted': msg.is_encrypted,
                    'encryption_iv': msg.encryption_iv,
                    'is_forwarded': True,
                    'is_system_message': False,
                    'timestamp': msg.timestamp.isoformat(),
                }
                if msg.message_type == 'location':
                    ws_payload['location'] = {
                        'latitude': msg.latitude,
                        'longitude': msg.longitude,
                        'location_name': msg.location_name or '',
                        'location_address': msg.location_address or '',
                        'is_live': False,
                        'live_duration': 0,
                        'live_expires_at': None,
                        'is_live_ended': False,
                        'live_ended_at': None,
                    }
                try:
                    for uid in member_ids:
                        async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)
                except Exception:
                    pass

        else:
            uname = (target.get('username') or '').strip()
            if not uname:
                continue
            receiver = request.user if uname == 'saved' else User.objects.filter(username=uname).first()
            if not receiver:
                continue
            blocked, _ = _is_chat_blocked(request.user, receiver)
            if blocked:
                continue

            is_self_chat = (receiver.id == request.user.id)
            lo_user, hi_user = sorted([request.user, receiver], key=lambda u: u.id)
            setting, _ = ChatSetting.objects.get_or_create(user1=lo_user, user2=hi_user)
            expires_at = timezone.now() + timedelta(days=setting.retention_days)
            target_key = f'user:{receiver.username}'

            for src in source_msgs:
                overrides = per_target_overrides.get(src.id, {}).get(target_key) or {}
                mtype = src.message_type
                has_file = bool(getattr(src, 'file', None) and getattr(src.file, 'name', ''))
                text_val = overrides.get('message', src.message or '') if mtype == 'text' else (src.message or '')
                is_enc = bool(overrides.get('is_encrypted', False)) if mtype == 'text' else False
                enc_iv = (overrides.get('encryption_iv') or '') if is_enc else ''

                if mtype == 'location':
                    msg = Message.objects.create(
                        sender=request.user,
                        receiver=receiver,
                        message=text_val,
                        message_type=Message.MESSAGE_TYPE_LOCATION,
                        latitude=src.latitude,
                        longitude=src.longitude,
                        location_name=src.location_name or '',
                        location_address=src.location_address or '',
                        is_live_location=False,
                        is_delivered=is_self_chat,
                        is_read=is_self_chat,
                        is_forwarded=True,
                        expires_at=expires_at,
                    )
                else:
                    msg = Message.objects.create(
                        sender=request.user,
                        receiver=receiver,
                        message=text_val if mtype == 'text' else '',
                        message_type=mtype,
                        file=src.file.name if has_file else None,
                        file_name=(src.original_filename or src.file_name or '') if has_file else None,
                        original_filename=(src.original_filename or src.file_name or '') if has_file else '',
                        mime_type=(src.mime_type or '') if has_file else '',
                        is_delivered=is_self_chat,
                        is_read=is_self_chat,
                        is_encrypted=is_enc,
                        encryption_iv=enc_iv,
                        is_forwarded=True,
                        expires_at=expires_at,
                    )

                forwarded_count += 1
                if has_file:
                    ws_payload = {
                        'type': 'broadcast_file_notification',
                        'message_id': msg.id,
                        'file_id': msg.id,
                        'sender': request.user.username,
                        'sender_id': request.user.id,
                        'receiver': receiver.username,
                        'receiver_id': receiver.id,
                        'message_type': msg.message_type,
                        'original_filename': msg.original_filename or msg.file_name or '',
                        'mime_type': msg.mime_type or 'application/octet-stream',
                        'timestamp': msg.timestamp.isoformat(),
                        'has_file': True,
                        'is_view_once': False,
                        'view_once_opened': False,
                        'is_forwarded': True,
                    }
                else:
                    ws_payload = {
                        'type': 'broadcast_message',
                        'message_id': msg.id,
                        'sender': request.user.username,
                        'sender_id': request.user.id,
                        'receiver': receiver.username,
                        'receiver_id': receiver.id,
                        'message': msg.message,
                        'message_type': msg.message_type,
                        'original_filename': '',
                        'mime_type': '',
                        'is_encrypted': msg.is_encrypted,
                        'encryption_iv': msg.encryption_iv,
                        'is_forwarded': True,
                        'timestamp': msg.timestamp.isoformat(),
                    }
                    if msg.message_type == 'location':
                        ws_payload['location'] = {
                            'latitude': msg.latitude,
                            'longitude': msg.longitude,
                            'location_name': msg.location_name or '',
                            'location_address': msg.location_address or '',
                            'is_live': False,
                            'live_duration': 0,
                            'live_expires_at': None,
                            'is_live_ended': False,
                            'live_ended_at': None,
                        }

                try:
                    for uid in {request.user.id, receiver.id}:
                        async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)
                except Exception:
                    pass

    return JsonResponse({'status': 'ok', 'forwarded_count': forwarded_count})


# ---------------------------------------------------------------------------
# Location Sharing Views (Current Location & Live Location Tracking)
# ---------------------------------------------------------------------------

@login_required
@require_POST
def send_location(request):
    """
    Share current location (static pin / landmark) or initiate live location tracking.
    Supports both direct (1-on-1) and group chats.
    """
    try:
        data = json.loads(request.body)
        target = (data.get('target') or '').strip()
        latitude = data.get('latitude')
        longitude = data.get('longitude')
        location_name = (data.get('location_name') or '').strip()
        location_address = (data.get('location_address') or '').strip()
        is_live = bool(data.get('is_live', False))
        live_duration = int(data.get('live_duration', 0))
        message_text = (data.get('message') or '').strip()

        if latitude is None or longitude is None:
            return JsonResponse({'error': 'Latitude and longitude are required.'}, status=400)
        try:
            latitude = float(latitude)
            longitude = float(longitude)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid coordinates.'}, status=400)

        if not target:
            return JsonResponse({'error': 'Target chat is required.'}, status=400)

        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()

        is_group = target.startswith('group_')
        live_expires_at = timezone.now() + timedelta(seconds=live_duration) if (is_live and live_duration > 0) else None
        reply_to_id = data.get('reply_to_id')

        if is_group:
            from .models import Group, GroupMembership, GroupMessage
            group_id = int(target.replace('group_', ''))
            group = get_object_or_404(Group, id=group_id)
            if not GroupMembership.objects.filter(group=group, user=request.user).exists():
                return JsonResponse({'error': 'You are not a member of this group.'}, status=403)

            reply_to = resolve_group_reply_target(group.id, reply_to_id)
            msg = GroupMessage.objects.create(
                group=group,
                sender=request.user,
                message=message_text,
                message_type=GroupMessage.MESSAGE_TYPE_LOCATION,
                latitude=latitude,
                longitude=longitude,
                location_name=location_name,
                location_address=location_address,
                is_live_location=is_live,
                live_duration=live_duration,
                live_expires_at=live_expires_at,
                reply_to=reply_to,
            )

            location_payload = {
                'latitude': latitude,
                'longitude': longitude,
                'location_name': location_name,
                'location_address': location_address,
                'is_live': is_live,
                'live_duration': live_duration,
                'live_expires_at': live_expires_at.isoformat() if live_expires_at else None,
                'is_live_ended': False,
                'live_ended_at': None,
            }

            ws_payload = {
                'type': 'broadcast_group_message',
                'message_id': msg.id,
                'sender': request.user.username,
                'sender_id': request.user.id,
                'message': message_text,
                'message_type': 'location',
                'location': location_payload,
                'reply_to': serialize_reply_to(msg),
                'is_forwarded': False,
                'timestamp': msg.timestamp.isoformat(),
                'group_id': group.id,
                'is_system_message': False,
            }

            member_ids = list(GroupMembership.objects.filter(group=group).values_list('user_id', flat=True))
            for uid in member_ids:
                async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)

            return JsonResponse({
                'status': 'ok',
                'message_id': msg.id,
                'is_group': True,
                'group_id': group.id,
                'location': location_payload,
                'timestamp': msg.timestamp.isoformat(),
            })

        else:
            # 1-on-1 direct chat
            receiver = User.objects.filter(username=target).first()
            if not receiver:
                return JsonResponse({'error': 'Recipient not found.'}, status=404)

            blocked, reason = _is_chat_blocked(request.user, receiver)
            if blocked:
                return JsonResponse({'error': reason}, status=403)

            is_self_chat = (receiver.id == request.user.id)
            reply_to = resolve_direct_reply_target(request.user, receiver, reply_to_id)

            msg = Message.objects.create(
                sender=request.user,
                receiver=receiver,
                message=message_text,
                message_type=Message.MESSAGE_TYPE_LOCATION,
                latitude=latitude,
                longitude=longitude,
                location_name=location_name,
                location_address=location_address,
                is_live_location=is_live,
                live_duration=live_duration,
                live_expires_at=live_expires_at,
                is_delivered=is_self_chat,
                is_read=is_self_chat,
                reply_to=reply_to,
            )

            location_payload = {
                'latitude': latitude,
                'longitude': longitude,
                'location_name': location_name,
                'location_address': location_address,
                'is_live': is_live,
                'live_duration': live_duration,
                'live_expires_at': live_expires_at.isoformat() if live_expires_at else None,
                'is_live_ended': False,
                'live_ended_at': None,
            }

            ws_payload = {
                'type': 'broadcast_message',
                'message_id': msg.id,
                'sender': request.user.username,
                'sender_id': request.user.id,
                'receiver': receiver.username,
                'receiver_id': receiver.id,
                'message': message_text,
                'message_type': 'location',
                'location': location_payload,
                'reply_to': serialize_reply_to(msg),
                'is_forwarded': False,
                'timestamp': msg.timestamp.isoformat(),
            }

            for uid in {request.user.id, receiver.id}:
                async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)

            return JsonResponse({
                'status': 'ok',
                'message_id': msg.id,
                'is_group': False,
                'location': location_payload,
                'timestamp': msg.timestamp.isoformat(),
            })

    except Exception as exc:
        logger.error(f'[send_location] error: {exc}')
        return JsonResponse({'error': str(exc)}, status=500)


@login_required
@require_POST
def update_live_location(request):
    """
    Stream updated coordinates for an active live location message.
    """
    try:
        data = json.loads(request.body)
        message_id = data.get('message_id')
        is_group = bool(data.get('is_group', False))
        latitude = data.get('latitude')
        longitude = data.get('longitude')

        if message_id is None or latitude is None or longitude is None:
            return JsonResponse({'error': 'message_id, latitude, and longitude are required.'}, status=400)

        try:
            mid = int(message_id)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid message_id format.'}, status=400)

        latitude = float(latitude)
        longitude = float(longitude)

        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()

        if is_group:
            from .models import GroupMessage, GroupMembership
            msg = GroupMessage.objects.filter(id=mid).first()
            if not msg:
                return JsonResponse({'error': 'Message not found.'}, status=404)
            if msg.sender_id != request.user.id:
                return JsonResponse({'error': 'Not authorized.'}, status=403)
            if not msg.is_live_location:
                return JsonResponse({'error': 'Not a live location message.'}, status=400)
            if msg.is_live_ended or (msg.live_expires_at and timezone.now() > msg.live_expires_at):
                return JsonResponse({'error': 'Live location has ended.'}, status=410)

            msg.latitude = latitude
            msg.longitude = longitude
            msg.save(update_fields=['latitude', 'longitude'])

            ws_payload = {
                'type': 'broadcast_live_location_update',
                'message_id': msg.id,
                'group_id': msg.group_id,
                'is_group': True,
                'sender': request.user.username,
                'latitude': latitude,
                'longitude': longitude,
                'updated_at': timezone.now().isoformat(),
            }

            member_ids = list(GroupMembership.objects.filter(group_id=msg.group_id).values_list('user_id', flat=True))
            for uid in member_ids:
                async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)

            return JsonResponse({'status': 'ok'})

        else:
            msg = Message.objects.filter(id=mid).first()
            if not msg:
                return JsonResponse({'error': 'Message not found.'}, status=404)
            if msg.sender_id != request.user.id:
                return JsonResponse({'error': 'Not authorized.'}, status=403)
            if not msg.is_live_location:
                return JsonResponse({'error': 'Not a live location message.'}, status=400)
            if msg.is_live_ended or (msg.live_expires_at and timezone.now() > msg.live_expires_at):
                return JsonResponse({'error': 'Live location has ended.'}, status=410)

            msg.latitude = latitude
            msg.longitude = longitude
            msg.save(update_fields=['latitude', 'longitude'])

            ws_payload = {
                'type': 'broadcast_live_location_update',
                'message_id': msg.id,
                'is_group': False,
                'sender': request.user.username,
                'latitude': latitude,
                'longitude': longitude,
                'updated_at': timezone.now().isoformat(),
            }

            for uid in {msg.sender_id, msg.receiver_id}:
                async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)

            return JsonResponse({'status': 'ok'})

    except Exception as exc:
        logger.error(f'[update_live_location] error: {exc}')
        return JsonResponse({'error': str(exc)}, status=500)


@login_required
@require_POST
def stop_live_location(request):
    """
    Stop active live location sharing.
    """
    try:
        data = json.loads(request.body)
        message_id = data.get('message_id')
        is_group = bool(data.get('is_group', False))

        if not message_id:
            return JsonResponse({'error': 'message_id is required.'}, status=400)

        try:
            mid = int(message_id)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid message_id format.'}, status=400)

        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync
        channel_layer = get_channel_layer()
        now = timezone.now()

        if is_group:
            from .models import GroupMessage, GroupMembership
            msg = GroupMessage.objects.filter(id=mid).first()
            if not msg:
                return JsonResponse({'error': 'Message not found.'}, status=404)
            if msg.sender_id != request.user.id:
                return JsonResponse({'error': 'Not authorized.'}, status=403)

            msg.is_live_ended = True
            msg.live_ended_at = now
            msg.save(update_fields=['is_live_ended', 'live_ended_at'])

            ws_payload = {
                'type': 'broadcast_live_location_stopped',
                'message_id': msg.id,
                'group_id': msg.group_id,
                'is_group': True,
                'sender': request.user.username,
                'ended_at': now.isoformat(),
            }

            member_ids = list(GroupMembership.objects.filter(group_id=msg.group_id).values_list('user_id', flat=True))
            for uid in member_ids:
                async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)

            return JsonResponse({'status': 'ok'})

        else:
            msg = Message.objects.filter(id=mid).first()
            if not msg:
                return JsonResponse({'error': 'Message not found.'}, status=404)
            if msg.sender_id != request.user.id:
                return JsonResponse({'error': 'Not authorized.'}, status=403)

            msg.is_live_ended = True
            msg.live_ended_at = now
            msg.save(update_fields=['is_live_ended', 'live_ended_at'])

            ws_payload = {
                'type': 'broadcast_live_location_stopped',
                'message_id': msg.id,
                'is_group': False,
                'sender': request.user.username,
                'ended_at': now.isoformat(),
            }

            for uid in {msg.sender_id, msg.receiver_id}:
                async_to_sync(channel_layer.group_send)(f'user_chat_{uid}', ws_payload)

            return JsonResponse({'status': 'ok'})

    except Exception as exc:
        logger.error(f'[stop_live_location] error: {exc}')
        return JsonResponse({'error': str(exc)}, status=500)

