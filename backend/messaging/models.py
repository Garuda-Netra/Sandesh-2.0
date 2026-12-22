"""
Messaging Models

Message content is stored as plain text.
"""

from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.db.models.signals import post_delete
from django.dispatch import receiver
from datetime import timedelta


class Message(models.Model):
    """
    Stores a single message between two users.
    """
    MESSAGE_TYPE_TEXT = 'text'
    MESSAGE_TYPE_FILE = 'file'
    MESSAGE_TYPE_IMAGE = 'image'
    MESSAGE_TYPE_VIDEO = 'video'
    MESSAGE_TYPE_CALL = 'call'
    MESSAGE_TYPE_LOCATION = 'location'

    MESSAGE_TYPES = [
        (MESSAGE_TYPE_TEXT, 'Text'),
        (MESSAGE_TYPE_FILE, 'File'),
        (MESSAGE_TYPE_IMAGE, 'Image'),
        (MESSAGE_TYPE_VIDEO, 'Video'),
        (MESSAGE_TYPE_CALL, 'Call Log'),
        (MESSAGE_TYPE_LOCATION, 'Location'),
    ]

    sender = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='sent_messages'
    )
    receiver = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='received_messages'
    )

    # Plain text message content
    message = models.TextField(
        blank=True,
        default='',
        help_text='Plain text message content'
    )

    # For files: original filename and MIME type
    original_filename = models.CharField(max_length=255, blank=True, default='')
    mime_type = models.CharField(max_length=100, blank=True, default='')

    # Uploaded file storage
    file = models.FileField(
        upload_to='files/',
        null=True,
        blank=True,
    )
    file_name = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text='Display name shown to users (original filename)'
    )

    message_type = models.CharField(
        max_length=10,
        choices=MESSAGE_TYPES,
        default=MESSAGE_TYPE_TEXT
    )

    replied_moment = models.ForeignKey(
        'Moment',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='replies',
        help_text='If this message is a reply to a moment, stores a reference to it'
    )
    reply_to = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='direct_replies',
        help_text='Optional parent message being directly replied to'
    )
    is_forwarded = models.BooleanField(
        default=False,
        help_text='True when forwarded from another conversation'
    )

    # Per-user soft removal from group history
    hidden_for_users = models.ManyToManyField(
        User,
        blank=True,
        related_name='hidden_group_messages',
        help_text='Users for whom this group message is hidden',
    )

    reply_to = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='replies',
        help_text='Optional parent group message being directly replied to'
    )
    is_forwarded = models.BooleanField(
        default=False,
        help_text='True when forwarded from another conversation'
    )

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # Delivery / read tracking (updated via WebSocket signals)
    is_delivered = models.BooleanField(default=False)
    delivered_at = models.DateTimeField(null=True, blank=True, db_index=True)
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True, db_index=True)

    # Soft-delete: hide from both parties (legacy)
    deleted_by_sender = models.BooleanField(default=False)
    deleted_by_receiver = models.BooleanField(default=False)

    # Professional deletion: Remove from My View (per-user hidden list)
    hidden_for_users = models.ManyToManyField(
        User,
        blank=True,
        related_name='hidden_messages',
        help_text='Users for whom this message is hidden ("Remove from My View")',
    )

    # Professional deletion: Delete for All Participants
    is_deleted_for_all = models.BooleanField(
        default=False,
        help_text='True when sender deleted the message for all participants',
    )

    # Message Editing (allowed within 24 hours of timestamp)
    is_edited = models.BooleanField(
        default=False,
        help_text='True if the message has been edited by the sender',
    )
    edited_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp of the most recent edit',
    )

    # ── End-to-End Encryption (AES-GCM-256) ────────────────────────────────
    is_encrypted = models.BooleanField(
        default=False,
        help_text='Indicates if the message content is end-to-end encrypted'
    )
    encryption_iv = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text='Base64-encoded AES-GCM initialization vector'
    )

    # ── View Once (Disappearing Media) ────────────────────────────────────
    is_view_once = models.BooleanField(
        default=False,
        help_text='View once media that disappears permanently after viewing'
    )
    view_once_opened = models.BooleanField(
        default=False,
        help_text='True once opened by recipient'
    )
    view_once_opened_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when view-once media was opened'
    )

    # ── Location Sharing ──────────────────────────────────────────────────
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    location_name = models.CharField(max_length=255, blank=True, default='')
    location_address = models.CharField(max_length=500, blank=True, default='')
    is_live_location = models.BooleanField(default=False)
    live_duration = models.IntegerField(default=0)  # in seconds (e.g. 900 for 15m, 3600 for 1h, 28800 for 8h)
    live_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    is_live_ended = models.BooleanField(default=False)
    live_ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['timestamp']
        verbose_name = 'Message'
        verbose_name_plural = 'Messages'
        indexes = [
            models.Index(fields=['sender', 'receiver', 'timestamp']),
            models.Index(fields=['receiver', 'is_delivered']),
            models.Index(fields=['receiver', 'is_read']),
        ]

    def __str__(self):
        return (
            f'[{self.message_type}] {self.sender.username} → '
            f'{self.receiver.username} @ {self.timestamp:%Y-%m-%d %H:%M}'
        )


