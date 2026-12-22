"""
Messaging WebSocket Consumers

Two consumers:
  1. ChatConsumer  -- real-time messaging
  2. SignalingConsumer -- WebRTC signaling for voice/video calls
"""

import json
import logging
import asyncio

from channels.generic.websocket import AsyncWebsocketConsumer
from channels.db import database_sync_to_async
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helper: canonical room name (alphabetically sorted usernames)
# ---------------------------------------------------------------------------
def room_name_for(user_a: str, user_b: str) -> str:
    return '__'.join(sorted([user_a, user_b]))


def room_name_for_ids(user_a_id: int, user_b_id: int) -> str:
    lo, hi = sorted([int(user_a_id), int(user_b_id)])
    return f"{lo}__{hi}"

_presence_tasks = set()

class ClerkWebSocketAuthMixin:
    """
    Shared authentication and revocation enforcement across all WebSocket consumers.
    Verifies Django + Clerk sessions on connect, inbound receive frames, and
    outbound send frames while preserving force_logout and native logins.
    """

    async def _authenticate_ws_connection(self) -> tuple[bool, int]:
        user = self.scope.get('user')
        if not user or not getattr(user, 'is_authenticated', False):
            return False, 4001

        self.me = user
        self._revoked = False
        session_obj = self.scope.get('session')
        self.session_key = getattr(session_obj, 'session_key', None) if session_obj else None
        self._ws_clerk_session_id = None
        self._ws_clerk_user_id = None
        self._ws_auth_provider = 'django'

        if session_obj is not None:
            try:
                self._ws_auth_provider = session_obj.get('auth_provider') or 'django'
                self._ws_clerk_session_id = session_obj.get('clerk_session_id')
                self._ws_clerk_user_id = session_obj.get('clerk_user_id')
            except Exception:
                pass

        ok, close_code, refreshed_ts = await self._verify_ws_session_db(allow_api_call=True)
        if not ok:
            return False, close_code

        if refreshed_ts is not None and session_obj is not None:
            try:
                session_obj['clerk_last_verified_at'] = refreshed_ts
                await database_sync_to_async(session_obj.save)()
            except Exception:
                pass

        if self.session_key:
            reval_ttl = max(1, min(10, int(getattr(settings, 'CLERK_SESSION_REVALIDATION_SECONDS', 60))))
            cache.set(f'sdh_ws_auth_ok_{self.session_key}', True, timeout=reval_ttl)

        return True, 0

    @database_sync_to_async
    def _verify_ws_session_db(self, allow_api_call: bool = True) -> tuple[bool, int, float | None]:
        from django.contrib.sessions.models import Session
        from users.clerk_auth import (
            REVOKED_DJANGO_SESS_CACHE_KEY,
            invalidate_django_session_keys,
            validate_clerk_session_for_session_data,
        )
        from users.models import UserProfile

        user = User.objects.filter(pk=self.scope['user'].pk).first()
        if not user or not user.is_active:
            return False, 4001, None

        profile = UserProfile.objects.filter(user=user).first()
        if profile and not profile.is_active_account:
            return False, 4002, None

        session_obj = self.scope.get('session')
        session_key = getattr(session_obj, 'session_key', None) if session_obj else getattr(self, 'session_key', None)

        if session_key and cache.get(REVOKED_DJANGO_SESS_CACHE_KEY.format(sk=session_key)):
            return False, 4003, None

        session_data = {}
        if session_obj is not None:
            for key in ('auth_provider', 'clerk_user_id', 'clerk_session_id', 'clerk_last_verified_at'):
                try:
                    if key in session_obj:
                        session_data[key] = session_obj[key]
                except Exception:
                    pass

        if session_key and 'db' in getattr(settings, 'SESSION_ENGINE', 'django.contrib.sessions.backends.db'):
            if not Session.objects.filter(session_key=session_key).exists():
                cache.set(REVOKED_DJANGO_SESS_CACHE_KEY.format(sk=session_key), True, timeout=86400)
                return False, 4003, None

        if session_data.get('auth_provider') == 'clerk' or session_data.get('clerk_session_id'):
            is_valid, _reason, refreshed_ts = validate_clerk_session_for_session_data(
                user,
                session_key,
                session_data,
                allow_api_call=allow_api_call,
            )
            if not is_valid:
                if session_key:
                    invalidate_django_session_keys([session_key], notify_ws=False)
                return False, 4003, None
            return True, 0, refreshed_ts

        # Passwordless Clerk accounts without session metadata must still honor Clerk restrictions
        if profile and profile.is_clerk_restricted and not user.has_usable_password():
            return False, 4003, None

        return True, 0, None

    async def _join_auth_control_groups(self):
        if getattr(self, 'session_key', None):
            self.session_group = f'session_{self.session_key}'
            await self.channel_layer.group_add(self.session_group, self.channel_name)
        if getattr(self, 'me', None):
            self.user_control_group = f'user_control_{self.me.id}'
            await self.channel_layer.group_add(self.user_control_group, self.channel_name)

    async def _leave_auth_control_groups(self):
        if hasattr(self, 'session_group'):
            await self.channel_layer.group_discard(self.session_group, self.channel_name)
        if hasattr(self, 'user_control_group'):
            await self.channel_layer.group_discard(self.user_control_group, self.channel_name)

    def _is_fast_revoked(self) -> bool:
        if getattr(self, '_revoked', False):
            return True
        sk = getattr(self, 'session_key', None)
        if sk and cache.get(f'sdh_revoked_session_{sk}'):
            return True
        sid = getattr(self, '_ws_clerk_session_id', None)
        if sid and cache.get(f'clerk_revoked_sess:{sid}'):
            return True
        return False

    async def _enforce_active_auth(self) -> bool:
        if self._is_fast_revoked():
            await self.force_logout({})
            return False

        sk = getattr(self, 'session_key', None)
        if sk and cache.get(f'sdh_ws_auth_ok_{sk}') is True:
            return True

        ok, close_code, refreshed_ts = await self._verify_ws_session_db(allow_api_call=True)
        if not ok:
            if close_code == 4003:
                await self.force_logout({})
            else:
                self._revoked = True
                try:
                    await self.close(code=close_code)
                except Exception:
                    pass
            return False

        session_obj = self.scope.get('session')
        if refreshed_ts is not None and session_obj is not None:
            try:
                session_obj['clerk_last_verified_at'] = refreshed_ts
                await database_sync_to_async(session_obj.save)()
            except Exception:
                pass

        if sk:
            reval_ttl = max(1, min(10, int(getattr(settings, 'CLERK_SESSION_REVALIDATION_SECONDS', 60))))
            cache.set(f'sdh_ws_auth_ok_{sk}', True, timeout=reval_ttl)
        return True

    async def send(self, text_data=None, bytes_data=None, close=False):
        """Block outbound protected data if this WebSocket connection's auth was revoked."""
        if close and not text_data and not bytes_data:
            await super().send(close=True)
            return
        if not await self._enforce_active_auth():
            return
        await super().send(text_data=text_data, bytes_data=bytes_data, close=close)

    async def force_logout(self, event):
        """Relay force logout signal to frontend and close connection cleanly."""
        if getattr(self, '_revoked', False):
            return
        self._revoked = True
        try:
            await super().send(text_data=json.dumps({'type': 'force_logout'}))
        except Exception:
            pass
        try:
            await self.close(code=4003)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 1. ChatConsumer
