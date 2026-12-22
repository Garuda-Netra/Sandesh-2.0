"""
Users Models

UserProfile extends Django's built-in User with:
  - Avatar support
  - Online status tracking
"""

from django.db import models
from django.contrib.auth.models import User
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.utils import timezone


class UserProfile(models.Model):
    """
    Extended profile for each registered user.
    """
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='profile'
    )

    created_at = models.DateTimeField(default=timezone.now, editable=False)

    avatar = models.ImageField(
        upload_to='avatars/',
        null=True,
        blank=True
    )

    # Durable Cloudinary / external storage fields
    profile_image_url = models.URLField(
        max_length=500,
        blank=True,
        default='',
        help_text="Durable permanent HTTPS URL for user's profile avatar"
    )
    avatar_public_id = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text="Cloudinary public ID for managing and deleting previous avatars"
    )

    @property
    def avatar_url(self):
        """
        Safely returns a permanent, secure (HTTPS) URL for the user's avatar.
        Prioritizes durable profile_image_url (Cloudinary). Falls back to avatar ImageField.
        Returns None if avatar is not set or inaccessible.
        """
        if self.profile_image_url:
            return self.profile_image_url

        if self.avatar and hasattr(self.avatar, 'name') and self.avatar.name:
            try:
                # If using local filesystem storage, verify that file actually exists on disk.
                # If the disk was wiped (e.g. Render restart/deploy), return None so UI
                # falls back cleanly instead of breaking and 404ing.
                if hasattr(self.avatar, 'path'):
                    import os
                    if not os.path.exists(self.avatar.path):
                        return None
                url = self.avatar.url
                if url:
                    if url.startswith('http://res.cloudinary.com'):
                        url = 'https://res.cloudinary.com' + url[23:]
                    return url
            except Exception:
                pass
        return None

    # Simple online indicator -- updated via WebSocket connect/disconnect
    is_online = models.BooleanField(default=False)

    last_seen = models.DateTimeField(auto_now=True)

    bio = models.CharField(max_length=200, blank=True, default='')

    phone_number = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        unique=True,
        help_text="User's verified phone number with country code"
    )

    # ── End-to-End Encryption (Web Crypto ECDH P-256 Public Key in JWK format) ──
    e2e_public_key = models.JSONField(
        null=True,
        blank=True,
        help_text="User's ECDH P-256 public key (JWK format) for end-to-end encryption"
    )

    # ── Hidden / removed contacts (one-way) ────────────────────────────────
    hidden_users = models.ManyToManyField(
        'self',
        symmetrical=False,
        blank=True,
        related_name='hidden_by',
        help_text="Profiles hidden from this user's contact list."
    )

    # ── Blocked contacts (one-way) ─────────────────────────────────────────
    # Blocked users are hidden from contact lists and chat delivery is disabled.
    blocked_users = models.ManyToManyField(
        'self',
        symmetrical=False,
        blank=True,
        related_name='blocked_by',
        help_text="Profiles blocked by this user."
    )

    # ── Soft-delete fields ──────────────────────────────────────────────────
    is_active_account = models.BooleanField(
        default=True,
        help_text='False = account soft-deleted by owner.'
    )
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when the account was soft-deleted.'
    )

    # ── Clerk authentication & lockout synchronization ──────────────────────
    clerk_user_id = models.CharField(
        max_length=128,
        unique=True,
        null=True,
        blank=True,
        db_index=True,
        help_text='Verified Clerk user ID (sub) linked to this account.'
    )
    clerk_banned = models.BooleanField(
        default=False,
        help_text='True if the linked Clerk account is banned.'
    )
    clerk_locked = models.BooleanField(
        default=False,
        help_text='True if the linked Clerk account is locked.'
    )
    clerk_lockout_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Optional expiration timestamp for a temporary Clerk lockout.'
    )
    clerk_deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text='Timestamp when the linked Clerk account was deleted.'
    )
    clerk_last_event_updated_at = models.BigIntegerField(
        null=True,
        blank=True,
        help_text='Last Clerk user.updated_at (epoch ms) processed for ordering.'
    )
    clerk_last_event_timestamp = models.BigIntegerField(
        null=True,
        blank=True,
        help_text='Last Clerk webhook event timestamp (epoch ms) tie-breaker.'
    )

    class Meta:
        verbose_name = 'User Profile'
        verbose_name_plural = 'User Profiles'

    def __str__(self):
        return f'Profile of {self.user.username}'

    @property
    def display_name(self):
        return self.user.get_full_name() or self.user.username

    GRACE_PERIOD_DAYS = 30

    @property
    def is_pending_deletion(self):
        """Returns True if the account is in temporary deactivation / grace period."""
        return not self.is_active_account and self.deleted_at is not None

    @property
    def deletion_deadline(self):
        """Timestamp when the account will be permanently purged."""
        if not self.deleted_at:
            return None
        from datetime import timedelta
        return self.deleted_at + timedelta(days=self.GRACE_PERIOD_DAYS)

    @property
    def days_until_deletion(self):
        """Days remaining in grace period before permanent purge."""
        if not self.deletion_deadline:
            return None
        from django.utils import timezone
        diff_days = (self.deletion_deadline.date() - timezone.now().date()).days
        return max(0, diff_days)

    @property
    def is_deletion_expired(self):
        """True if the 30-day grace period has elapsed."""
        if not self.deletion_deadline:
            return False
        from django.utils import timezone
        return timezone.now() >= self.deletion_deadline

    @property
    def is_clerk_restricted(self):
        """True if Clerk access is banned, deleted, or currently locked."""
        if self.clerk_deleted_at is not None or self.clerk_banned:
            return True
        if self.clerk_locked:
            if self.clerk_lockout_expires_at is None:
                return True
            return timezone.now() < self.clerk_lockout_expires_at
        return False