class CallLog(models.Model):
    """
    Records voice/video call events for display in the chat timeline.
    """
    CALL_VOICE = 'voice'
    CALL_VIDEO = 'video'
    CALL_TYPES = [
        (CALL_VOICE, 'Voice Call'),
        (CALL_VIDEO, 'Video Call'),
    ]

    STATUS_INITIATED = 'initiated'
    STATUS_ACCEPTED = 'accepted'
    STATUS_REJECTED = 'rejected'
    STATUS_MISSED = 'missed'
    STATUS_ENDED = 'ended'
    CALL_STATUSES = [
        (STATUS_INITIATED, 'Initiated'),
        (STATUS_ACCEPTED, 'Accepted'),
        (STATUS_REJECTED, 'Rejected'),
        (STATUS_MISSED, 'Missed'),
        (STATUS_ENDED, 'Ended'),
    ]

    caller = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='initiated_calls'
    )
    callee = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='received_calls'
    )
    call_type = models.CharField(max_length=10, choices=CALL_TYPES)
    status = models.CharField(
        max_length=15, choices=CALL_STATUSES, default=STATUS_INITIATED
    )
    started_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)

    @property
    def duration_seconds(self):
        if self.ended_at and self.started_at:
            return int((self.ended_at - self.started_at).total_seconds())
        return 0

    class Meta:
        ordering = ['-started_at']

    def __str__(self):
        return (
            f'{self.call_type.upper()} {self.caller.username} → '
            f'{self.callee.username} [{self.status}]'
        )