# ---------------------------------------------------------------------------
class ChatConsumer(ClerkWebSocketAuthMixin, AsyncWebsocketConsumer):
    """
    Handles real-time messaging.

    URL pattern: /ws/chat/<user_id>/
    Legacy fallback: /ws/chat/<username>/
    """

    # ---- Connection lifecycle ----------------------------------------------

    async def connect(self):
        auth_ok, close_code = await self._authenticate_ws_connection()
        if not auth_ok:
            await self.close(code=close_code)
            return

        self._presence_debounce_seconds = 3.0

        route_kwargs = self.scope.get('url_route', {}).get('kwargs', {})
        self.other_user = await self.resolve_other_user(route_kwargs)
        if not self.other_user:
            await self.close(code=4004)
            return

        self.other_user_id = self.other_user.id
        self.other_username = self.other_user.username
        self.room = room_name_for_ids(self.me.id, self.other_user_id)
        self.room_group = f'chat_{self.room}'

        # Join the room channel group, global presence broadcast group, and personal group
        await self.channel_layer.group_add(self.room_group, self.channel_name)
        await self.channel_layer.group_add('presence_all', self.channel_name)
        
        self.personal_group = f"user_chat_{self.me.id}"
        await self.channel_layer.group_add(self.personal_group, self.channel_name)

        # Join session & user control groups for force logout / revocation
        await self._join_auth_control_groups()

        # Mark user active only when their first chat socket connects.
        # Switching chats closes/reopens sockets; we avoid flapping presence.
        became_online = await self._incr_active_connections()
        await self.set_online(True)

        await self.accept()
        logger.info(f'[WS] {self.me.username} connected to room {self.room}')

        # Mark unread messages from the other user as delivered
        newly_delivered_ids = await self.mark_and_get_newly_delivered()
        for msg_id in newly_delivered_ids:
            for grp in {self.room_group, f'user_chat_{self.other_user_id}', f'user_chat_{self.me.id}'}:
                await self.channel_layer.group_send(
                    grp,
                    {
                        'type': 'broadcast_message_status',
                        'message_id': msg_id,
                        'status': 'delivered',
                    }
                )

        # Broadcast Active status to ALL connected users
        await self.channel_layer.group_send(
            'presence_all',
            {
                'type': 'broadcast_presence',
                'user_id': self.me.id,
                'username': self.me.username,
                'is_online': True,
                'last_seen': None
            }
        )

        # Immediately send the other user's current presence to this connection
        other_presence = await self.get_user_presence(self.other_user)
        await self.send(text_data=json.dumps({
            'type': 'presence',
            'user_id': self.other_user_id,
            'username': self.other_username,
            'status': 'active' if other_presence['is_online'] else 'inactive',
            'last_seen': other_presence['last_seen'],
        }))

        # Also push current online snapshot of other contacts to this user
        online_users = await self.get_all_online_users_presence()
        for pres in online_users:
            if pres.get('username') != self.other_username:
                await self.send(text_data=json.dumps(pres))

    async def disconnect(self, code):
        if hasattr(self, 'room_group'):
            if hasattr(self, 'me') and hasattr(self, 'other_username') and getattr(self, 'other_user_id', None) != getattr(self.me, 'id', None):
                try:
                    await self.channel_layer.group_send(
                        self.room_group,
                        {
                            'type': 'broadcast_typing',
                            'sender': self.me.username,
                            'receiver': self.other_username,
                            'is_typing': False,
                        }
                    )
                except Exception:
                    pass
            await self.channel_layer.group_discard(self.room_group, self.channel_name)

        # Leave the global presence group
        await self.channel_layer.group_discard('presence_all', self.channel_name)

        if hasattr(self, 'personal_group'):
            await self.channel_layer.group_discard(self.personal_group, self.channel_name)

        await self._leave_auth_control_groups()

        if hasattr(self, 'me'):
            # Mark offline only when the last chat socket disconnects.
            # Do it with a short debounce so rapid chat switching doesn't flicker.
            became_offline = await self._decr_active_connections()
            if became_offline:
                task = asyncio.create_task(self._debounced_offline())
                _presence_tasks.add(task)
                task.add_done_callback(_presence_tasks.discard)

    async def _debounced_offline(self):
        try:
            await asyncio.sleep(self._presence_debounce_seconds)
            # If a new socket connected during the debounce, don't go offline.
            if await self._get_active_connection_count() > 0:
                return
            last_seen_iso = await self.set_online(False)
            await self.channel_layer.group_send(
                'presence_all',
                {
                    'type': 'broadcast_presence',
                    'user_id': self.me.id,
                    'username': self.me.username,
                    'is_online': False,
                    'last_seen': last_seen_iso
                }
            )
        except Exception as exc:
            logger.warning(f'[WS] debounced_offline error: {exc}')

    # ---- Inbound messages --------------------------------------------------

    async def receive(self, text_data=None, bytes_data=None):
        if not await self._enforce_active_auth():
            return

        try:
            data = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            await self.send_error('Invalid JSON payload.')
            return

        msg_type = data.get('type')

        if msg_type == 'chat_message':
            await self.handle_chat_message(data)
        elif msg_type == 'location_message':
            await self.handle_location_message(data)
        elif msg_type == 'live_location_update':
            await self.handle_live_location_update(data)
        elif msg_type == 'stop_live_location':
            await self.handle_stop_live_location(data)
        elif msg_type == 'file_notification':
            await self.handle_file_notification(data)
        elif msg_type == 'typing':
            await self.handle_typing(data)
        elif msg_type == 'delivered_receipt':
            await self.handle_delivered_receipt(data)
        elif msg_type == 'group_delivered_receipt':
            await self.handle_group_delivered_receipt(data)
        elif msg_type == 'read_receipt':
            await self.handle_read_receipt(data)
        elif msg_type == 'edit_message':
            await self.handle_edit_message(data)
        elif msg_type == 'ping':
            await self._verify_and_restore_online_status()
            await self.send(text_data=json.dumps({'type': 'pong'}))
        elif msg_type == 'retention_update':
            await self.handle_retention_update(data)
        else:
            await self.send_error(f'Unknown message type: {msg_type}')

    async def user_settings_updated(self, event: dict):
        """Relay user settings updates to frontend over WebSocket."""
        await self.send(text_data=json.dumps({
            'type': 'user_settings_updated',
            'settings': event.get('settings', {})
        }))

    async def system_notification(self, event: dict):
        """Relay a system push alert event to the client."""
        await self.send(text_data=json.dumps({
            'type': 'system_notification',
            'title': event.get('title', 'Sandesh Push Alert'),
            'body': event.get('body', ''),
        }))

    async def broadcast_presence(self, event: dict):
        if event.get('user_id') == getattr(self, 'me', None).id:
            return
        sender_id = event.get('user_id')
        privacy = await self._check_presence_privacy(sender_id)

        await self.send(text_data=json.dumps({
            'type': 'presence',
            'user_id': event.get('user_id'),
            'username': event.get('username'),
            'status': ('active' if event.get('is_online') else 'inactive') if privacy['can_see_online'] else 'inactive',
            'last_seen': event.get('last_seen') if privacy['can_see_last_seen'] else None
        }))

    # ---- Chat message handler ----------------------------------------------

    async def handle_chat_message(self, data: dict):
        """
        Persists a message and broadcasts it to the room.
        """
        if 'message' not in data:
            await self.send_error('Missing field: message')
            return

        # Block enforcement: check blocked_users only
        blocked, reason = await self.is_chat_blocked()
        if blocked:
            await self.send_error(reason)
            return

        # Save to DB
        message = await self.save_message(data)
        if not message:
            await self.send_error('Failed to save message.')
            return

        payload = {
            'message_id': message['id'],
            'sender': self.me.username,
            'sender_id': self.me.id,
            'receiver': self.other_username,
            'receiver_id': self.other_user_id,
            'message': data.get('message', ''),
            'message_type': data.get('message_type', 'text'),
            'original_filename': data.get('original_filename', ''),
            'mime_type': data.get('mime_type', ''),
            'is_encrypted': data.get('is_encrypted', False),
            'encryption_iv': data.get('encryption_iv', ''),
            'timestamp': message['timestamp'],
        }

        if message.get('replied_moment'):
            payload['replied_moment'] = message['replied_moment']
        if message.get('reply_to'):
            payload['reply_to'] = message['reply_to']
        payload['is_forwarded'] = False

        # Broadcast to both participants' personal user_chat groups
        target_groups = {f"user_chat_{self.me.id}", f"user_chat_{self.other_user_id}"}
        for grp in target_groups:
            await self.channel_layer.group_send(
                grp,
                {'type': 'broadcast_message', **payload}
            )

    async def handle_location_message(self, data: dict):
        """Persists a location message (current location or live location) and broadcasts to both users."""
        blocked, reason = await self.is_chat_blocked()
        if blocked:
            await self.send_error(reason)
            return

        latitude = data.get('latitude')
        longitude = data.get('longitude')
        if latitude is None or longitude is None:
            await self.send_error('Missing coordinates.')
            return

        message = await self.save_location_message(data)
        if not message:
            await self.send_error('Failed to save location message.')
            return

        payload = {
            'message_id': message['id'],
            'sender': self.me.username,
            'sender_id': self.me.id,
            'receiver': self.other_username,
            'receiver_id': self.other_user_id,
            'message': data.get('message', ''),
            'message_type': 'location',
            'location': message.get('location', {}),
            'reply_to': message.get('reply_to'),
            'is_forwarded': False,
            'timestamp': message['timestamp'],
        }

        target_groups = {f"user_chat_{self.me.id}", f"user_chat_{self.other_user_id}"}
        for grp in target_groups:
            await self.channel_layer.group_send(
                grp,
                {'type': 'broadcast_message', **payload}
            )

    async def handle_live_location_update(self, data: dict):
        """Receives live GPS updates and broadcasts to participants."""
        message_id = data.get('message_id')
        latitude = data.get('latitude')
        longitude = data.get('longitude')
        if not message_id or latitude is None or longitude is None:
            return

        success = await self._update_live_location_coords(int(message_id), float(latitude), float(longitude))
        if success:
            payload = {
                'type': 'broadcast_live_location_update',
                'message_id': int(message_id),
                'is_group': False,
                'sender': self.me.username,
                'latitude': float(latitude),
                'longitude': float(longitude),
                'updated_at': data.get('updated_at', ''),
            }
            target_groups = {f"user_chat_{self.me.id}", f"user_chat_{self.other_user_id}"}
            for grp in target_groups:
                await self.channel_layer.group_send(grp, payload)

    async def handle_stop_live_location(self, data: dict):
        """Stops active live location sharing."""
        raw_id = data.get('message_id')
        if not raw_id:
            return

        try:
            message_id = int(raw_id)
        except (ValueError, TypeError):
            return

        ended_at_iso = await self._end_live_location(message_id)
        if ended_at_iso:
            payload = {
                'type': 'broadcast_live_location_stopped',
                'message_id': message_id,
                'is_group': False,
                'sender': self.me.username,
                'ended_at': ended_at_iso,
            }
            target_groups = {f"user_chat_{self.me.id}", f"user_chat_{self.other_user_id}"}
            for grp in target_groups:
                await self.channel_layer.group_send(grp, payload)

    async def handle_file_notification(self, data: dict):
        """
        Broadcast a 'file upload complete' notification to the room.

        The file was already saved to the DB by the upload_file HTTP view.
        This handler just relays the metadata so the receiver's browser
        can render the file message bubble immediately.
        """
        required = ['message_id', 'file_id', 'message_type', 'original_filename']
        for field in required:
            if not data.get(field):
                await self.send_error(f'Missing file_notification field: {field}')
                return

        blocked, reason = await self.is_chat_blocked()
        if blocked:
            await self.send_error(reason)
            return

        reply_to_payload = await self._get_direct_message_reply_to(data.get('message_id'))
        payload = {
            'message_id': data['message_id'],
            'file_id': data['file_id'],
            'sender': self.me.username,
            'sender_id': self.me.id,
            'receiver': self.other_username,
            'message_type': data['message_type'],
            'original_filename': data['original_filename'],
            'mime_type': data.get('mime_type', 'application/octet-stream'),
            'timestamp': data.get('timestamp', ''),
            'has_file': True,
            'is_view_once': bool(data.get('is_view_once', False)),
            'view_once_opened': False,
            'is_forwarded': False,
            'reply_to': reply_to_payload,
        }

        target_groups = {f"user_chat_{self.me.id}", f"user_chat_{self.other_user_id}"}
        for grp in target_groups:
            await self.channel_layer.group_send(
                grp,
                {'type': 'broadcast_file_notification', **payload},
            )

    async def handle_typing(self, data: dict):
        """Broadcasts typing indicator to the other party."""
        # Never broadcast typing in self-chat (Saved Messages)
        if getattr(self, 'other_user_id', None) == getattr(self.me, 'id', None):
            return
        blocked, _ = await self.is_chat_blocked()
        if blocked:
            return
        await self.channel_layer.group_send(
            self.room_group,
            {
                'type': 'broadcast_typing',
                'sender': self.me.username,
                'receiver': self.other_username,
                'is_typing': bool(data.get('is_typing', False)),
            }
        )

    async def broadcast_group_message(self, event: dict):
        """Handle group messages forwarded from GroupChatConsumer."""
        payload = {k: v for k, v in event.items() if k != 'type'}
        payload['type'] = 'group_message'
        await self.send(text_data=json.dumps(payload))

    async def handle_delivered_receipt(self, data: dict):
        """Receiver notifies sender that a specific message was delivered."""
        message_id = data.get('message_id')
        if not message_id:
            return
        sender_id = await self.mark_message_delivered_and_get_sender(int(message_id))
        target_sender_id = sender_id or getattr(self, 'other_user_id', None)
        target_groups = {f"user_chat_{self.me.id}"}
        if target_sender_id:
            target_groups.add(f"user_chat_{target_sender_id}")
        if hasattr(self, 'room_group'):
            target_groups.add(self.room_group)
        for grp in target_groups:
            await self.channel_layer.group_send(
                grp,
                {
                    'type': 'broadcast_message_status',
                    'message_id': int(message_id),
                    'status': 'delivered',
                }
            )

    async def handle_group_delivered_receipt(self, data: dict):
        """Receiver notifies group members/sender that a group message was delivered."""
        message_id = data.get('message_id')
        group_id = data.get('group_id') or getattr(self, 'group_id', None)
        if not message_id:
            return
        await self._record_group_message_delivery(int(message_id), group_id)
        sender_id, status, gid = await self._compute_group_message_status(int(message_id), group_id)
        if sender_id:
            for grp in {f"user_chat_{sender_id}", f"group_chat_{gid}" if gid else None}:
                if grp:
                    await self.channel_layer.group_send(
                        grp,
                        {
                            'type': 'group_message_status',
                            'message_id': int(message_id),
                            'group_id': gid,
                            'status': status,
                        }
                    )

    async def handle_read_receipt(self, data: dict):
        can_send_receipt = await self._check_read_receipts_enabled()
        if not can_send_receipt:
            return

        read_ids = await self.mark_messages_read_get_ids()
        target_groups = {self.room_group, f"user_chat_{self.me.id}"}
        if hasattr(self, 'other_user_id') and self.other_user_id:
            target_groups.add(f"user_chat_{self.other_user_id}")

        for grp in target_groups:
            await self.channel_layer.group_send(
                grp,
                {
                    'type': 'broadcast_read_receipt',
                    'reader': self.me.username,
                    'read_ids': read_ids,
                }
            )
            for msg_id in read_ids:
                await self.channel_layer.group_send(
                    grp,
                    {
                        'type': 'broadcast_message_status',
                        'message_id': msg_id,
                        'status': 'read',
                    }
                )

    async def handle_edit_message(self, data: dict):
        """Handles real-time message editing over WebSocket."""
        message_id = data.get('message_id')
        new_text = data.get('message', '').strip()
        if not message_id or not new_text:
            return

        result = await self.update_message_content(int(message_id), new_text, data)
        if not result:
            return

        payload = {
            'type': 'message_edited',
            'message_id': int(message_id),
            'new_message': new_text,
            'is_edited': True,
            'edited_at': result['edited_at'],
            'sender': self.me.username,
            'receiver': getattr(self, 'other_username', ''),
            'is_read': False,
            'tick_status': result['tick_status'],
            'is_group': False,
            'is_encrypted': data.get('is_encrypted', False),
            'encryption_iv': data.get('encryption_iv', ''),
        }

        target_groups = {self.room_group, f"user_chat_{self.me.id}", f"user_chat_{self.other_user_id}"}
        for grp in target_groups:
            await self.channel_layer.group_send(grp, payload)

    async def handle_retention_update(self, data: dict):
        """Broadcasts retention setting changes to the room."""
        retention_days = data.get('retention_days')
        if not retention_days:
            return
        await self.channel_layer.group_send(
            self.room_group,
            {
                'type': 'chat_setting_update',
                'retention_days': retention_days,
                'updated_by': self.me.username,
            }
        )

    # ---- Broadcast relays (called by group_send) ---------------------------------

    async def broadcast_message(self, event):
        payload = {k: v for k, v in event.items() if k != 'type'}
        payload['type'] = 'chat_message'
        await self.send(text_data=json.dumps(payload))

    async def broadcast_file_notification(self, event):
        payload = {k: v for k, v in event.items() if k != 'type'}
        payload['type'] = 'file_notification'
        await self.send(text_data=json.dumps(payload))

    async def broadcast_typing(self, event):
        await self.send(text_data=json.dumps({
            'type': 'typing',
            'sender': event['sender'],
            'receiver': event.get('receiver', ''),
            'is_typing': event['is_typing'],
        }))

    async def broadcast_read_receipt(self, event):
        """Relay read_receipt event so all outgoing ticks turn saffron/orange in real time."""
        await self.send(text_data=json.dumps({
            'type': 'read_receipt',
            'reader': event.get('reader'),
            'read_ids': event.get('read_ids', []),
        }))

    async def broadcast_message_status(self, event):
        """Relay message_status events (sent / delivered / read) to both clients."""
        await self.send(text_data=json.dumps({
            'type': 'message_status',
            'message_id': event['message_id'],
            'status': event['status'],
        }))

    async def broadcast_live_location_update(self, event):
        """Relay live location coordinates to frontend."""
        await self.send(text_data=json.dumps({
            'type': 'live_location_updated',
            'message_id': event['message_id'],
            'is_group': event.get('is_group', False),
            'group_id': event.get('group_id'),
            'sender': event.get('sender', ''),
            'latitude': event['latitude'],
            'longitude': event['longitude'],
            'updated_at': event.get('updated_at'),
        }))

    async def broadcast_live_location_stopped(self, event):
        """Relay live location stopped signal to frontend."""
        await self.send(text_data=json.dumps({
            'type': 'live_location_stopped',
            'message_id': event['message_id'],
            'is_group': event.get('is_group', False),
            'group_id': event.get('group_id'),
            'sender': event.get('sender', ''),
            'ended_at': event.get('ended_at'),
        }))

    async def group_message_status(self, event):
        """Relay group message status events (sent / delivered / read) to client."""
        await self.send(text_data=json.dumps({
            'type': 'group_message_status',
            'message_id': event['message_id'],
            'group_id': event.get('group_id'),
            'status': event['status'],
        }))

    async def presence_update(self, event):
        await self.send(text_data=json.dumps({
            'type': 'presence',
            'username': event['username'],
            'status': event.get('status', 'inactive'),
            'last_seen': event.get('last_seen'),
        }))

    async def message_removed(self, event):
        """Relay professional deletion events to connected clients."""
        await self.send(text_data=json.dumps({
            'type': 'message_removed',
            'message_id': event['message_id'],
            'removal_scope': event.get('removal_scope'),
            'removed_by': event.get('removed_by'),
        }))

    async def media_storage_deleted(self, event):
        """Relay real-time notice when a message media asset was deleted from cloud storage."""
        await self.send(text_data=json.dumps({
            'type': 'media_storage_deleted',
            'message_id': event['message_id'],
            'is_group': event.get('is_group', False),
            'group_id': event.get('group_id'),
            'media_kind': event.get('media_kind', 'file'),
            'message': event.get('message', ''),
            'original_filename': event.get('original_filename', ''),
        }))

    async def moment_storage_deleted(self, event):
        """Relay real-time notice when a Moment media asset was deleted from cloud storage."""
        await self.send(text_data=json.dumps({
            'type': 'moment_storage_deleted',
            'moment_id': event['moment_id'],
            'user_id': event['user_id'],
            'media_kind': event.get('media_kind', 'video'),
            'notice': event.get('notice', ''),
        }))

    async def message_edited(self, event):
        """Relay message edit events to connected clients in real time."""
        await self.send(text_data=json.dumps({
            'type': 'message_edited',
            'message_id': event['message_id'],
            'new_message': event['new_message'],
            'is_edited': True,
            'edited_at': event.get('edited_at'),
            'sender': event.get('sender'),
            'receiver': event.get('receiver'),
            'is_read': event.get('is_read', False),
            'tick_status': event.get('tick_status', 'delivered'),
            'is_group': event.get('is_group', False),
            'group_id': event.get('group_id'),
            'is_encrypted': event.get('is_encrypted', False),
            'encryption_iv': event.get('encryption_iv', ''),
        }))

    async def message_starred(self, event):
        """Relay message starring/unstarring events to connected clients in real time."""
        await self.send(text_data=json.dumps({
            'type': 'message_starred',
            'message_id': event['message_id'],
            'is_starred': event['is_starred'],
            'is_group': event.get('is_group', False),
            'group_id': event.get('group_id'),
        }))

    async def view_once_opened(self, event):
        """Relay view-once opened events to connected clients in real time."""
        await self.send(text_data=json.dumps({
            'type': 'view_once_opened',
            'message_id': event['message_id'],
            'opened_by': event.get('opened_by'),
            'is_group': event.get('is_group', False),
        }))

    async def chat_setting_update(self, event):
        """Relay chat setting updates to connected clients."""
        await self.send(text_data=json.dumps({
            'type': 'chat_setting_update',
            'retention_days': event['retention_days'],
            'updated_by': event['updated_by'],
        }))

    async def chat_cleared(self, event):
        """Relay a chat_cleared event so both participants wipe their UI."""
        await self.send(text_data=json.dumps({
            'type': 'chat_cleared',
            'cleared_by': event.get('cleared_by'),
            'other_user': event.get('other_user'),
            'group_id': event.get('group_id'),
            'is_self_chat': bool(event.get('is_self_chat', False)),
        }))

    async def new_moment(self, event):
        """Relay a new moment to the connected client."""
        await self.send(text_data=json.dumps({
            'type': 'new_moment',
            'moment': event['moment']
        }))

    async def delete_moment(self, event):
        """Relay a moment deletion event to the client."""
        await self.send(text_data=json.dumps({
            'type': 'delete_moment',
            'moment_id': event['moment_id'],
            'user_id': event['user_id']
        }))

    async def moment_viewed(self, event):
        """Relay a moment viewed event to the client."""
        await self.send(text_data=json.dumps({
            'type': 'moment_viewed',
            'moment_id': event['moment_id'],
            'viewer': event['viewer']
        }))

    async def moment_reacted(self, event):
        """Relay a moment reacted event to the client."""
        await self.send(text_data=json.dumps({
            'type': 'moment_reacted',
            'moment_id': event['moment_id'],
            'reaction': event['reaction']
        }))

    async def update_moment_caption(self, event):
        """Relay a moment caption update event to the client."""
        await self.send(text_data=json.dumps({
            'type': 'update_moment_caption',
            'moment_id': event['moment_id'],
            'user_id': event['user_id'],
            'caption': event['caption'],
        }))

    # ---- Utilities ---------------------------------------------------------

    async def send_error(self, message: str):
        await self.send(text_data=json.dumps({'type': 'error', 'message': message}))

    @database_sync_to_async
    def is_chat_blocked(self) -> tuple:
        """Blocking check: only checks blocked_users.

        Returns (blocked: bool, reason: str).
        """
        try:
            if self.me.id == self.other_user.id:
                return False, ''

            me_profile = self.me.profile
            other_profile = self.other_user.profile

            # I blocked them -- I must unblock to send
            if me_profile.blocked_users.filter(id=other_profile.id).exists():
                return True, 'Unblock this contact to send messages.'

            # They blocked me -- messages silently fail
            if other_profile.blocked_users.filter(id=me_profile.id).exists():
                return True, 'Message not delivered.'
        except Exception:
            # Fail open to avoid breaking chat due to profile edge cases.
            return False, ''
        return False, ''

    # ---- DB helpers (sync wrapped) -----------------------------------------

    @database_sync_to_async
    def save_message(self, data: dict) -> dict | None:
        from .models import Message
        try:
            is_self_chat = (self.me.id == self.other_user.id)
            moment_id = data.get('moment_id')
            replied_moment = None
            if moment_id:
                from .models import Moment
                replied_moment = Moment.objects.filter(id=moment_id).first()

            from .models import ChatSetting
            from .message_utils import resolve_direct_reply_target, serialize_reply_to
            from django.utils import timezone
            from datetime import timedelta
            
            # Fetch retention setting
            lo_user, hi_user = sorted([self.me, self.other_user], key=lambda u: u.id)
            setting, _ = ChatSetting.objects.get_or_create(user1=lo_user, user2=hi_user)
            retention_days = setting.retention_days
            expires_at = timezone.now() + timedelta(days=retention_days)

            reply_to = resolve_direct_reply_target(self.me, self.other_user, data.get('reply_to_id'))

            msg = Message.objects.create(
                sender=self.me,
                receiver=self.other_user,
                message=data.get('message', ''),
                message_type=data.get('message_type', Message.MESSAGE_TYPE_TEXT),
                original_filename=data.get('original_filename', ''),
                mime_type=data.get('mime_type', ''),
                replied_moment=replied_moment,
                reply_to=reply_to,
                is_delivered=is_self_chat,
                is_read=is_self_chat,
                is_encrypted=data.get('is_encrypted', False),
                encryption_iv=data.get('encryption_iv', ''),
                expires_at=expires_at,
            )

            # Automatically unhide users when messaging resumes
            if not is_self_chat and hasattr(self, 'other_user') and self.other_user:
                try:
                    from users.models import UserProfile
                    p_me, _ = UserProfile.objects.get_or_create(user=self.me)
                    p_other, _ = UserProfile.objects.get_or_create(user=self.other_user)
                    p_me.hidden_users.remove(p_other)
                    p_other.hidden_users.remove(p_me)
                except Exception as exc:
                    logger.warning(f'[WS] Failed to unhide users: {exc}')

            result = {'id': msg.id, 'timestamp': msg.timestamp.isoformat(), 'reply_to': serialize_reply_to(msg)}
            if replied_moment:
                from .media_cleanup import MOMENT_STORAGE_DELETED_MARKER, resolve_moment_media_url
                m_storage_deleted = (
                    replied_moment.moment_type != 'text'
                    and replied_moment.text_content == MOMENT_STORAGE_DELETED_MARKER
                )
                result['replied_moment'] = {
                    'id': replied_moment.id,
                    'media_url': '' if m_storage_deleted else (resolve_moment_media_url(replied_moment) or ''),
                    'moment_type': replied_moment.moment_type,
                    'text_content': '' if m_storage_deleted else replied_moment.text_content,
                    'storage_deleted': m_storage_deleted,
                }
            return result
        except Exception as exc:
            logger.error(f'[WS] save_message error: {exc}')
            return None

    @database_sync_to_async
    def update_message_content(self, message_id: int, new_text: str, data: dict) -> dict | None:
        from .models import Message
        from django.utils import timezone
        try:
            msg = Message.objects.filter(pk=message_id).first()
            if not msg or msg.sender != self.me:
                return None
            if getattr(msg, 'is_deleted_for_all', False) or msg.message == 'This message has been deleted.':
                return None
            now = timezone.now()
            if (now - msg.timestamp).total_seconds() > 24 * 3600:
                return None
            if getattr(msg, 'is_view_once', False) or msg.message_type in ('call', 'location'):
                return None

            msg.message = new_text
            msg.is_edited = True
            msg.edited_at = now
            if 'is_encrypted' in data:
                msg.is_encrypted = bool(data.get('is_encrypted'))
                msg.encryption_iv = data.get('encryption_iv', '')
            is_self = (msg.sender_id == msg.receiver_id)
            if not is_self:
                msg.is_read = False
                msg.read_at = None
            msg.save(update_fields=['message', 'is_edited', 'edited_at', 'is_read', 'read_at', 'is_encrypted', 'encryption_iv'])

            tick_status = 'read' if is_self else ('delivered' if msg.is_delivered else 'sent')
            return {
                'edited_at': msg.edited_at.isoformat(),
                'tick_status': tick_status,
            }
        except Exception as e:
            logger.warning(f'[WS] update_message_content error: {e}')
            return None

    @database_sync_to_async
    def update_group_message_content(self, message_id: int, new_text: str, data: dict) -> dict | None:
        from .models import GroupMessage, GroupMessageRead
        from django.utils import timezone
        try:
            msg = GroupMessage.objects.filter(pk=message_id).first()
            if not msg or msg.sender != self.me:
                return None
            if getattr(msg, 'is_deleted_for_all', False) or msg.message == 'This message has been deleted.':
                return None
            now = timezone.now()
            if (now - msg.timestamp).total_seconds() > 24 * 3600:
                return None
            if getattr(msg, 'is_view_once', False) or msg.message_type in ('call', 'location'):
                return None

            msg.message = new_text
            msg.is_edited = True
            msg.edited_at = now
            if 'is_encrypted' in data:
                msg.is_encrypted = bool(data.get('is_encrypted'))
                msg.encryption_iv = data.get('encryption_iv', '')
            msg.save(update_fields=['message', 'is_edited', 'edited_at', 'is_encrypted', 'encryption_iv'])
            GroupMessageRead.objects.filter(message=msg).exclude(user=self.me).delete()

            return {
                'edited_at': msg.edited_at.isoformat(),
            }
        except Exception as e:
            logger.warning(f'[WS] update_group_message_content error: {e}')
            return None

    @database_sync_to_async
    def _get_direct_message_reply_to(self, message_id):
        from .models import Message
        from .message_utils import serialize_reply_to
        if not message_id:
            return None
        try:
            msg = Message.objects.filter(pk=int(message_id)).select_related('reply_to', 'reply_to__sender').first()
            return serialize_reply_to(msg)
        except Exception:
            return None

    @database_sync_to_async
    def save_location_message(self, data: dict) -> dict | None:
        from .models import Message, ChatSetting
        from .message_utils import resolve_direct_reply_target, serialize_reply_to
        from django.utils import timezone
        from datetime import timedelta
        try:
            is_self_chat = (self.me.id == self.other_user.id)
            lo_user, hi_user = sorted([self.me, self.other_user], key=lambda u: u.id)
            setting, _ = ChatSetting.objects.get_or_create(user1=lo_user, user2=hi_user)
            retention_days = setting.retention_days
            expires_at = timezone.now() + timedelta(days=retention_days)

            is_live = bool(data.get('is_live', False))
            live_duration = int(data.get('live_duration', 0))
            live_expires_at = timezone.now() + timedelta(seconds=live_duration) if (is_live and live_duration > 0) else None
            reply_to = resolve_direct_reply_target(self.me, self.other_user, data.get('reply_to_id'))

            msg = Message.objects.create(
                sender=self.me,
                receiver=self.other_user,
                message=data.get('message', ''),
                message_type=Message.MESSAGE_TYPE_LOCATION,
                latitude=float(data.get('latitude')),
                longitude=float(data.get('longitude')),
                location_name=(data.get('location_name') or '').strip(),
                location_address=(data.get('location_address') or '').strip(),
                is_live_location=is_live,
                live_duration=live_duration,
                live_expires_at=live_expires_at,
                reply_to=reply_to,
                is_delivered=is_self_chat,
                is_read=is_self_chat,
                expires_at=expires_at,
            )

            location_payload = {
                'latitude': msg.latitude,
                'longitude': msg.longitude,
                'location_name': msg.location_name,
                'location_address': msg.location_address,
                'is_live': msg.is_live_location,
                'live_duration': msg.live_duration,
                'live_expires_at': msg.live_expires_at.isoformat() if msg.live_expires_at else None,
                'is_live_ended': False,
                'live_ended_at': None,
            }

            return {
                'id': msg.id,
                'timestamp': msg.timestamp.isoformat(),
                'location': location_payload,
                'reply_to': serialize_reply_to(msg),
            }
        except Exception as exc:
            logger.error(f'[WS] save_location_message error: {exc}')
            return None

    @database_sync_to_async
    def _update_live_location_coords(self, message_id: int, latitude: float, longitude: float) -> bool:
        from .models import Message
        from django.utils import timezone
        try:
            msg = Message.objects.filter(id=message_id, sender=self.me).first()
            if not msg or not msg.is_live_location:
                return False
            if msg.is_live_ended or (msg.live_expires_at and timezone.now() > msg.live_expires_at):
                return False
            msg.latitude = latitude
            msg.longitude = longitude
            msg.save(update_fields=['latitude', 'longitude'])
            return True
        except Exception as exc:
            logger.error(f'[WS] _update_live_location_coords error: {exc}')
            return False

    @database_sync_to_async
    def _end_live_location(self, message_id: int) -> str | None:
        from .models import Message
        from django.utils import timezone
        try:
            msg = Message.objects.filter(id=message_id, sender=self.me).first()
            if not msg:
                return None
            now = timezone.now()
            msg.is_live_ended = True
            msg.live_ended_at = now
            msg.save(update_fields=['is_live_ended', 'live_ended_at'])
            return now.isoformat()
        except Exception as exc:
            logger.error(f'[WS] _end_live_location error: {exc}')
            return None

    @database_sync_to_async
    def resolve_other_user(self, route_kwargs: dict):
        user_id = route_kwargs.get('user_id')
        username = route_kwargs.get('username')
        try:
            if user_id is not None:
                return User.objects.filter(id=int(user_id)).first()
            if username:
                return User.objects.filter(username=username).first()
        except (TypeError, ValueError):
            return None
        return None

    @database_sync_to_async
    def is_account_deleted(self, user) -> bool:
        """Returns True if the user's account has been soft-deleted."""
        from users.models import UserProfile
        try:
            return not user.profile.is_active_account
        except UserProfile.DoesNotExist:
            return False

    @database_sync_to_async
    def get_user_presence(self, user) -> dict:
        """Returns the current presence state for a given user, respecting privacy settings."""
        from users.models import UserProfile, UserSettings, Friendship
        try:
            profile = UserProfile.objects.get(user=user)
            settings_obj = UserSettings.get_for_user(user)
            my_settings = UserSettings.get_for_user(self.me)

            can_see_last_seen = True
            if settings_obj.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY or my_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY:
                can_see_last_seen = False
            elif settings_obj.last_seen_visibility == UserSettings.LAST_SEEN_CONTACTS:
                my_p = UserProfile.objects.filter(user=self.me).first()
                if my_p:
                    can_see_last_seen = Friendship.are_friends(my_p, profile)
                else:
                    can_see_last_seen = False

            can_see_online = True
            if settings_obj.online_visibility == UserSettings.ONLINE_SAME_AS_LAST_SEEN:
                can_see_online = can_see_last_seen

            return {
                'is_online': profile.is_online if can_see_online else False,
                'last_seen': (profile.last_seen.isoformat() if profile.last_seen else None) if can_see_last_seen else None,
            }
        except UserProfile.DoesNotExist:
            return {'is_online': False, 'last_seen': None}
        except Exception as exc:
            logger.warning(f'[WS] get_user_presence error: {exc}')
            return {'is_online': False, 'last_seen': None}

    @database_sync_to_async
    def get_all_online_users_presence(self) -> list:
        """Returns presence states of all currently online users respecting privacy."""
        from users.models import UserProfile, UserSettings, Friendship
        results = []
        try:
            my_settings = UserSettings.get_for_user(self.me)
            my_p = UserProfile.objects.filter(user=self.me).first()
            friend_ids = set()
            if my_p:
                friend_ids = Friendship.get_friend_profile_ids(my_p)

            online_profiles = UserProfile.objects.filter(is_online=True).exclude(user=self.me).select_related('user')
            for prof in online_profiles:
                u = prof.user
                u_settings = UserSettings.get_for_user(u)

                can_see_last_seen = True
                if u_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY or my_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY:
                    can_see_last_seen = False
                elif u_settings.last_seen_visibility == UserSettings.LAST_SEEN_CONTACTS:
                    can_see_last_seen = prof.id in friend_ids

                can_see_online = True
                if my_settings.online_visibility == UserSettings.ONLINE_SAME_AS_LAST_SEEN and not can_see_last_seen:
                    can_see_online = False
                elif u_settings.online_visibility == UserSettings.ONLINE_SAME_AS_LAST_SEEN:
                    can_see_online = can_see_last_seen

                if can_see_online:
                    results.append({
                        'type': 'presence',
                        'user_id': u.id,
                        'username': u.username,
                        'status': 'active',
                        'last_seen': (prof.last_seen.isoformat() if prof.last_seen else None) if can_see_last_seen else None
                    })
        except Exception as exc:
            logger.warning(f'[WS] get_all_online_users_presence error: {exc}')
        return results

    @database_sync_to_async
    def _check_presence_privacy(self, sender_user_id: int) -> dict:
        from users.models import UserProfile, UserSettings, Friendship
        try:
            if not sender_user_id:
                return {'can_see_online': True, 'can_see_last_seen': True}
            sender_settings = UserSettings.objects.filter(user_id=sender_user_id).first()
            my_settings = UserSettings.get_for_user(self.me)
            if not sender_settings:
                return {'can_see_online': True, 'can_see_last_seen': True}

            can_see_last_seen = True
            if sender_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY or my_settings.last_seen_visibility == UserSettings.LAST_SEEN_NOBODY:
                can_see_last_seen = False
            elif sender_settings.last_seen_visibility == UserSettings.LAST_SEEN_CONTACTS:
                my_p = UserProfile.objects.filter(user=self.me).first()
                sender_p = UserProfile.objects.filter(user_id=sender_user_id).first()
                if my_p and sender_p:
                    can_see_last_seen = Friendship.are_friends(my_p, sender_p)
                else:
                    can_see_last_seen = False

            can_see_online = True
            if my_settings.online_visibility == UserSettings.ONLINE_SAME_AS_LAST_SEEN and not can_see_last_seen:
                can_see_online = False
            elif sender_settings.online_visibility == UserSettings.ONLINE_SAME_AS_LAST_SEEN:
                can_see_online = can_see_last_seen

            return {'can_see_online': can_see_online, 'can_see_last_seen': can_see_last_seen}
        except Exception:
            return {'can_see_online': True, 'can_see_last_seen': True}

    @database_sync_to_async
    def _check_read_receipts_enabled(self) -> bool:
        from users.models import UserSettings
        try:
            my_settings = UserSettings.get_for_user(self.me)
            if not my_settings.read_receipts_enabled:
                return False
            if hasattr(self, 'other_user') and self.other_user:
                other_settings = UserSettings.get_for_user(self.other_user)
                if not other_settings.read_receipts_enabled:
                    return False
            return True
        except Exception:
            return True

    @database_sync_to_async
    def set_online(self, status: bool) -> str | None:
        """Sets is_online flag and returns last_seen ISO string when going offline."""
        from django.utils import timezone
        from users.models import UserProfile
        try:
            profile, _ = UserProfile.objects.get_or_create(user=self.me)
            
            # Detailed log for production monitoring and debugging
            if profile.is_online != status:
                logger.info(f'[Presence] User {self.me.username} toggling status: {profile.is_online} -> {status}')
                
            profile.is_online = status
            profile.last_seen = timezone.now()
            profile.save(update_fields=['is_online', 'last_seen'])
            if not status:
                return profile.last_seen.isoformat()
        except Exception as exc:
            logger.warning(f'[WS] set_online error: {exc}')
        return None

    async def _verify_and_restore_online_status(self):
        """Self-healing heartbeat utility: restores status if database/cache got desynced."""
        try:
            profile = await self._get_my_profile()
            if not profile or not profile.is_online:
                logger.info(f'[Presence] Heartbeat self-heal: restoring {self.me.username} to online state')
                await self.set_online(True)
                await self.channel_layer.group_send(
                    'presence_all',
                    {
                        'type': 'broadcast_presence',
                        'user_id': self.me.id,
                        'username': self.me.username,
                        'is_online': True,
                        'last_seen': None
                    }
                )
        except Exception as exc:
            logger.warning(f'[WS] self-healing heartbeat check failed: {exc}')

    @database_sync_to_async
    def _get_my_profile(self):
        from users.models import UserProfile
        try:
            return UserProfile.objects.filter(user=self.me).first()
        except Exception:
            return None

    # ---- Presence connection counting (cache) -----------------------------

    def _presence_cache_key(self) -> str:
        # One key per authenticated user
        return f'sdh_ws_conn_count_user_{self.me.id}'

    @database_sync_to_async
    def _get_active_connection_count(self) -> int:
        try:
            return int(cache.get(self._presence_cache_key(), 0) or 0)
        except Exception:
            return 0

    @database_sync_to_async
    def _incr_active_connections(self) -> bool:
        """Returns True when transitioning 0→1 (user becomes online)."""
        key = self._presence_cache_key()
        try:
            current = int(cache.get(key, 0) or 0)
            new_val = current + 1
            # Use timeout=None so active connections never expire prematurely.
            cache.set(key, new_val, timeout=None)
            return current == 0
        except Exception as exc:
            logger.warning(f'[WS] incr_active_connections error: {exc}')
            return True

    @database_sync_to_async
    def _decr_active_connections(self) -> bool:
        """Returns True when transitioning 1→0 (user may become offline)."""
        key = self._presence_cache_key()
        try:
            current = int(cache.get(key, 0) or 0)
            new_val = max(0, current - 1)
            if new_val == 0:
                cache.delete(key)
                return current > 0
            # Use timeout=None so active connections never expire prematurely.
            cache.set(key, new_val, timeout=None)
            return False
        except Exception as exc:
            logger.warning(f'[WS] decr_active_connections error: {exc}')
            return True

    @database_sync_to_async
    def mark_message_delivered(self, message_id: int):
        from .models import Message
        from django.utils import timezone
        try:
            Message.objects.filter(
                pk=message_id,
                receiver=self.me,
                is_delivered=False,
            ).update(is_delivered=True, delivered_at=timezone.now())
        except Exception as exc:
            logger.warning(f'[WS] mark_message_delivered error: {exc}')

    @database_sync_to_async
    def mark_message_delivered_and_get_sender(self, message_id: int):
        from .models import Message
        from django.utils import timezone
        try:
            msg = Message.objects.filter(pk=message_id, receiver=self.me).first()
            if msg:
                if not msg.is_delivered:
                    msg.is_delivered = True
                    msg.delivered_at = timezone.now()
                    msg.save(update_fields=['is_delivered', 'delivered_at'])
                return msg.sender_id
        except Exception as exc:
            logger.warning(f'[WS] mark_message_delivered_and_get_sender error: {exc}')
        return None

    @database_sync_to_async
    def mark_and_get_newly_delivered(self) -> list:
        """Marks all undelivered messages sent to me from other_user as delivered.
        Returns the list of IDs that were just marked."""
        from .models import Message
        from django.utils import timezone
        try:
            other = User.objects.filter(username=self.other_username).first()
            if not other:
                return []
            ids = list(
                Message.objects.filter(
                    sender=other,
                    receiver=self.me,
                    is_delivered=False,
                ).values_list('id', flat=True)
            )
            if ids:
                Message.objects.filter(pk__in=ids).update(is_delivered=True, delivered_at=timezone.now())
            return ids
        except Exception as exc:
            logger.warning(f'[WS] mark_and_get_newly_delivered error: {exc}')
            return []

    @database_sync_to_async
    def mark_messages_read_get_ids(self) -> list:
        """Marks all unread messages from other_user as read and returns their IDs."""
        from .models import Message
        from django.utils import timezone
        try:
            other_id = getattr(self, 'other_user_id', None)
            if not other_id and hasattr(self, 'other_user') and self.other_user:
                other_id = self.other_user.id
            if not other_id and hasattr(self, 'other_username') and self.other_username:
                from django.contrib.auth import get_user_model
                User = get_user_model()
                other_id = User.objects.filter(username=self.other_username).values_list('id', flat=True).first()

            if not other_id:
                return []

            now = timezone.now()
            ids = list(
                Message.objects.filter(
                    sender_id=other_id,
                    receiver=self.me,
                    is_read=False,
                ).values_list('id', flat=True)
            )
            if ids:
                Message.objects.filter(pk__in=ids).update(
                    is_delivered=True,
                    delivered_at=now,
                    is_read=True,
                    read_at=now,
                )
            return ids
        except Exception as exc:
            logger.warning(f'[WS] mark_messages_read_get_ids error: {exc}')
            return []

    @database_sync_to_async
    def mark_all_pending_delivered_for_user(self) -> dict:
        """Finds all undelivered messages across all senders for self.me, marks them delivered,
        and returns a dict of {sender_id: [msg_ids]} so senders can be notified."""
        from .models import Message
        from django.utils import timezone
        try:
            now = timezone.now()
            undelivered = list(
                Message.objects.filter(
                    receiver=self.me,
                    is_delivered=False,
                ).values('id', 'sender_id')
            )
            if not undelivered:
                return {}
            msg_ids = [m['id'] for m in undelivered]
            Message.objects.filter(id__in=msg_ids).update(is_delivered=True, delivered_at=now)
            
            by_sender = {}
            for m in undelivered:
                s_id = m['sender_id']
                by_sender.setdefault(s_id, []).append(m['id'])
            return by_sender
        except Exception as exc:
            logger.warning(f'[WS] mark_all_pending_delivered_for_user error: {exc}')
            return {}

    @database_sync_to_async
    def _mark_all_pending_group_messages_delivered(self) -> list:
        from .models import GroupMessage, GroupMembership, GroupMessageDelivery
        from django.utils import timezone
        try:
            my_group_ids = list(GroupMembership.objects.filter(user=self.me).values_list('group_id', flat=True))
            if not my_group_ids:
                return []
            messages = GroupMessage.objects.filter(
                group_id__in=my_group_ids
            ).exclude(
                sender=self.me
            ).exclude(
                delivery_receipts__user=self.me
            )
            now = timezone.now()
            results = []
            deliveries = []
            for msg in messages:
                deliveries.append(GroupMessageDelivery(message=msg, user=self.me, delivered_at=now))
                results.append((msg.id, msg.group_id, msg.sender_id))
            if deliveries:
                GroupMessageDelivery.objects.bulk_create(deliveries, ignore_conflicts=True)
            return results
        except Exception as exc:
            logger.warning(f'[WS] _mark_all_pending_group_messages_delivered error: {exc}')
            return []

    @database_sync_to_async
    def _record_group_message_delivery(self, message_id, group_id=None):
        from .models import GroupMessage, GroupMessageDelivery
        from django.utils import timezone
        gid = group_id or getattr(self, 'group_id', None)
        try:
            kwargs = {'id': message_id}
            if gid:
                kwargs['group_id'] = gid
            msg = GroupMessage.objects.filter(**kwargs).first()
            if msg and msg.sender_id != self.me.id:
                GroupMessageDelivery.objects.get_or_create(
                    message=msg, user=self.me, defaults={'delivered_at': timezone.now()}
                )
                return msg.sender_id, msg.group_id
        except Exception as exc:
            logger.error(f'[WS-Group] record_group_message_delivery error: {exc}')
        return None, None

    @database_sync_to_async
    def _compute_group_message_status(self, message_id, group_id=None):
        from .models import GroupMessage, GroupMembership, GroupMessageRead, GroupMessageDelivery
        gid = group_id or getattr(self, 'group_id', None)
        try:
            kwargs = {'id': message_id}
            if gid:
                kwargs['group_id'] = gid
            msg = GroupMessage.objects.filter(**kwargs).first()
            if not msg:
                return None, 'sent', None
            
            total_members = GroupMembership.objects.filter(group_id=msg.group_id).exclude(user_id=msg.sender_id).count()
            read_count = GroupMessageRead.objects.filter(message_id=message_id).exclude(user_id=msg.sender_id).count()
            delivery_count = GroupMessageDelivery.objects.filter(message_id=message_id).exclude(user_id=msg.sender_id).count()

            if read_count >= total_members and total_members > 0:
                status = 'read'
            elif delivery_count > 0 or read_count > 0:
                status = 'delivered'
            else:
                status = 'sent'
            return msg.sender_id, status, msg.group_id
        except Exception as exc:
            logger.error(f'[WS-Group] compute_group_message_status error: {exc}')
            return None, 'sent', None

    # ── Personal Group Handlers ────────────────────────────────────────────────

    async def friend_request(self, event):
        await self.send(text_data=json.dumps(event))

    async def friend_request_accepted(self, event):
        await self.send(text_data=json.dumps(event))

    async def friend_request_rejected(self, event):
        await self.send(text_data=json.dumps(event))

    async def user_blocked(self, event):
        await self.send(text_data=json.dumps(event))

    async def user_unblocked(self, event):
        await self.send(text_data=json.dumps(event))

    async def user_unfriended(self, event):
        await self.send(text_data=json.dumps(event))

    async def group_invite(self, event):
        await self.send(text_data=json.dumps(event))

    async def group_deleted(self, event):
        await self.send(text_data=json.dumps(event))

    async def group_member_update(self, event):
        await self.send(text_data=json.dumps(event))

    async def group_key_requested(self, event):
        await self.send(text_data=json.dumps({
            'type': 'group_key_requested',
            'group_id': event.get('group_id'),
            'requester_id': event.get('requester_id'),
            'requester_username': event.get('requester_username'),
        }))

    async def group_key_updated(self, event):
        await self.send(text_data=json.dumps({
            'type': 'group_key_updated',
            'group_id': event.get('group_id'),
            'sender_username': event.get('sender_username'),
        }))


