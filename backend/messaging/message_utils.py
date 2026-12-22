"""
Shared serialization and validation helpers for direct/group message replies and forwarding.
"""

from django.db.models import Q

from .media_cleanup import STORAGE_DELETED_MIME


def serialize_reply_to(msg_or_parent, *, is_direct_parent=False):
    """
    Serialize a parent Message or GroupMessage into a compact reply quote dictionary.
    Pass `msg_or_parent` (either the child message with `.reply_to`, or the parent directly
    when `is_direct_parent=True`).
    """
    parent = msg_or_parent if is_direct_parent else getattr(msg_or_parent, 'reply_to', None)
    if not parent:
        return None

    parent_msg = getattr(parent, 'message', '') or ''
    is_deleted = bool(getattr(parent, 'is_deleted_for_all', False)) or (
        parent_msg == 'This message has been deleted.' and not getattr(parent, 'file', None)
    )
    is_storage_deleted = getattr(parent, 'mime_type', '') == STORAGE_DELETED_MIME
    is_vo = bool(getattr(parent, 'is_view_once', False))
    is_vo_opened = bool(getattr(parent, 'view_once_opened', False))

    sender_user = getattr(parent, 'sender', None)
    sender_name = sender_user.username if sender_user else 'System'
    orig_name = getattr(parent, 'original_filename', '') or getattr(parent, 'file_name', '') or ''

    return {
        'id': parent.id,
        'sender': sender_name,
        'message_type': getattr(parent, 'message_type', 'text') or 'text',
        'message': '' if (is_deleted or is_storage_deleted or is_vo) else parent_msg,
        'original_filename': '' if (is_deleted or is_vo) else orig_name,
        'location_name': '' if is_deleted else (getattr(parent, 'location_name', '') or ''),
        'is_encrypted': bool(getattr(parent, 'is_encrypted', False)) and not is_deleted and not is_storage_deleted,
        'encryption_iv': (getattr(parent, 'encryption_iv', '') or '') if (not is_deleted and not is_storage_deleted) else '',
        'is_deleted_for_all': is_deleted,
        'storage_deleted': is_storage_deleted,
        'is_view_once': is_vo,
        'view_once_opened': is_vo_opened,
    }


def resolve_direct_reply_target(user_a, user_b, reply_to_id):
    """Return a parent Message verified to belong to the conversation between user_a and user_b."""
    if not reply_to_id:
        return None
    try:
        rid = int(reply_to_id)
    except (TypeError, ValueError):
        return None
    from .models import Message
    return (
        Message.objects
        .filter(
            Q(pk=rid) & (
                (Q(sender=user_a, receiver=user_b)) |
                (Q(sender=user_b, receiver=user_a))
            )
        )
        .select_related('sender')
        .first()
    )


def resolve_group_reply_target(group_id, reply_to_id):
    """Return a parent GroupMessage verified to belong to `group_id`."""
    if not reply_to_id or not group_id:
        return None
    try:
        rid = int(reply_to_id)
        gid = int(group_id)
    except (TypeError, ValueError):
        return None
    from .models import GroupMessage
    return (
        GroupMessage.objects
        .filter(pk=rid, group_id=gid)
        .select_related('sender')
        .first()
    )