class Moment(models.Model):
    """
    Stores a 24-hour temporary update (story) for a user.
    """
    MOMENT_TYPE_IMAGE = 'image'
    MOMENT_TYPE_VIDEO = 'video'
    MOMENT_TYPE_TEXT = 'text'

    MOMENT_TYPES = [
        (MOMENT_TYPE_IMAGE, 'Image'),
        (MOMENT_TYPE_VIDEO, 'Video'),
        (MOMENT_TYPE_TEXT, 'Text'),
    ]

    PRIVACY_ALL = 'all'
    PRIVACY_EXCLUDE = 'exclude'
    PRIVACY_ONLY = 'only'

    PRIVACY_CHOICES = [
        (PRIVACY_ALL, 'My Contacts'),
        (PRIVACY_EXCLUDE, 'My Contacts Except...'),
        (PRIVACY_ONLY, 'Only Share With...'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='moments')
    media = models.FileField(upload_to='moments/', null=True, blank=True)
    text_content = models.TextField(blank=True, default='')
    caption = models.CharField(max_length=255, blank=True, default='')
    moment_type = models.CharField(max_length=10, choices=MOMENT_TYPES, default=MOMENT_TYPE_IMAGE)
    
    # Privacy fields (status privacy)
    privacy_type = models.CharField(
        max_length=10,
        choices=PRIVACY_CHOICES,
        default=PRIVACY_ALL,
        db_index=True
    )
    privacy_users = models.ManyToManyField(
        User,
        related_name='targeted_moments',
        blank=True,
        help_text="Excluded users if 'exclude', or allowed users if 'only'"
    )

    # Soundtrack fields
    song_file = models.FileField(upload_to='moments/songs/', null=True, blank=True)
    spotify_track_id = models.CharField(max_length=255, blank=True, default='')
    spotify_track_info = models.JSONField(null=True, blank=True, help_text="Caches title, artist, and album art for faster loading")
    reactions = models.JSONField(default=list, blank=True, null=True, help_text="List of user reactions: [{'user_id', 'username', 'avatar', 'emoji', 'timestamp'}]")

    viewers = models.ManyToManyField(User, related_name='viewed_moments', blank=True)

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-timestamp']

    def save(self, *args, **kwargs):
        if not self.expires_at:
            # Set expiration to 24 hours from now
            self.expires_at = timezone.now() + timedelta(hours=24)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Moment by {self.user.username} at {self.timestamp}"


class MomentPrivacySetting(models.Model):
    """
    Stores default status/moment privacy preferences for a user,
    similar to Status Privacy settings.
    """
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='moment_privacy_setting'
    )
    privacy_type = models.CharField(
        max_length=10,
        choices=Moment.PRIVACY_CHOICES,
        default=Moment.PRIVACY_ALL
    )
    custom_users = models.ManyToManyField(
        User,
        related_name='default_moment_privacy_users',
        blank=True,
        help_text="Default excluded users or allowed users"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Moment Privacy Setting'
        verbose_name_plural = 'Moment Privacy Settings'

    def __str__(self):
        return f"{self.user.username}'s Moment Privacy ({self.privacy_type})"


@receiver(post_delete, sender=Moment)
def auto_delete_moment_media_on_delete(sender, instance, **kwargs):
    """
    Deletes the media and song files from storage/Cloudinary when the Moment is deleted.
    """
    from .media_cleanup import delete_media_from_storage
    if instance.media:
        delete_media_from_storage(
            instance.media,
            message_type='video' if instance.moment_type == Moment.MOMENT_TYPE_VIDEO else 'image',
        )
    if instance.song_file:
        delete_media_from_storage(instance.song_file, mime_type='audio/mpeg')

@receiver(post_delete, sender=Message)
def auto_delete_message_media_on_delete(sender, instance, **kwargs):
    """
    Deletes the file attached to a Message from storage/Cloudinary when deleted.
    """
    from .media_cleanup import delete_media_from_storage, is_post_delete_cleanup_suppressed
    if is_post_delete_cleanup_suppressed():
        return
    if instance.file:
        delete_media_from_storage(
            instance.file,
            mime_type=getattr(instance, 'mime_type', '') or '',
            message_type=getattr(instance, 'message_type', '') or '',
            fallback_name=getattr(instance, 'original_filename', '') or getattr(instance, 'file_name', '') or '',
        )


class ChatSetting(models.Model):
    """
    Stores per-chat configuration such as message retention periods.
    """
    RETENTION_CHOICES = [
        (2, '2 Days'),
        (7, '1 Week'),
        (30, '1 Month'),
    ]

    user1 = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    user2 = models.ForeignKey(User, on_delete=models.CASCADE, related_name='+')
    retention_days = models.IntegerField(default=2, choices=RETENTION_CHOICES)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('user1', 'user2')
        indexes = [
            models.Index(fields=['user1', 'user2']),
        ]

    def __str__(self):
        return f"Settings for {self.user1.username} & {self.user2.username}"


# ---------------------------------------------------------------------------
# Group Chat Models
# ---------------------------------------------------------------------------
class Group(models.Model):
    """
    Stores a group / community.
    The creator is automatically assigned as 'owner' via GroupMembership.
    """
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default='')
    avatar = models.ImageField(upload_to='group_avatars/', null=True, blank=True)
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True,
        related_name='created_groups',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        verbose_name = 'Group'
        verbose_name_plural = 'Groups'

    def __str__(self):
        return self.name

    @property
    def member_count(self):
        return self.memberships.count()