# ---------------------------------------------------------------------------
# 2. SignalingConsumer (WebRTC)
# ---------------------------------------------------------------------------
class SignalingConsumer(ClerkWebSocketAuthMixin, AsyncWebsocketConsumer):
    """
    Acts as the WebRTC signaling server.

    Each authenticated user joins their own personal group  ``user_<id>``.
    Incoming signals must carry a ``to_user`` field (username) so the server
    can route the payload to exactly the intended recipient's group.

    URL pattern: /ws/signal/<username>/
    (The <username> path parameter is accepted for routing compatibility but
    the group assignment is always based on the authenticated user's own ID.)
    """

    # ── Connection lifecycle ─────────────────────────────────────

    async def connect(self):
        auth_ok, close_code = await self._authenticate_ws_connection()
        if not auth_ok:
            await self.close(code=close_code)
            return

        # Each user joins ONE personal inbox group based on their own ID.
        # This means ANY other user can send signals to them as long as they
        # know the target's username (resolved to ID server-side).
        self.user_group = f'user_{self.me.id}'

        await self.channel_layer.group_add(self.user_group, self.channel_name)
        await self._join_auth_control_groups()
        await self.accept()
        logger.info(
            f'[Signal] {self.me.username} (id={self.me.id}) connected -- '
            f'listening on group {self.user_group}'
        )

    async def disconnect(self, code):
        if hasattr(self, 'user_group'):
            await self.channel_layer.group_discard(self.user_group, self.channel_name)
        await self._leave_auth_control_groups()
        logger.info(f'[Signal] {getattr(self, "me", "?")} disconnected (code={code})')

    # ── Inbound frames from the browser ─────────────────────────

    async def receive(self, text_data=None, bytes_data=None):
        if not await self._enforce_active_auth():
            return

        try:
            data = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            return

        sig_type = data.get('type')
        allowed_types = {
            'offer', 'answer', 'ice-candidate',
            'call-request', 'call-accept', 'call-reject', 'call-end',
            'call-quality', 'call-mute', 'call-camera',
            'call-upgrade-request', 'call-upgrade-accept', 'call-upgrade-reject',
            'call-upgrade',
        }
        if sig_type not in allowed_types:
            return

        # Every signal frame MUST specify the intended recipient by username.
        to_username = data.get('to_user')
        if not to_username:
            logger.warning(
                f'[Signal] "{sig_type}" from {self.me.username} missing to_user -- dropped'
            )
            return

        # Prevent relaying a signal back to the sender themselves
        if to_username == self.me.username:
            return

        target_user = await self._resolve_user(to_username)
        if not target_user:
            logger.warning(
                f'[Signal] Target user "{to_username}" not found -- signal dropped'
            )
            return

        if await self._is_signal_blocked(target_user):
            logger.info(
                f'[Signal] "{sig_type}" from {self.me.username} to '
                f'{to_username} blocked by contact settings'
            )
            return

        target_group = f'user_{target_user.id}'

        # If it's a call request and the user is offline, immediately reject it
        if sig_type == 'call-request':
            try:
                target_profile = getattr(target_user, 'profile', None)
                if target_profile and not target_profile.is_online:
                    await self.send(text_data=json.dumps({
                        'type': 'call-offline',
                        'from': to_username
                    }))
                    return
            except Exception:
                pass

        await self.channel_layer.group_send(
            target_group,
            {
                'type': 'signal_message',
                'from_user': self.me.username,
                'payload': data,
            }
        )

    # ── Outbound frame handler (channel layer → browser) ─────────

    async def signal_message(self, event):
        """Deliver a routed signal to the connected browser client."""
        payload = dict(event['payload'])
        # Stamp the sender's username so the browser knows who it came from
        payload['from'] = event['from_user']
        # Strip the routing field -- it is irrelevant to the receiver
        payload.pop('to_user', None)
        await self.send(text_data=json.dumps(payload))

    # ── DB helper ────────────────────────────────────────────────

    @database_sync_to_async
    def _resolve_user(self, username: str):
        try:
            return (
                User.objects.select_related('profile')
                .filter(username=username, is_active=True)
                .exclude(profile__is_active_account=False)
                .first()
            )
        except Exception as exc:
            logger.warning(f'[Signal] _resolve_user error: {exc}')
            return None

    @database_sync_to_async
    def _is_signal_blocked(self, target_user) -> bool:
        """Block WebRTC signaling when either side has blocked the other.

        Only checks blocked_users. hidden_users is
        cosmetic only and does not affect calls.
        """
        try:
            me_profile = self.me.profile
            target_profile = target_user.profile
        except Exception:
            return False

        try:
            if me_profile.blocked_users.filter(id=target_profile.id).exists():
                return True
        except Exception:
            pass
        try:
            if target_profile.blocked_users.filter(id=me_profile.id).exists():
                return True
        except Exception:
            pass

        return False


