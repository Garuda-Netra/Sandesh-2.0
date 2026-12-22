"""
Shared helpers for deleting assets from local storage / Cloudinary and verifying
whether remotely hosted assets have been removed by an administrator.
"""

import logging
import os
import re
import threading
from contextlib import contextmanager
from urllib.parse import unquote, urlparse

from django.conf import settings
from django.core.files.storage import default_storage

logger = logging.getLogger(__name__)

_signal_cleanup_state = threading.local()


def is_post_delete_cleanup_suppressed() -> bool:
    return getattr(_signal_cleanup_state, 'depth', 0) > 0


@contextmanager
def suppress_post_delete_media_cleanup():
    """Temporarily skip Message post_delete signal cleanup during bulk clear operations."""
    depth = getattr(_signal_cleanup_state, 'depth', 0)
    _signal_cleanup_state.depth = depth + 1
    try:
        yield
    finally:
        _signal_cleanup_state.depth = max(0, getattr(_signal_cleanup_state, 'depth', 1) - 1)

STORAGE_DELETED_MIME = 'application/x-sdh-storage-deleted'
MOMENT_STORAGE_DELETED_MARKER = '__SDH_STORAGE_DELETED__'

_VIDEO_EXTS = frozenset({'mp4', 'webm', 'ogg', 'ogv', 'mov', 'm4v', 'mkv'})
_IMAGE_EXTS = frozenset({'jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'ico', 'heic', 'heif'})
_AUDIO_EXTS = frozenset({'mp3', 'wav', 'oga', 'aac', 'm4a', 'flac'})


def get_cloudinary_credentials():
    """Return (cloud_name, api_key, api_secret) if Cloudinary default storage is active."""
    backend = (getattr(settings, 'STORAGES', {}).get('default', {}).get('BACKEND', '') or '').lower()
    if 'cloudinary' not in backend:
        return (None, None, None)

    c_storage = getattr(settings, 'CLOUDINARY_STORAGE', {}) or {}
    cloud_name = getattr(settings, '_CLOUDINARY_CLOUD_NAME', '') or c_storage.get('CLOUD_NAME', '') or ''
    api_key = getattr(settings, '_CLOUDINARY_API_KEY', '') or c_storage.get('API_KEY', '') or ''
    api_secret = getattr(settings, '_CLOUDINARY_API_SECRET', '') or c_storage.get('API_SECRET', '') or ''
    if cloud_name and api_key and api_secret:
        return (cloud_name, api_key, api_secret)
    return (None, None, None)


def detect_media_kind(message_type='', mime_type='', filename=''):
    """Normalize a media descriptor into video | image | pdf | audio | file."""
    mtype = (message_type or '').lower().strip()
    mime = (mime_type or '').lower().strip()
    name = (filename or '').lower().strip()
    ext = name.rsplit('.', 1)[-1] if '.' in name else ''

    if mtype == 'video' or mime.startswith('video/') or ext in _VIDEO_EXTS:
        return 'video'
    if mtype == 'image' or mime.startswith('image/') or ext in _IMAGE_EXTS:
        return 'image'
    if mime == 'application/pdf' or ext == 'pdf':
        return 'pdf'
    if mime.startswith('audio/') or ext in _AUDIO_EXTS:
        return 'audio'
    return 'file'


def storage_deleted_notice(media_kind):
    """Return the user-facing storage shortage notice for a deleted asset."""
    labels = {
        'video': 'video',
        'image': 'image',
        'pdf': 'PDF file',
        'audio': 'audio file',
        'file': 'file',
    }
    label = labels.get(media_kind, 'file')
    return f"This {label} has been deleted by developer/admin due to storage shortage."


def _extract_pid_from_url(url_value):
    """Extract (resource_type, delivery_type, public_id) from a Cloudinary URL if matched."""
    if not url_value or not isinstance(url_value, str):
        return (None, None, None)
    if not (url_value.startswith('http://') or url_value.startswith('https://')):
        return (None, None, None)
    try:
        parsed_path = urlparse(url_value).path or ''
        match = re.search(
            r'/(image|video|raw)/(upload|private|authenticated)/(?:s--[^/]+--/)?(?:v\d+/)?(.+)$',
            parsed_path,
        )
        if match:
            return (match.group(1), match.group(2), unquote(match.group(3)))
    except Exception:
        pass
    return (None, None, None)


def build_cloudinary_candidates(
    raw_name,
    *,
    file_url='',
    storage=None,
    mime_type='',
    message_type='',
    fallback_name='',
    default_folders=('files', 'group_files', 'moments', 'moments/videos', 'moments/images', 'moments/songs'),
):
    """
    Build ordered (resource_type, delivery_type, public_id) tuples matching both
    django-cloudinary-storage saved paths and direct streaming uploads.
    """
    clean_name = str(raw_name or '').replace('\\', '/').lstrip('/')
    base_clean = os.path.basename(clean_name) if clean_name else ''
    ext_src = clean_name or fallback_name or ''
    file_ext = (ext_src.rsplit('.', 1)[-1] if '.' in ext_src else '').lower()

    url_res_type, url_deliv_type, extracted_pid = _extract_pid_from_url(file_url)

    prefixed_name = None
    storage_obj = storage or default_storage
    if clean_name and hasattr(storage_obj, '_prepend_prefix'):
        try:
            prefixed_name = str(storage_obj._prepend_prefix(clean_name) or '').replace('\\', '/').lstrip('/')
        except Exception:
            prefixed_name = None

    candidate_pids = []
    seen_pids = set()

    def _add_pid(pid):
        if not pid:
            return
        norm = str(pid).replace('\\', '/').lstrip('/')
        if norm and norm not in seen_pids:
            seen_pids.add(norm)
            candidate_pids.append(norm)

    _add_pid(extracted_pid)
    _add_pid(prefixed_name)
    if clean_name:
        if not clean_name.startswith('media/'):
            _add_pid(f'media/{clean_name}')
        _add_pid(clean_name)
    if base_clean:
        for folder in default_folders:
            _add_pid(f'media/{folder}/{base_clean}')
            _add_pid(f'{folder}/{base_clean}')
        _add_pid(base_clean)

    # Order likely resource types
    kind = detect_media_kind(message_type=message_type, mime_type=mime_type, filename=ext_src)
    storage_rt = None
    if hasattr(storage_obj, '_get_resource_type') and clean_name:
        try:
            storage_rt = storage_obj._get_resource_type(clean_name)
        except Exception:
            storage_rt = None

    res_types = []
    default_order = (
        ['video', 'raw', 'image'] if kind == 'video'
        else ['image', 'raw', 'video'] if kind == 'image'
        else ['raw', 'image', 'video']
    )
    for rt in ([url_res_type, storage_rt] + default_order):
        if rt and rt not in res_types:
            res_types.append(rt)

    deliv_types = []
    for dt in ([url_deliv_type] + ['upload', 'private', 'authenticated']):
        if dt and dt not in deliv_types:
            deliv_types.append(dt)

    results = []
    seen_tuples = set()

    def _add_candidate(rt, dt, pid):
        key = (rt, dt, pid)
        if key not in seen_tuples:
            seen_tuples.add(key)
            results.append(key)

    for rt in res_types:
        for dt in deliv_types[:2]:
            for pid in candidate_pids[:6]:
                tail = pid.rsplit('/', 1)[-1]
                has_matching_ext = bool(file_ext and tail.lower().endswith(f'.{file_ext}'))
                pid_no_ext = pid.rsplit('.', 1)[0] if has_matching_ext else pid

                if rt == 'raw':
                    # Cloudinary raw assets usually retain their extension in public_id
                    _add_candidate(rt, dt, pid)
                    if pid_no_ext != pid:
                        _add_candidate(rt, dt, pid_no_ext)
                else:
                    # Image & video public_ids normally omit the extension
                    _add_candidate(rt, dt, pid_no_ext)
                    if pid != pid_no_ext:
                        _add_candidate(rt, dt, pid)

    return results


def _delete_local_file_variants(field_file, raw_name):
    """Best-effort removal of a local media file if present on disk."""
    try:
        if hasattr(field_file, 'path'):
            local_path = field_file.path
            if local_path and os.path.isfile(local_path):
                os.remove(local_path)
    except Exception:
        pass

    clean_name = str(raw_name or '').replace('\\', '/').lstrip('/')
    media_root = str(getattr(settings, 'MEDIA_ROOT', '') or '')
    if clean_name and media_root:
        candidate = os.path.join(media_root, clean_name)
        try:
            if os.path.isfile(candidate):
                os.remove(candidate)
        except Exception:
            pass


def _destroy_cloudinary_asset(cloud_name, api_key, api_secret, candidates, raw_name):
    """Best-effort Cloudinary deletion trying ordered (rt, dt, pid) candidates once."""
    if not cloud_name or not candidates:
        return False
    try:
        import cloudinary
        import cloudinary.uploader

        cloudinary.config(
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
            secure=True,
        )
        for rt, dt, pid in candidates:
            try:
                res = cloudinary.uploader.destroy(pid, resource_type=rt, type=dt, invalidate=True)
                if isinstance(res, dict) and res.get('result') == 'ok':
                    return True
            except Exception as exc:
                logger.debug("Cloudinary destroy attempt failed (%s/%s/%s): %s", rt, dt, pid, exc)
    except Exception as exc:
        logger.warning("Cloudinary destroy setup failed for %s: %s", raw_name, exc)
    return False


def snapshot_field_file(field_file, *, mime_type='', message_type='', fallback_name=''):
    """Extract lightweight storage metadata before deleting a Message row in bulk."""
    if not field_file:
        return None
    raw_name = str(getattr(field_file, 'name', '') or '')
    if not raw_name or raw_name == MOMENT_STORAGE_DELETED_MARKER:
        return None

    local_path = None
    try:
        if hasattr(field_file, 'path'):
            local_path = field_file.path
    except Exception:
        local_path = None

    file_url = ''
    try:
        file_url = field_file.url or ''
    except Exception:
        file_url = ''

    storage_obj = getattr(field_file, 'storage', None)
    return {
        'raw_name': raw_name,
        'local_path': local_path,
        'file_url': file_url,
        'storage': storage_obj,
        'mime_type': mime_type,
        'message_type': message_type,
        'fallback_name': fallback_name,
    }


def _is_storage_path_referenced(raw_name):
    """Return True if any active Message or GroupMessage row still points to `raw_name`."""
    if not raw_name:
        return False
    clean = str(raw_name or '').replace('\\', '/').lstrip('/')
    if not clean:
        return False
    try:
        from .models import Message, GroupMessage
        return (
            Message.objects.filter(file=clean).exists()
            or GroupMessage.objects.filter(file=clean).exists()
        )
    except Exception:
        return False


def delete_media_entries(entries, *, async_remote=True):
    """
    Delete snapshotted media assets: local disk files are removed synchronously,
    while remote Cloudinary deletions run in a daemon thread when async_remote=True
    so bulk chat clearing returns and broadcasts immediately.
    Shared paths still referenced by forwarded copies are preserved.
    """
    remote_jobs = []
    cloud_name, api_key, api_secret = get_cloudinary_credentials()

    for entry in entries or []:
        if not entry:
            continue
        raw_name = entry.get('raw_name') or ''
        if _is_storage_path_referenced(raw_name):
            continue
        local_path = entry.get('local_path')
        if local_path and os.path.isfile(local_path):
            try:
                os.remove(local_path)
            except Exception:
                pass
        _delete_local_file_variants(None, raw_name)

        if cloud_name:
            candidates = build_cloudinary_candidates(
                raw_name,
                file_url=entry.get('file_url') or '',
                storage=entry.get('storage'),
                mime_type=entry.get('mime_type') or '',
                message_type=entry.get('message_type') or '',
                fallback_name=entry.get('fallback_name') or '',
            )
            if candidates:
                remote_jobs.append((candidates, raw_name))

    if not remote_jobs:
        return

    def _run_remote():
        for candidates, rname in remote_jobs:
            _destroy_cloudinary_asset(cloud_name, api_key, api_secret, candidates, rname)

    if async_remote:
        t = threading.Thread(target=_run_remote, daemon=True)
        t.start()
    else:
        _run_remote()


def delete_media_from_storage(field_file, *, mime_type='', message_type='', fallback_name=''):
    """
    Reliably remove a stored media/file asset from local disk AND Cloudinary.
    Safe to call from views and post_delete signals; never raises upward.
    """
    if not field_file:
        return False

    raw_name = str(getattr(field_file, 'name', '') or '')
    if not raw_name or raw_name == MOMENT_STORAGE_DELETED_MARKER:
        return False

    if _is_storage_path_referenced(raw_name):
        return False

    file_url = ''
    try:
        file_url = field_file.url or ''
    except Exception:
        file_url = ''

    _delete_local_file_variants(field_file, raw_name)

    cloud_name, api_key, api_secret = get_cloudinary_credentials()
    if cloud_name:
        candidates = build_cloudinary_candidates(
            raw_name,
            file_url=file_url,
            storage=getattr(field_file, 'storage', None),
            mime_type=mime_type,
            message_type=message_type,
            fallback_name=fallback_name,
        )
        if _destroy_cloudinary_asset(cloud_name, api_key, api_secret, candidates, raw_name):
            return True

    # Fallback / local storage backend delete
    try:
        if hasattr(field_file, 'delete'):
            field_file.delete(save=False)
            return True
    except Exception as exc:
        logger.debug("Django storage delete fallback failed for %s: %s", raw_name, exc)

    return False


def verify_cloudinary_asset_missing(field_file, *, mime_type='', message_type=''):
    """
    Verify whether a Cloudinary-backed FieldFile no longer exists on Cloudinary.
    Returns True ONLY on confirmed 404 / NotFound from Cloudinary.
    """
    cloud_name, api_key, api_secret = get_cloudinary_credentials()
    if not cloud_name or not field_file or not getattr(field_file, 'name', None):
        return False

    raw_name = str(field_file.name or '')
    file_url = ''
    try:
        file_url = field_file.url or ''
    except Exception:
        file_url = ''

    # 1. Admin API resource lookup when credentials are configured (authoritative)
    candidates = build_cloudinary_candidates(
        raw_name,
        file_url=file_url,
        storage=getattr(field_file, 'storage', None),
        mime_type=mime_type,
        message_type=message_type,
    )
    try:
        import cloudinary
        import cloudinary.api
        import cloudinary.exceptions

        cloudinary.config(cloud_name=cloud_name, api_key=api_key, api_secret=api_secret, secure=True)
        seen_api_checks = set()
        for rt, dt, pid in candidates[:8]:
            key = (rt, dt, pid)
            if key in seen_api_checks:
                continue
            seen_api_checks.add(key)
            try:
                info = cloudinary.api.resource(pid, resource_type=rt, type=dt)
                if info and info.get('public_id'):
                    return False  # Asset still exists on Cloudinary
            except cloudinary.exceptions.NotFound:
                continue
            except Exception:
                # Non-404 API error (rate limit, network, auth): do not falsely mark deleted
                return False
        if seen_api_checks:
            return True
    except Exception:
        pass

    # 2. HTTP HEAD fallback against direct CDN URL if Admin API is unavailable
    if file_url and (file_url.startswith('http://') or file_url.startswith('https://')):
        try:
            import requests

            resp = requests.head(file_url, allow_redirects=True, timeout=8)
            if resp.status_code in (404, 410):
                return True
        except Exception:
            return False

    return False


def cloudinary_public_id_variants(public_id):
    """Return normalized DB name variants for matching a Cloudinary webhook public_id."""
    norm = str(public_id or '').replace('\\', '/').lstrip('/')
    if not norm:
        return []
    variants = []

    def _add(val):
        if val and val not in variants:
            variants.append(val)

    _add(norm)
    if norm.startswith('media/'):
        _add(norm[len('media/'):])
    else:
        _add(f'media/{norm}')

    stem = os.path.splitext(norm)[0]
    _add(stem)
    if stem.startswith('media/'):
        _add(stem[len('media/'):])
    else:
        _add(f'media/{stem}')

    return variants


def resolve_moment_media_url(moment):
    """
    Safely resolve a Moment's media URL over HTTPS, correcting Cloudinary URLs
    whose video asset lacks a format extension or used /image/upload/.
    """
    if not moment or not getattr(moment, 'media', None) or not getattr(moment.media, 'name', None):
        return None
    if (
        getattr(moment, 'moment_type', '') != 'text'
        and getattr(moment, 'text_content', '') == MOMENT_STORAGE_DELETED_MARKER
    ):
        return None

    try:
        url = moment.media.url
    except Exception:
        return None
    if not url or not isinstance(url, str):
        return None

    if url.startswith('http://res.cloudinary.com'):
        url = 'https://res.cloudinary.com' + url[len('http://res.cloudinary.com'):]

    if getattr(moment, 'moment_type', '') == 'video' and 'res.cloudinary.com' in url:
        if '/image/upload/' in url:
            url = url.replace('/image/upload/', '/video/upload/', 1)
        path_part, sep, query_part = url.partition('?')
        last_seg = path_part.rsplit('/', 1)[-1]
        if '/video/upload/' in path_part and last_seg and '.' not in last_seg:
            url = f"{path_part}.mp4{sep}{query_part}" if sep else f"{path_part}.mp4"

    return url
