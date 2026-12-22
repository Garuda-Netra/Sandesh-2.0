"""
Custom storage classes for Sandesh 2.0.
"""

from cloudinary_storage.storage import MediaCloudinaryStorage, RESOURCE_TYPES


class SmartMediaCloudinaryStorage(MediaCloudinaryStorage):
    """
    Intelligently routes files to Cloudinary resource types based on file extension:
    - Images (jpg, png, gif, webp, etc.) -> 'image'
    - Videos (mp4, webm, mov, etc.) -> 'video'
    - Documents (pdf, doc, docx, txt, etc.), archives, audio -> 'raw'
    """

    def _get_resource_type(self, name):
        name_str = str(name or '')
        ext = (name_str.rsplit('.', 1)[-1] if '.' in name_str else '').lower()
        if ext in ('jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'ico', 'heic', 'heif', 'svg'):
            return RESOURCE_TYPES['IMAGE']
        if ext in ('mp4', 'webm', 'ogg', 'ogv', 'mov', 'm4v', 'mkv'):
            return RESOURCE_TYPES['VIDEO']
        if ext in (
            'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx', 'odp',
            'txt', 'csv', 'zip', 'rar', '7z', 'tar', 'gz',
            'mp3', 'wav', 'oga', 'aac', 'm4a', 'flac',
        ):
            return RESOURCE_TYPES['RAW']
        # If name has no extension (e.g. Cloudinary public_id stored without extension):
        # Inspect folder/path hints:
        name_lower = name_str.lower()
        if any(v in name_lower for v in ('video', 'videos')):
            return RESOURCE_TYPES['VIDEO']
        if any(r in name_lower for r in ('song', 'audio', 'doc', 'file', 'attachment')):
            return RESOURCE_TYPES['RAW']
        # Default for all media (moments, avatars, photos) in a media storage class is IMAGE:
        return RESOURCE_TYPES['IMAGE']

    def url(self, name):
        """
        Return HTTPS Cloudinary URLs and ensure extensionless video public_ids
        resolve with an explicit .mp4 suffix for cross-browser <video> playback.
        """
        resolved = super().url(name)
        if not isinstance(resolved, str):
            return resolved
        if resolved.startswith('http://res.cloudinary.com'):
            resolved = 'https://res.cloudinary.com' + resolved[len('http://res.cloudinary.com'):]

        if self._get_resource_type(name) == RESOURCE_TYPES['VIDEO'] and 'res.cloudinary.com' in resolved:
            path_part, sep, query_part = resolved.partition('?')
            last_seg = path_part.rsplit('/', 1)[-1]
            if last_seg and '.' not in last_seg:
                resolved = f"{path_part}.mp4{sep}{query_part}" if sep else f"{path_part}.mp4"
        return resolved