# ---------------------------------------------------------------------------
# 3. GroupChatConsumer
# ---------------------------------------------------------------------------
class GroupChatConsumer(ChatConsumer):
    """
    Handles real-time messaging within a group.

    URL pattern: /ws/group/<group_id>/
    """

    async def connect(self):
        auth_ok, close_code = await self._authenticate_ws_connection()
        if not auth_ok:
            await self.close(code=close_code)
            return

        self.group_id = int(self.scope['url_route']['kwargs']['group_id'])
        self.room_group = f'group_chat_{self.group_id}'

        # Verify membership
        is_member = await self._check_membership()
        if not is_member:
            await self.close(code=4003)
            return

        await self.channel_layer.group_add(self.room_group, self.channel_name)
        await self.channel_layer.group_add('presence_all', self.channel_name)
        
        self.personal_group = f'user_chat_{self.me.id}'
        await self.channel_layer.group_add(self.personal_group, self.channel_name)
        await self._join_auth_control_groups()
        
        self._presence_debounce_seconds = 3.0
        became_online = await self._incr_active_connections()
        
        # Always update DB and broadcast presence to override cache desyncs
        await self.set_online(True)
        await self.channel_layer.group_send(
            'presence_all',
            {
                'type': 'broadcast_presence',
                'user_id': self.me.id,
                'username': self.me.username,
                'is_online': True,
                'last_seen': None
            }
        )

        await self.accept()
        logger.info(f'[WS-Group] {self.me.username} connected to group {self.group_id}')

        # Mark all pending group messages as read and delivered for this user, and broadcast status
        try:
            updated_statuses = await self._mark_all_pending_group_messages_read(self.group_id)
            for m_id, sender_id, status in updated_statuses:
                for grp in {f"user_chat_{sender_id}", self.room_group}:
                    await self.channel_layer.group_send(
                        grp,
                        {
                            'type': 'group_message_status',
                            'message_id': m_id,
                            'group_id': self.group_id,
                            'status': status,
                        }
                    )
        except Exception as exc:
            logger.warning(f'[WS-Group] Error auto-marking read on connect: {exc}')

    async def disconnect(self, code):
        if hasattr(self, 'room_group'):
            if hasattr(self, 'me') and hasattr(self, 'group_id'):
                try:
                    await self.channel_layer.group_send(
                        self.room_group,
                        {
                            'type': 'broadcast_typing',
                            'sender': self.me.username,
                            'group_id': self.group_id,
                            'is_typing': False,
                        }
                    )
                except Exception:
                    pass
            await self.channel_layer.group_discard(self.room_group, self.channel_name)
        await self.channel_layer.group_discard('presence_all', self.channel_name)
        if hasattr(self, 'personal_group'):
            await self.channel_layer.group_discard(self.personal_group, self.channel_name)
        await self._leave_auth_control_groups()
            
        if hasattr(self, 'me'):
            became_offline = await self._decr_active_connections()
            if became_offline:
                task = asyncio.create_task(self._debounced_offline())
                _presence_tasks.add(task)
                task.add_done_callback(_presence_tasks.discard)

    async def receive(self, text_data=None, bytes_data=None):
        if not await self._enforce_active_auth():
            return

        try:
            data = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            await self.send_error('Invalid JSON payload.')
            return

        msg_type = data.get('type')

        if msg_type == 'group_message':
            await self.handle_group_message(data)
        elif msg_type == 'location_message':
            await self.handle_group_location_message(data)
        elif msg_type == 'live_location_update':
            await self.handle_group_live_location_update(data)
        elif msg_type == 'stop_live_location':
            await self.handle_group_stop_live_location(data)
        elif msg_type == 'typing':
            await self.handle_typing(data)
        elif msg_type == 'mark_read':
            await self.handle_mark_read(data)
        elif msg_type == 'group_delivered_receipt':
            await self.handle_group_delivered_receipt(data)
        elif msg_type == 'edit_message':
            await self.handle_group_edit_message(data)
        elif msg_type == 'ping':
            await self._verify_and_restore_online_status()
            await self.send(text_data=json.dumps({'type': 'pong'}))
        else:
            await self.send_error(f'Unknown message type: {msg_type}')

    async def handle_group_message(self, data):
        """Persist and broadcast a group message."""
        message_text = data.get('message', '').strip()
        if not message_text:
            await self.send_error('Empty message.')
            return

        msg = await self._save_group_message(
            message_text,
            is_encrypted=data.get('is_encrypted', False),
            encryption_iv=data.get('encryption_iv', ''),
            reply_to_id=data.get('reply_to_id'),
        )
        if not msg:
            await self.send_error('Failed to save message.')
            return

        payload = {
            'type': 'broadcast_group_message',
            'message_id': msg['id'],
            'sender': self.me.username,
            'sender_id': self.me.id,
            'message': message_text,
            'message_type': 'text',
            'is_encrypted': data.get('is_encrypted', False),
            'encryption_iv': data.get('encryption_iv', ''),
            'reply_to': msg.get('reply_to'),
            'is_forwarded': False,
            'timestamp': msg['timestamp'],
            'is_system_message': False,
            'group_id': self.group_id,
        }

        member_ids = await self._get_group_member_ids()
        for user_id in member_ids:
            await self.channel_layer.group_send(
                f'user_chat_{user_id}',
                payload
            )

    async def handle_group_location_message(self, data: dict):
        """Persist and broadcast a location message to the group."""
        latitude = data.get('latitude')
        longitude = data.get('longitude')
        if latitude is None or longitude is None:
            await self.send_error('Missing coordinates.')
            return

        msg = await self._save_group_location_message(data)
        if not msg:
            await self.send_error('Failed to save group location message.')
            return

        payload = {
            'type': 'broadcast_group_message',
            'message_id': msg['id'],
            'sender': self.me.username,
            'sender_id': self.me.id,
            'message': data.get('message', ''),
            'message_type': 'location',
            'location': msg['location'],
            'reply_to': msg.get('reply_to'),
            'is_forwarded': False,
            'timestamp': msg['timestamp'],
            'is_system_message': False,
            'group_id': self.group_id,
        }

        member_ids = await self._get_group_member_ids()
        for user_id in member_ids:
            await self.channel_layer.group_send(f'user_chat_{user_id}', payload)

    async def handle_group_live_location_update(self, data: dict):
        """Stream live GPS coordinate update to group members."""
        message_id = data.get('message_id')
        latitude = data.get('latitude')
        longitude = data.get('longitude')
        if not message_id or latitude is None or longitude is None:
            return

        success = await self._update_group_live_location_coords(int(message_id), float(latitude), float(longitude))
        if success:
            payload = {
                'type': 'broadcast_live_location_update',
                'message_id': int(message_id),
                'group_id': self.group_id,
                'is_group': True,
                'sender': self.me.username,
                'latitude': float(latitude),
                'longitude': float(longitude),
                'updated_at': data.get('updated_at', ''),
            }
            member_ids = await self._get_group_member_ids()
            for user_id in member_ids:
                await self.channel_layer.group_send(f'user_chat_{user_id}', payload)

    async def handle_group_stop_live_location(self, data: dict):
        """Stop group live location sharing."""
        raw_id = data.get('message_id')
        if not raw_id:
            return

        try:
            message_id = int(raw_id)
        except (ValueError, TypeError):
            return

        ended_at_iso = await self._end_group_live_location(message_id)
        if ended_at_iso:
            payload = {
                'type': 'broadcast_live_location_stopped',
                'message_id': message_id,
                'group_id': self.group_id,
                'is_group': True,
                'sender': self.me.username,
                'ended_at': ended_at_iso,
            }
            member_ids = await self._get_group_member_ids()
            for user_id in member_ids:
                await self.channel_layer.group_send(f'user_chat_{user_id}', payload)

    @database_sync_to_async
    def _get_group_member_ids(self):
        from .models import GroupMembership
        return list(GroupMembership.objects.filter(group_id=self.group_id).values_list('user_id', flat=True))

    async def handle_group_edit_message(self, data):
        """Handle group message edit over WebSocket."""
        message_id = data.get('message_id')
        new_text = data.get('message', '').strip()
        if not message_id or not new_text:
            return

        result = await self.update_group_message_content(int(message_id), new_text, data)
        if not result:
            return

        payload = {
            'type': 'message_edited',
            'message_id': int(message_id),
            'new_message': new_text,
            'is_edited': True,
            'edited_at': result['edited_at'],
            'sender': self.me.username,
            'group_id': self.group_id,
            'is_group': True,
            'tick_status': 'delivered',
            'is_encrypted': data.get('is_encrypted', False),
            'encryption_iv': data.get('encryption_iv', ''),
        }

        await self.channel_layer.group_send(self.room_group, payload)

    async def handle_typing(self, data):
        """Broadcast typing indicator to all group members."""
        await self.channel_layer.group_send(
            self.room_group,
            {
                'type': 'broadcast_typing',
                'sender': self.me.username,
                'is_typing': bool(data.get('is_typing', False)),
                'group_id': self.group_id,
            }
        )

    async def handle_mark_read(self, data):
        """Mark a specific message as read by this user."""
        message_id = data.get('message_id')
        if not message_id:
            return
            
        await self._mark_group_message_read(message_id)
        
        await self.channel_layer.group_send(
            self.room_group,
            {
                'type': 'broadcast_group_read',
                'message_id': message_id,
                'user_id': self.me.id,
                'username': self.me.username,
            }
        )

        sender_id, status, gid = await self._compute_group_message_status(message_id, self.group_id)
        if sender_id:
            for grp in {f"user_chat_{sender_id}", self.room_group}:
                await self.channel_layer.group_send(
                    grp,
                    {
                        'type': 'group_message_status',
                        'message_id': int(message_id),
                        'group_id': gid or self.group_id,
                        'status': status,
                    }
                )


    # ---- Broadcast relays ----

    async def broadcast_message(self, event):
        """Relay direct message to client even if user currently has group chat open."""
        payload = {k: v for k, v in event.items() if k != 'type'}
        payload['type'] = 'chat_message'
        await self.send(text_data=json.dumps(payload))

    async def broadcast_file_notification(self, event):
        """Relay direct file notification to client even if user currently has group chat open."""
        payload = {k: v for k, v in event.items() if k != 'type'}
        payload['type'] = 'file_notification'
        await self.send(text_data=json.dumps(payload))

    async def broadcast_group_message(self, event):
        payload = {k: v for k, v in event.items() if k != 'type'}
        payload['type'] = 'group_message'
        await self.send(text_data=json.dumps(payload))

    async def broadcast_typing(self, event):
        payload = {
            'type': 'typing',
            'sender': event['sender'],
            'is_typing': event['is_typing'],
        }
        if 'group_id' in event:
            payload['group_id'] = event['group_id']
        await self.send(text_data=json.dumps(payload))

    async def broadcast_group_read(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_read',
            'message_id': event['message_id'],
            'user_id': event['user_id'],
            'username': event['username'],
        }))

    async def group_system_message(self, event):
        """Relay system messages (member joined/left, role changes)."""
        await self.send(text_data=json.dumps({
            'type': 'group_message',
            'message_id': event.get('message_id'),
            'sender': None,
            'message': event['message'],
            'message_type': 'system',
            'timestamp': event.get('timestamp', ''),
            'is_system_message': True,
        }))

    async def group_member_update(self, event):
        """Notify clients of membership changes so they can refresh the member list."""
        await self.send(text_data=json.dumps({
            'type': 'group_member_update',
            'action': event.get('action'),  # 'added', 'removed', 'left', 'role_changed', 'joined'
            'group_id': event.get('group_id', self.group_id),
            'group_name': event.get('group_name', ''),
            'user_id': event.get('user_id'),
            'username': event.get('username'),
            'role': event.get('role'),
        }))

    async def message_removed(self, event):
        """Relay deletion events while user is connected to a group chat socket."""
        await self.send(text_data=json.dumps({
            'type': 'message_removed',
            'message_id': event['message_id'],
            'removal_scope': event.get('removal_scope'),
            'removed_by': event.get('removed_by'),
            'group_id': event.get('group_id'),
        }))

    async def message_edited(self, event):
        """Relay message edit events while user is connected to a group chat socket."""
        await self.send(text_data=json.dumps({
            'type': 'message_edited',
            'message_id': event['message_id'],
            'new_message': event['new_message'],
            'is_edited': True,
            'edited_at': event.get('edited_at'),
            'sender': event.get('sender'),
            'receiver': event.get('receiver'),
            'is_read': event.get('is_read', False),
            'tick_status': event.get('tick_status', 'delivered'),
            'is_group': event.get('is_group', True),
            'group_id': event.get('group_id'),
            'is_encrypted': event.get('is_encrypted', False),
            'encryption_iv': event.get('encryption_iv', ''),
        }))

    async def chat_cleared(self, event):
        await self.send(text_data=json.dumps({
            'type': 'chat_cleared',
            'cleared_by': event.get('cleared_by'),
            'other_user': event.get('other_user'),
            'group_id': event.get('group_id'),
            'is_self_chat': bool(event.get('is_self_chat', False)),
        }))

    async def media_storage_deleted(self, event):
        """Relay cloud storage deletion notice while user is connected to group chat."""
        await self.send(text_data=json.dumps({
            'type': 'media_storage_deleted',
            'message_id': event['message_id'],
            'is_group': event.get('is_group', True),
            'group_id': event.get('group_id'),
            'media_kind': event.get('media_kind', 'file'),
            'message': event.get('message', ''),
            'original_filename': event.get('original_filename', ''),
        }))

    async def new_moment(self, event):
        await self.send(text_data=json.dumps({'type': 'new_moment', 'moment': event['moment']}))

    async def delete_moment(self, event):
        await self.send(text_data=json.dumps({'type': 'delete_moment', 'moment_id': event['moment_id'], 'user_id': event['user_id']}))

    async def moment_storage_deleted(self, event):
        await self.send(text_data=json.dumps({
            'type': 'moment_storage_deleted',
            'moment_id': event['moment_id'],
            'user_id': event['user_id'],
            'media_kind': event.get('media_kind', 'video'),
            'notice': event.get('notice', ''),
        }))

    async def moment_viewed(self, event):
        await self.send(text_data=json.dumps({'type': 'moment_viewed', 'moment_id': event['moment_id'], 'viewer': event['viewer']}))

    async def moment_reacted(self, event):
        await self.send(text_data=json.dumps({'type': 'moment_reacted', 'moment_id': event['moment_id'], 'reaction': event['reaction']}))

    async def update_moment_caption(self, event):
        await self.send(text_data=json.dumps({'type': 'update_moment_caption', 'moment_id': event['moment_id'], 'user_id': event['user_id'], 'caption': event['caption']}))

    # ---- Utilities ----

    async def send_error(self, message):
        await self.send(text_data=json.dumps({'type': 'error', 'message': message}))

    @database_sync_to_async
    def _check_membership(self):
        from .models import GroupMembership
        return GroupMembership.objects.filter(
            group_id=self.group_id, user=self.me
        ).exists()

    @database_sync_to_async
    def _save_group_message(self, message_text, is_encrypted=False, encryption_iv='', reply_to_id=None):
        from .models import GroupMessage
        from .message_utils import resolve_group_reply_target, serialize_reply_to
        try:
            reply_to = resolve_group_reply_target(self.group_id, reply_to_id)
            msg = GroupMessage.objects.create(
                group_id=self.group_id,
                sender=self.me,
                message=message_text,
                message_type=GroupMessage.MESSAGE_TYPE_TEXT,
                is_encrypted=is_encrypted,
                encryption_iv=encryption_iv,
                reply_to=reply_to,
            )
            # Touch group updated_at for sidebar ordering
            from .models import Group
            Group.objects.filter(id=self.group_id).update(
                updated_at=msg.timestamp
            )
            return {'id': msg.id, 'timestamp': msg.timestamp.isoformat(), 'reply_to': serialize_reply_to(msg)}
        except Exception as exc:
            logger.error(f'[WS-Group] save_group_message error: {exc}')
            return None

    @database_sync_to_async
    def _save_group_location_message(self, data: dict):
        from .models import GroupMessage, Group
        from .message_utils import resolve_group_reply_target, serialize_reply_to
        from django.utils import timezone
        from datetime import timedelta
        try:
            is_live = bool(data.get('is_live', False))
            live_duration = int(data.get('live_duration', 0))
            live_expires_at = timezone.now() + timedelta(seconds=live_duration) if (is_live and live_duration > 0) else None
            reply_to = resolve_group_reply_target(self.group_id, data.get('reply_to_id'))

            msg = GroupMessage.objects.create(
                group_id=self.group_id,
                sender=self.me,
                message=data.get('message', ''),
                message_type=GroupMessage.MESSAGE_TYPE_LOCATION,
                latitude=float(data.get('latitude')),
                longitude=float(data.get('longitude')),
                location_name=(data.get('location_name') or '').strip(),
                location_address=(data.get('location_address') or '').strip(),
                is_live_location=is_live,
                live_duration=live_duration,
                live_expires_at=live_expires_at,
                reply_to=reply_to,
            )
            Group.objects.filter(id=self.group_id).update(updated_at=msg.timestamp)

            location_payload = {
                'latitude': msg.latitude,
                'longitude': msg.longitude,
                'location_name': msg.location_name,
                'location_address': msg.location_address,
                'is_live': msg.is_live_location,
                'live_duration': msg.live_duration,
                'live_expires_at': msg.live_expires_at.isoformat() if msg.live_expires_at else None,
                'is_live_ended': False,
                'live_ended_at': None,
            }
            return {
                'id': msg.id,
                'timestamp': msg.timestamp.isoformat(),
                'location': location_payload,
                'reply_to': serialize_reply_to(msg),
            }
        except Exception as exc:
            logger.error(f'[WS-Group] _save_group_location_message error: {exc}')
            return None

    @database_sync_to_async
    def _update_group_live_location_coords(self, message_id: int, latitude: float, longitude: float) -> bool:
        from .models import GroupMessage
        from django.utils import timezone
        try:
            msg = GroupMessage.objects.filter(id=message_id, sender=self.me, group_id=self.group_id).first()
            if not msg or not msg.is_live_location:
                return False
            if msg.is_live_ended or (msg.live_expires_at and timezone.now() > msg.live_expires_at):
                return False
            msg.latitude = latitude
            msg.longitude = longitude
            msg.save(update_fields=['latitude', 'longitude'])
            return True
        except Exception as exc:
            logger.error(f'[WS-Group] _update_group_live_location_coords error: {exc}')
            return False

    @database_sync_to_async
    def _end_group_live_location(self, message_id: int) -> str | None:
        from .models import GroupMessage
        from django.utils import timezone
        try:
            msg = GroupMessage.objects.filter(id=message_id, sender=self.me, group_id=self.group_id).first()
            if not msg:
                return None
            now = timezone.now()
            msg.is_live_ended = True
            msg.live_ended_at = now
            msg.save(update_fields=['is_live_ended', 'live_ended_at'])
            return now.isoformat()
        except Exception as exc:
            logger.error(f'[WS-Group] _end_group_live_location error: {exc}')
            return None

    @database_sync_to_async
    def _mark_group_message_read(self, message_id):
        from .models import GroupMessage, GroupMessageRead
        try:
            msg = GroupMessage.objects.get(id=message_id, group_id=self.group_id)
            GroupMessageRead.objects.get_or_create(message=msg, user=self.me)
        except Exception as exc:
            logger.error(f'[WS-Group] mark_read error: {exc}')

    @database_sync_to_async
    def _mark_all_pending_group_messages_read(self, group_id):
        from .models import GroupMessage, GroupMessageRead, GroupMessageDelivery, GroupMembership
        from django.db.models import Count
        unread_msgs = list(
            GroupMessage.objects.filter(group_id=group_id)
            .exclude(sender=self.me)
            .exclude(read_receipts__user=self.me)
            .values_list('id', 'sender_id')
        )
        if not unread_msgs:
            return []

        reads_to_create = [
            GroupMessageRead(message_id=m_id, user=self.me)
            for m_id, _ in unread_msgs
        ]
        GroupMessageRead.objects.bulk_create(reads_to_create, ignore_conflicts=True)

        delivs_to_create = [
            GroupMessageDelivery(message_id=m_id, user=self.me)
            for m_id, _ in unread_msgs
        ]
        GroupMessageDelivery.objects.bulk_create(delivs_to_create, ignore_conflicts=True)

        total_members = GroupMembership.objects.filter(group_id=group_id).count()
        other_members = max(0, total_members - 1)

        results = []
        msg_ids = [m_id for m_id, _ in unread_msgs]
        annotated = (
            GroupMessage.objects.filter(id__in=msg_ids)
            .annotate(
                read_cnt=Count('read_receipts', distinct=True),
                deliv_cnt=Count('delivery_receipts', distinct=True),
            )
        )
        for msg in annotated:
            if msg.read_cnt >= other_members and other_members > 0:
                st = 'read'
            elif msg.deliv_cnt > 0 or msg.read_cnt > 0:
                st = 'delivered'
            else:
                st = 'sent'
            if msg.sender_id:
                results.append((msg.id, msg.sender_id, st))

        return results