class GroupMembership(models.Model):
    """
    Tracks membership and role within a group.
    Roles: owner (irrevocable creator), admin, member.
    """
    ROLE_OWNER = 'owner'
    ROLE_ADMIN = 'admin'
    ROLE_MEMBER = 'member'
    ROLE_CHOICES = [
        (ROLE_OWNER, 'Owner'),
        (ROLE_ADMIN, 'Admin'),
        (ROLE_MEMBER, 'Member'),
    ]

    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name='memberships'
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='group_memberships'
    )
    role = models.CharField(
        max_length=10, choices=ROLE_CHOICES, default=ROLE_MEMBER,
    )
    joined_at = models.DateTimeField(auto_now_add=True)
    cleared_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when the user last cleared the group chat.")
    muted = models.BooleanField(default=False)

    class Meta:
        unique_together = ('group', 'user')
        verbose_name = 'Group Membership'
        verbose_name_plural = 'Group Memberships'
        indexes = [
            models.Index(fields=['group', 'user']),
            models.Index(fields=['user']),
        ]

    def __str__(self):
        return f'{self.user.username} in {self.group.name} [{self.role}]'

    @property
    def is_admin_or_owner(self):
        return self.role in (self.ROLE_OWNER, self.ROLE_ADMIN)


class GroupInvite(models.Model):
    """
    Tracks group invitations sent to users.
    """
    STATUS_PENDING = 'pending'
    STATUS_ACCEPTED = 'accepted'
    STATUS_DECLINED = 'declined'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_ACCEPTED, 'Accepted'),
        (STATUS_DECLINED, 'Declined'),
    ]

    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name='invites'
    )
    inviter = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='sent_group_invites'
    )
    invitee = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name='received_group_invites'
    )
    status = models.CharField(
        max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('group', 'invitee')
        verbose_name = 'Group Invite'
        verbose_name_plural = 'Group Invites'
        ordering = ['-created_at']

    def __str__(self):
        return f'Invite to {self.invitee.username} for {self.group.name} by {self.inviter.username}'



class GroupMessage(models.Model):
    """
    Stores a single message within a group.
    System messages (join, leave, admin changes) use is_system_message=True.
    """
    MESSAGE_TYPE_TEXT = 'text'
    MESSAGE_TYPE_FILE = 'file'
    MESSAGE_TYPE_IMAGE = 'image'
    MESSAGE_TYPE_VIDEO = 'video'
    MESSAGE_TYPE_SYSTEM = 'system'
    MESSAGE_TYPE_LOCATION = 'location'

    MESSAGE_TYPES = [
        (MESSAGE_TYPE_TEXT, 'Text'),
        (MESSAGE_TYPE_FILE, 'File'),
        (MESSAGE_TYPE_IMAGE, 'Image'),
        (MESSAGE_TYPE_VIDEO, 'Video'),
        (MESSAGE_TYPE_SYSTEM, 'System'),
        (MESSAGE_TYPE_LOCATION, 'Location'),
    ]

    group = models.ForeignKey(
        Group, on_delete=models.CASCADE, related_name='messages'
    )
    sender = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True,
        related_name='sent_group_messages',
    )
    message = models.TextField(blank=True, default='')
    message_type = models.CharField(
        max_length=10, choices=MESSAGE_TYPES, default=MESSAGE_TYPE_TEXT,
    )

    # File support
    file = models.FileField(upload_to='group_files/', null=True, blank=True)
    file_name = models.CharField(max_length=255, null=True, blank=True)
    original_filename = models.CharField(max_length=255, blank=True, default='')
    mime_type = models.CharField(max_length=100, blank=True, default='')

    # System messages (e.g. "User joined the group")
    is_system_message = models.BooleanField(default=False)

    # ── End-to-End Encryption (AES-GCM-256) ────────────────────────────────
    is_encrypted = models.BooleanField(
        default=False,
        help_text='Indicates if the group message content is end-to-end encrypted'
    )
    encryption_iv = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text='Base64-encoded AES-GCM initialization vector'
    )

    # ── View Once (Disappearing Media) ────────────────────────────────────
    is_view_once = models.BooleanField(
        default=False,
        help_text='View once media that disappears permanently after viewing'
    )
    view_once_opened = models.BooleanField(
        default=False,
        help_text='True once opened'
    )
    view_once_opened_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when view-once media was opened'
    )

    # ── Location Sharing ──────────────────────────────────────────────────
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    location_name = models.CharField(max_length=255, blank=True, default='')
    location_address = models.CharField(max_length=500, blank=True, default='')
    is_live_location = models.BooleanField(default=False)
    live_duration = models.IntegerField(default=0)  # in seconds
    live_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    is_live_ended = models.BooleanField(default=False)
    live_ended_at = models.DateTimeField(null=True, blank=True)

    # Message Editing (allowed within 24 hours of timestamp)
    is_edited = models.BooleanField(
        default=False,
        help_text='True if the group message has been edited by the sender',
    )
    edited_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp of the most recent edit',
    )

    # Per-user soft removal from group history
    hidden_for_users = models.ManyToManyField(
        User,
        blank=True,
        related_name='hidden_group_messages',
        help_text='Users for whom this group message is hidden',
    )

    reply_to = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='group_replies',
        help_text='Optional parent group message being directly replied to'
    )
    is_forwarded = models.BooleanField(
        default=False,
        help_text='True when forwarded from another conversation'
    )

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['timestamp']
        verbose_name = 'Group Message'
        verbose_name_plural = 'Group Messages'
        indexes = [
            models.Index(fields=['group', 'timestamp']),
        ]

    def __str__(self):
        sender_name = self.sender.username if self.sender else 'System'
        return f'[{self.group.name}] {sender_name} @ {self.timestamp:%Y-%m-%d %H:%M}'


