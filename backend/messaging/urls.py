"""
Messaging URL Configuration
"""

from django.urls import path
from . import views

app_name = 'messaging'

urlpatterns = [
    path('chat/', views.chat_view, name='chat'),
    path('call/', views.call_view, name='call'),
    path('call/<str:username>/', views.call_view, name='call_with_user'),
    path('api/history/<str:username>/', views.message_history, name='message_history'),
    path('api/save/', views.save_message, name='save_message'),
    path('api/unread/', views.unread_counts, name='unread_counts'),
    path('api/chat-setting/<str:username>/', views.chat_setting_api, name='chat_setting_api'),
    path('api/chatbot/', views.chatbot_reply, name='chatbot_reply'),
    path('api/chatbot/friends/', views.get_chatbot_friends, name='chatbot_friends'),
    path('api/chatbot/events/', views.manage_auto_wish_events, name='chatbot_events'),
    path('api/chatbot/regenerate-wish/', views.regenerate_auto_wish, name='chatbot_regenerate_wish'),
    path('api/chatbot/pending-wishes/', views.get_pending_wishes, name='chatbot_pending_wishes'),
    # Secure file transfer
    path('upload-file/', views.upload_file, name='upload_file'),
    path('download-file/<int:file_id>/', views.download_file, name='download_file'),

    # ── Sandesh Chat Lock & Security ──────────────────────────────
    path('api/security/setup-pin/', views.setup_security_pin, name='setup_security_pin'),
    path('api/security/verify-pin/', views.verify_security_pin, name='verify_security_pin'),
    path('api/security/webauthn-register-options/', views.webauthn_register_options, name='webauthn_register_options'),
    path('api/security/webauthn-register-verify/', views.webauthn_register_verify, name='webauthn_register_verify'),
    path('api/security/webauthn-auth-options/', views.webauthn_auth_options, name='webauthn_auth_options'),
    path('api/security/webauthn-auth-verify/', views.webauthn_auth_verify, name='webauthn_auth_verify'),
    path('api/chat-lock/toggle/', views.toggle_chat_lock, name='toggle_chat_lock'),
    path('api/chat-lock/status/', views.get_locked_chats_status, name='get_locked_chats_status'),
    path('api/chat-lock/lock-now/', views.lock_session_now, name='lock_session_now'),
    path('api/chat-lock/unlock-clear/', views.unlock_and_clear_chat, name='unlock_and_clear_chat'),
    # ── Sandesh Chat Pinning ──────────────────────────────────────
    path('api/chat-pin/toggle/', views.toggle_chat_pin, name='toggle_chat_pin'),
    path('api/chat-pin/status/', views.get_pinned_chats_status, name='get_pinned_chats_status'),
    # ── Sandesh Mute Notifications ────────────────────────────────
    path('api/chat-mute/set/', views.set_chat_mute, name='set_chat_mute'),
    path('api/chat-mute/status/', views.get_muted_chats_status, name='get_muted_chats_status'),
    # Professional message deletion
    path('api/message/<int:message_id>/remove-my-view/', views.remove_from_my_view, name='remove_from_my_view'),
    path('api/message/<int:message_id>/delete-for-all/', views.delete_for_all, name='delete_for_all'),
    path('api/message/<int:message_id>/edit/', views.edit_message, name='edit_message'),
    path('api/message/<int:message_id>/view-once-opened/', views.mark_view_once_opened, name='mark_view_once_opened'),
    path('api/message/<int:message_id>/info/', views.direct_message_info, name='direct_message_info'),
    # Clear all chat history
    path('api/clear-chat/<str:username>/', views.clear_chat, name='clear_chat'),
    
    # Moments (Temporary Updates)
    path('api/moments/', views.get_moments, name='get_moments'),
    path('api/moments/upload/', views.upload_moment, name='upload_moment'),
    path('api/moments/upload-progress/', views.upload_moment_progress, name='upload_moment_progress'),
    path('api/moments/upload-cancel/', views.cancel_moment_upload, name='cancel_moment_upload'),
    path('api/moments/privacy/', views.moment_privacy_settings, name='moment_privacy_settings'),
    path('api/moments/<int:moment_id>/', views.delete_moment, name='delete_moment'),
    path('api/moments/<int:moment_id>/caption/', views.edit_moment_caption, name='edit_moment_caption'),
    path('api/moments/<int:moment_id>/view/', views.view_moment, name='view_moment'),
    path('api/moments/<int:moment_id>/react/', views.react_moment, name='react_moment'),
    path('api/moments/<int:moment_id>/verify-media/', views.verify_moment_media, name='verify_moment_media'),

    # Cloudinary Notification Webhook
    path('api/webhooks/cloudinary/', views.cloudinary_webhook, name='cloudinary_webhook'),
    
    # Spotify Integration
    path('api/spotify/search/', views.spotify_search, name='spotify_search'),

    # ── Group Chat ────────────────────────────────────────────────
    path('api/groups/create/', views.group_create, name='group_create'),
    path('api/groups/list/', views.group_list, name='group_list'),
    path('api/groups/<int:group_id>/', views.group_info, name='group_info'),
    path('api/groups/<int:group_id>/update/', views.group_update, name='group_update'),
    path('api/groups/<int:group_id>/members/add/', views.group_add_members, name='group_add_members'),
    path('api/groups/<int:group_id>/members/remove/', views.group_remove_member, name='group_remove_member'),
    path('api/groups/<int:group_id>/clear/', views.clear_group_chat, name='clear_group_chat'),
    path('api/groups/<int:group_id>/members/leave/', views.group_leave, name='group_leave'),
    path('api/groups/<int:group_id>/members/role/', views.group_change_role, name='group_change_role'),
    path('api/groups/<int:group_id>/history/', views.group_message_history, name='group_message_history'),
    path('api/groups/messages/<int:message_id>/reads/', views.group_message_reads, name='group_message_reads'),
    path('api/groups/invites/pending/', views.pending_group_invites, name='pending_group_invites'),
    path('api/groups/invites/<int:invite_id>/respond/', views.group_invite_respond, name='group_invite_respond'),

    # ── End-to-End Encryption (E2EE) ──────────────────────────────
    path('api/e2e/public-key/', views.e2e_save_public_key, name='e2e_save_public_key'),
    path('api/e2e/public-key/<str:username>/', views.e2e_get_public_key, name='e2e_get_public_key'),
    path('api/groups/<int:group_id>/e2e-member-keys/', views.e2e_get_group_member_keys, name='e2e_get_group_member_keys'),
    path('api/groups/<int:group_id>/e2e-key/', views.e2e_group_key, name='e2e_group_key'),
    path('api/groups/<int:group_id>/e2e-keys/', views.e2e_group_key, name='e2e_save_group_keys'),
    path('api/groups/<int:group_id>/e2e-request-key/', views.e2e_request_group_key, name='e2e_request_group_key'),

    # ── All Files & Media, Storage Management & Starred Messages ──
    path('api/chat-media/', views.chat_media_api, name='chat_media_api'),
    path('api/messages/<int:message_id>/star/', views.toggle_star_message, name='toggle_star_message'),
    path('api/messages/forward/', views.forward_messages, name='forward_messages'),
    path('api/starred-messages/', views.starred_messages_api, name='starred_messages_api'),
    path('api/storage/batch-delete/', views.batch_storage_delete, name='batch_storage_delete'),

    # ── Location Sharing (Current & Live Tracking) ───────────────────
    path('api/location/send/', views.send_location, name='send_location'),
    path('api/location/update/', views.update_live_location, name='update_live_location'),
    path('api/location/stop/', views.stop_live_location, name='stop_live_location'),
]