# ---------------------------------------------------------------------------
# Signal: Auto-create UserProfile when a new User is created
# ---------------------------------------------------------------------------
@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.get_or_create(user=instance)


# ---------------------------------------------------------------------------
# Friend Request (matches migration 0007)
# ---------------------------------------------------------------------------
class FriendRequest(models.Model):
    """
    Tracks friend requests between users.
    New users are hidden from everyone until discovered via search
    and a friend request is sent and accepted.
    """
    STATUS_PENDING = 'pending'
    STATUS_ACCEPTED = 'accepted'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_ACCEPTED, 'Accepted'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    from_user = models.ForeignKey(
        UserProfile,
        on_delete=models.CASCADE,
        related_name='sent_friend_requests',
    )
    to_user = models.ForeignKey(
        UserProfile,
        on_delete=models.CASCADE,
        related_name='received_friend_requests',
    )
    status = models.CharField(
        max_length=10,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Friend Request'
        verbose_name_plural = 'Friend Requests'
        unique_together = ('from_user', 'to_user')

    def __str__(self):
        return (
            f'{self.from_user.user.username} → '
            f'{self.to_user.user.username} [{self.status}]'
        )


# ---------------------------------------------------------------------------
# Friendship (matches migration 0007)
# ---------------------------------------------------------------------------
class Friendship(models.Model):
    """
    Stores confirmed friend pairs.  user1.id is always < user2.id
    to avoid duplicate rows and simplify lookups.
    """
    user1 = models.ForeignKey(
        UserProfile,
        on_delete=models.CASCADE,
        related_name='friendships_as_user1',
    )
    user2 = models.ForeignKey(
        UserProfile,
        on_delete=models.CASCADE,
        related_name='friendships_as_user2',
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = 'Friendship'
        verbose_name_plural = 'Friendships'
        unique_together = ('user1', 'user2')

    def __str__(self):
        return (
            f'{self.user1.user.username} ↔ {self.user2.user.username}'
        )

    @classmethod
    def are_friends(cls, profile_a, profile_b):
        """Return True if a confirmed friendship exists between two profiles."""
        lo, hi = sorted([profile_a.id, profile_b.id])
        return cls.objects.filter(user1_id=lo, user2_id=hi).exists()

    @classmethod
    def add_friendship(cls, profile_a, profile_b):
        """Create a friendship with consistently ordered IDs. Returns (obj, created)."""
        lo_id, hi_id = sorted([profile_a.id, profile_b.id])
        lo = UserProfile.objects.get(pk=lo_id)
        hi = UserProfile.objects.get(pk=hi_id)
        return cls.objects.get_or_create(user1=lo, user2=hi)

    @classmethod
    def get_friend_profile_ids(cls, profile):
        """Return a set of UserProfile IDs that are friends with the given profile."""
        ids = set()
        ids.update(
            cls.objects.filter(user1=profile).values_list('user2_id', flat=True)
        )
        ids.update(
            cls.objects.filter(user2=profile).values_list('user1_id', flat=True)
        )
        return ids

# ---------------------------------------------------------------------------
# User Session (for "Devices & Active Sessions")
# ---------------------------------------------------------------------------
class UserSession(models.Model):
    """
    Tracks active devices and sessions for a user.
    """
    AUTH_PROVIDER_DJANGO = 'django'
    AUTH_PROVIDER_CLERK = 'clerk'
    AUTH_PROVIDER_CHOICES = [
        (AUTH_PROVIDER_DJANGO, 'Django'),
        (AUTH_PROVIDER_CLERK, 'Clerk'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='active_sessions')
    session_key = models.CharField(max_length=40, unique=True)
    auth_provider = models.CharField(
        max_length=20,
        choices=AUTH_PROVIDER_CHOICES,
        default=AUTH_PROVIDER_DJANGO,
        db_index=True,
    )
    clerk_user_id = models.CharField(max_length=128, null=True, blank=True, db_index=True)
    clerk_session_id = models.CharField(max_length=128, null=True, blank=True, db_index=True)
    device_name = models.CharField(max_length=255, blank=True, null=True)  # e.g., Windows, macOS, iPhone
    os = models.CharField(max_length=255, blank=True, null=True)  # e.g., Windows 10
    browser = models.CharField(max_length=255, blank=True, null=True)  # e.g., Chrome 114
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    location = models.CharField(max_length=255, blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_activity = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'User Session'
        verbose_name_plural = 'User Sessions'

    def __str__(self):
        return f'{self.user.username} - {self.device_name} ({self.ip_address})'


class ProcessedClerkWebhookEvent(models.Model):
    """
    Tracks processed Svix webhook event IDs for strict idempotency.
    """
    svix_id = models.CharField(max_length=128, unique=True)
    event_type = models.CharField(max_length=64, db_index=True)
    event_timestamp = models.BigIntegerField(null=True, blank=True)
    processed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Processed Clerk Webhook Event'
        verbose_name_plural = 'Processed Clerk Webhook Events'

    def __str__(self):
        return f'{self.event_type} ({self.svix_id})'


class RevokedClerkSession(models.Model):
    """
    Records revoked/ended/removed Clerk session IDs to block replay and
    handle out-of-order session webhooks safely.
    """
    clerk_session_id = models.CharField(max_length=128, unique=True)
    clerk_user_id = models.CharField(max_length=128, null=True, blank=True, db_index=True)
    reason = models.CharField(max_length=64, default='revoked')
    event_timestamp = models.BigIntegerField(null=True, blank=True)
    revoked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Revoked Clerk Session'
        verbose_name_plural = 'Revoked Clerk Sessions'

    def __str__(self):
        return f'{self.clerk_session_id} [{self.reason}]'

@receiver(post_delete, sender=UserProfile)
def auto_delete_userprofile_avatar_on_delete(sender, instance, **kwargs):
    """Deletes the avatar file from Cloudinary and local storage when the UserProfile is deleted."""
    if instance.avatar_public_id:
        try:
            import cloudinary.uploader
            cloudinary.uploader.destroy(instance.avatar_public_id)
        except Exception:
            pass
    if instance.avatar:
        try:
            instance.avatar.delete(save=False)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# User Settings & Preferences
# ---------------------------------------------------------------------------
class UserSettings(models.Model):
    """
    Stores customizable user privacy, storage, and notification preferences.
    """
    LAST_SEEN_EVERYONE = 'everyone'
    LAST_SEEN_CONTACTS = 'contacts'
    LAST_SEEN_NOBODY = 'nobody'
    LAST_SEEN_CHOICES = [
        (LAST_SEEN_EVERYONE, 'Everyone'),
        (LAST_SEEN_CONTACTS, 'My Contacts'),
        (LAST_SEEN_NOBODY, 'Nobody'),
    ]

    ONLINE_EVERYONE = 'everyone'
    ONLINE_SAME_AS_LAST_SEEN = 'same_as_last_seen'
    ONLINE_CHOICES = [
        (ONLINE_EVERYONE, 'Everyone'),
        (ONLINE_SAME_AS_LAST_SEEN, 'Same as Last Seen'),
    ]

    QUALITY_STANDARD = 'standard'
    QUALITY_HD = 'hd'
    QUALITY_CHOICES = [
        (QUALITY_STANDARD, 'Standard Quality'),
        (QUALITY_HD, 'High Definition (HD)'),
    ]

    DOWNLOAD_ALL = 'all'
    DOWNLOAD_WIFI = 'wifi'
    DOWNLOAD_NEVER = 'never'
    DOWNLOAD_CHOICES = [
        (DOWNLOAD_ALL, 'Wi-Fi & Cellular'),
        (DOWNLOAD_WIFI, 'Wi-Fi Only'),
        (DOWNLOAD_NEVER, 'Never'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='settings'
    )

    # Privacy Settings
    last_seen_visibility = models.CharField(
        max_length=20,
        choices=LAST_SEEN_CHOICES,
        default=LAST_SEEN_EVERYONE,
        help_text='Controls who can view your last seen timestamp.'
    )
    online_visibility = models.CharField(
        max_length=20,
        choices=ONLINE_CHOICES,
        default=ONLINE_EVERYONE,
        help_text='Controls who can view when you are actively online.'
    )
    read_receipts_enabled = models.BooleanField(
        default=True,
        help_text='Send and receive read receipts in 1-on-1 chats.'
    )

    # Storage & Data Settings
    media_upload_quality = models.CharField(
        max_length=20,
        choices=QUALITY_CHOICES,
        default=QUALITY_STANDARD,
        help_text='Quality of media uploaded in conversations.'
    )
    media_auto_download = models.CharField(
        max_length=20,
        choices=DOWNLOAD_CHOICES,
        default=DOWNLOAD_ALL,
        help_text='Network conditions under which media is automatically downloaded.'
    )

    # Chat & Notification Preferences
    message_sound_enabled = models.BooleanField(
        default=True,
        help_text='Play audio chimes for incoming and sent messages.'
    )
    enter_is_send = models.BooleanField(
        default=True,
        help_text='Pressing Enter key sends the message immediately.'
    )
    cursor_blast_enabled = models.BooleanField(
        default=True,
        help_text='Enable cursor click blasting particle animation.'
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'User Settings'
        verbose_name_plural = 'User Settings'

    def __str__(self):
        return f'Settings of {self.user.username}'

    @classmethod
    def get_for_user(cls, user):
        """Helper to get or create UserSettings instance safely."""
        settings_obj, _ = cls.objects.get_or_create(user=user)
        return settings_obj


@receiver(post_save, sender=User)
def create_user_settings(sender, instance, created, **kwargs):
    if created:
        UserSettings.objects.get_or_create(user=instance)