class GroupMessageRead(models.Model):
    """
    Tracks which users have read a specific group message.
    """
    message = models.ForeignKey(GroupMessage, on_delete=models.CASCADE, related_name='read_receipts')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='read_group_messages')
    read_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        unique_together = ('message', 'user')
        verbose_name = 'Group Message Read Receipt'
        verbose_name_plural = 'Group Message Read Receipts'
        indexes = [
            models.Index(fields=['message', 'user']),
        ]

    def __str__(self):
        return f'{self.user.username} read {self.message.id} at {self.read_at:%Y-%m-%d %H:%M}'


class GroupMessageDelivery(models.Model):
    """
    Tracks which users have received (delivered) a specific group message.
    """
    message = models.ForeignKey(GroupMessage, on_delete=models.CASCADE, related_name='delivery_receipts')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='delivered_group_messages')
    delivered_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        unique_together = ('message', 'user')
        verbose_name = 'Group Message Delivery Receipt'
        verbose_name_plural = 'Group Message Delivery Receipts'
        indexes = [
            models.Index(fields=['message', 'user']),
        ]

class StarredMessage(models.Model):
    """
    Stores user-starred / bookmarked messages for quick access in direct and group chats.
    """
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='starred_messages')
    message = models.ForeignKey(Message, null=True, blank=True, on_delete=models.CASCADE, related_name='starred_by_users')
    group_message = models.ForeignKey(GroupMessage, null=True, blank=True, on_delete=models.CASCADE, related_name='starred_by_users')
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Starred Message'
        verbose_name_plural = 'Starred Messages'
        indexes = [
            models.Index(fields=['user', 'created_at']),
            models.Index(fields=['user', 'message']),
            models.Index(fields=['user', 'group_message']),
        ]

    def __str__(self):
        msg_id = self.message_id or self.group_message_id
        is_grp = 'Group' if self.group_message_id else 'Direct'
        return f'{self.user.username} starred {is_grp} Message {msg_id}'