# ---------------------------------------------------------------------------
# 4. NotificationConsumer
# ---------------------------------------------------------------------------
class NotificationConsumer(ChatConsumer):
    """
    Global consumer for users not currently in an active chat.
    Maintains online presence and receives personal notifications.
    """
    async def connect(self):
        auth_ok, close_code = await self._authenticate_ws_connection()
        if not auth_ok:
            await self.close(code=close_code)
            return

        self._presence_debounce_seconds = 3.0

        # No specific room or other_user. Only personal and presence groups.
        self.personal_group = f"user_chat_{self.me.id}"
        await self.channel_layer.group_add(self.personal_group, self.channel_name)
        await self.channel_layer.group_add('presence_all', self.channel_name)

        # Session & user control groups
        await self._join_auth_control_groups()

        # Presence
        became_online = await self._incr_active_connections()
        await self.set_online(True)

        await self.accept()
        logger.info(f'[WS-Notify] {self.me.username} connected to global notifications')

        # Broadcast active presence to all connected peers
        await self.channel_layer.group_send(
            'presence_all',
            {
                'type': 'broadcast_presence',
                'user_id': self.me.id,
                'username': self.me.username,
                'is_online': True,
                'last_seen': None
            }
        )

        # Deliver all pending direct messages to this user
        pending_by_sender = await self.mark_all_pending_delivered_for_user()
        for s_id, m_ids in pending_by_sender.items():
            for m_id in m_ids:
                await self.channel_layer.group_send(
                    f'user_chat_{s_id}',
                    {
                        'type': 'broadcast_message_status',
                        'message_id': m_id,
                        'status': 'delivered',
                    }
                )

        # Deliver all pending group messages to this user
        undelivered_groups = await self._mark_all_pending_group_messages_delivered()
        for m_id, gid, sender_id in undelivered_groups:
            _, status, _ = await self._compute_group_message_status(m_id, gid)
            if sender_id:
                await self.channel_layer.group_send(
                    f'user_chat_{sender_id}',
                    {
                        'type': 'group_message_status',
                        'message_id': m_id,
                        'group_id': gid,
                        'status': status,
                    }
                )

        # Send current online presence snapshot to self
        online_users = await self.get_all_online_users_presence()
        for pres in online_users:
            await self.send(text_data=json.dumps(pres))

    async def disconnect(self, code):
        await self.channel_layer.group_discard('presence_all', self.channel_name)

        if hasattr(self, 'personal_group'):
            await self.channel_layer.group_discard(self.personal_group, self.channel_name)

        await self._leave_auth_control_groups()

        if hasattr(self, 'me'):
            became_offline = await self._decr_active_connections()
            if became_offline:
                task = asyncio.create_task(self._debounced_offline())
                _presence_tasks.add(task)
                task.add_done_callback(_presence_tasks.discard)

    async def receive(self, text_data=None, bytes_data=None):
        if not await self._enforce_active_auth():
            return

        try:
            data = json.loads(text_data)
            msg_type = data.get('type')
            if msg_type == 'ping':
                await self._verify_and_restore_online_status()
                await self.send(text_data=json.dumps({'type': 'pong'}))
            elif msg_type == 'delivered_receipt':
                await self.handle_delivered_receipt(data)
            elif msg_type == 'group_delivered_receipt':
                await self.handle_group_delivered_receipt(data)
        except Exception:
            pass