class GroupE2EKey(models.Model):
    """
    Stores the AES-256 group encryption key, encrypted with the member's ECDH public key.
    The server cannot decrypt this key; only the member with their private key can decrypt it.
    """
    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name='e2e_keys'
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='group_e2e_keys'
    )
    sender = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='distributed_group_keys'
    )
    encrypted_key = models.TextField(
        help_text="Base64 ciphertext of AES group key encrypted with user's ECDH public key"
    )
    encryption_iv = models.CharField(
        max_length=64,
        blank=True,
        default='',
        help_text='Base64 IV used when encrypting the group key'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('group', 'user')
        verbose_name = 'Group E2E Key'
        verbose_name_plural = 'Group E2E Keys'

    def __str__(self):
        return f'GroupE2EKey for {self.user.username} in {self.group.name}'


@receiver(post_delete, sender=GroupMessage)
def auto_delete_group_message_file_on_delete(sender, instance, **kwargs):
    """Deletes the file attached to a GroupMessage from storage/Cloudinary when deleted."""
    from .media_cleanup import delete_media_from_storage
    if instance.file:
        delete_media_from_storage(
            instance.file,
            mime_type=getattr(instance, 'mime_type', '') or '',
            message_type=getattr(instance, 'message_type', '') or '',
            fallback_name=getattr(instance, 'original_filename', '') or getattr(instance, 'file_name', '') or '',
        )


@receiver(post_delete, sender=Group)
def auto_delete_group_avatar_on_delete(sender, instance, **kwargs):
    """Deletes the avatar file when a Group is deleted."""
    from .media_cleanup import delete_media_from_storage
    if instance.avatar:
        delete_media_from_storage(instance.avatar, message_type='image')


# ---------------------------------------------------------------------------
# Auto-Wish System Models
# ---------------------------------------------------------------------------
class AutoWishEvent(models.Model):
    EVENT_TYPE_BIRTHDAY = 'birthday'
    EVENT_TYPE_ANNIVERSARY = 'anniversary'
    EVENT_TYPE_CUSTOM = 'custom'
    EVENT_TYPES = [
        (EVENT_TYPE_BIRTHDAY, 'Birthday'),
        (EVENT_TYPE_ANNIVERSARY, 'Anniversary'),
        (EVENT_TYPE_CUSTOM, 'Custom'),
    ]

    LANGUAGE_ENGLISH = 'english'
    LANGUAGE_HINGLISH = 'hinglish'
    LANGUAGES = [
        (LANGUAGE_ENGLISH, 'English'),
        (LANGUAGE_HINGLISH, 'Hinglish'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='auto_wish_events')
    target_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='received_auto_wishes', null=True, blank=True)
    event_type = models.CharField(max_length=20, choices=EVENT_TYPES, default=EVENT_TYPE_BIRTHDAY)
    custom_event_name = models.CharField(max_length=100, blank=True, null=True, help_text="Used when event_type is Custom")
    event_date = models.DateField()
    language_preference = models.CharField(max_length=20, choices=LANGUAGES, default=LANGUAGE_ENGLISH)
    scheduled_message = models.TextField(blank=True, default='')
    is_approved = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Auto Wish Event'
        verbose_name_plural = 'Auto Wish Events'

    def __str__(self):
        target = self.target_user.username if self.target_user else self.user.username
        return f"{self.user.username}'s {self.event_type} for {target} on {self.event_date}"

class AutoWishMessage(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='auto_wish_messages')
    message = models.TextField()
    is_delivered = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        verbose_name = 'Auto Wish Message'
        verbose_name_plural = 'Auto Wish Messages'

    def __str__(self):
        return f"Wish for {self.user.username} (Delivered: {self.is_delivered})"


# ---------------------------------------------------------------------------
# Chat Lock & User Security Models
# ---------------------------------------------------------------------------
class UserSecurityCredential(models.Model):
    """
    Stores security credentials for chat locking:
    - Hashed PIN (PBKDF2)
    - Biometric WebAuthn platform authenticator credentials (Fingerprint/Touch ID/Face ID)
    - Rate-limiting counters to prevent brute-force attacks
    """
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='security_credential'
    )
    pin_hash = models.CharField(max_length=255, blank=True, default='')
    biometric_enabled = models.BooleanField(default=False)
    biometric_credential_id = models.TextField(blank=True, default='')
    biometric_public_key = models.TextField(blank=True, default='')
    failed_attempts = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'User Security Credential'
        verbose_name_plural = 'User Security Credentials'

    def __str__(self):
        return f"Security credentials for {self.user.username}"

    @property
    def has_pin(self):
        return bool(self.pin_hash)


class ChatLock(models.Model):
    """
    Tracks locked chats for a specific user.
    Each user can individually lock direct chats, group chats, or saved messages.
    """
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='chat_locks'
    )
    locked_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+'
    )
    locked_group = models.ForeignKey(
        'Group',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+'
    )
    is_self_chat = models.BooleanField(
        default=False,
        help_text="True if the user has locked their Saved Messages"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Chat Lock'
        verbose_name_plural = 'Chat Locks'
        unique_together = [
            ('user', 'locked_user'),
            ('user', 'locked_group'),
        ]
        indexes = [
            models.Index(fields=['user', 'locked_user']),
            models.Index(fields=['user', 'locked_group']),
        ]

    def __str__(self):
        target = "Saved Messages" if self.is_self_chat else (
            self.locked_user.username if self.locked_user else (
                self.locked_group.name if self.locked_group else "Unknown"
            )
        )
        return f"{self.user.username} locked {target}"


# ---------------------------------------------------------------------------
# Pinned Chat Models
# ---------------------------------------------------------------------------
class PinnedChat(models.Model):
    """
    Tracks pinned chats for a specific user.
    Each user can pin direct chats, group chats, or saved messages to keep them at the top.
    """
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='pinned_chats'
    )
    pinned_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+'
    )
    pinned_group = models.ForeignKey(
        'Group',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+'
    )
    is_self_chat = models.BooleanField(
        default=False,
        help_text="True if the user has pinned their Saved Messages"
    )
    pinned_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name = 'Pinned Chat'
        verbose_name_plural = 'Pinned Chats'
        ordering = ['-pinned_at']
        unique_together = [
            ('user', 'pinned_user'),
            ('user', 'pinned_group'),
        ]
        indexes = [
            models.Index(fields=['user', 'pinned_user']),
            models.Index(fields=['user', 'pinned_group']),
            models.Index(fields=['user', '-pinned_at']),
        ]

    def __str__(self):
        target = "Saved Messages" if self.is_self_chat else (
            self.pinned_user.username if self.pinned_user else (
                self.pinned_group.name if self.pinned_group else "Unknown"
            )
        )
        return f"{self.user.username} pinned {target} at {self.pinned_at}"


class MutedChat(models.Model):
    """
    Tracks notification mute preferences per user for direct chats or groups,
    with timed/permanent durations and optional @mention notification bypass.
    """
    DURATION_8H = '8h'
    DURATION_1W = '1w'
    DURATION_ALWAYS = 'always'
    DURATION_CHOICES = [
        (DURATION_8H, '8 Hours'),
        (DURATION_1W, '1 Week'),
        (DURATION_ALWAYS, 'Always'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='muted_chats',
    )
    muted_user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+',
    )
    muted_group = models.ForeignKey(
        'Group',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+',
    )
    is_self_chat = models.BooleanField(default=False)
    duration = models.CharField(
        max_length=12,
        choices=DURATION_CHOICES,
        default=DURATION_ALWAYS,
    )
    muted_until = models.DateTimeField(null=True, blank=True)
    notify_on_mention = models.BooleanField(
        default=True,
        help_text="If true, still notify the user when explicitly mentioned with @username or @all.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Muted Chat'
        verbose_name_plural = 'Muted Chats'
        unique_together = [
            ('user', 'muted_user'),
            ('user', 'muted_group'),
        ]
        indexes = [
            models.Index(fields=['user', 'muted_user']),
            models.Index(fields=['user', 'muted_group']),
            models.Index(fields=['muted_until']),
        ]

    def __str__(self):
        target = "Saved Messages" if self.is_self_chat else (
            self.muted_user.username if self.muted_user else (
                self.muted_group.name if self.muted_group else "Unknown"
            )
        )
        return f"{self.user.username} muted {target} ({self.duration})"

    @classmethod
    def serialize_map_for_user(cls, user):
        """Prune expired timed mutes for `user` and return active mute config maps."""
        now = timezone.now()
        expired_qs = cls.objects.filter(user=user, muted_until__isnull=False, muted_until__lte=now)
        if expired_qs.exists():
            expired_group_ids = list(expired_qs.filter(muted_group__isnull=False).values_list('muted_group_id', flat=True))
            expired_qs.delete()
            if expired_group_ids:
                GroupMembership.objects.filter(user=user, group_id__in=expired_group_ids).update(muted=False)

        active = cls.objects.filter(user=user).select_related('muted_user', 'muted_group')
        direct_map = {}
        group_map = {}
        saved_entry = None
        for m in active:
            payload = {
                'duration': m.duration,
                'muted_until': m.muted_until.isoformat() if m.muted_until else None,
                'notify_on_mention': bool(m.notify_on_mention),
            }
            if m.is_self_chat:
                saved_entry = payload
            elif m.muted_group_id:
                group_map[str(m.muted_group_id)] = payload
            elif m.muted_user_id and m.muted_user:
                direct_map[m.muted_user.username] = payload
        return {
            'direct': direct_map,
            'group': group_map,
            'saved': saved_entry,
        }



