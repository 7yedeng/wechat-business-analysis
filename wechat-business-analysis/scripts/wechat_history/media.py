"""Opt-in, local-only media for one explicitly selected conversation.

V2 layout/key-candidate logic adapted from fanyuantaier/wechatauto-replica,
commit c350cd66a1e23711e2089c03473aaaf8b42cff41, wechatauto/media.py.
Apache-2.0; see ../../LICENSE.upstream.txt. Changes: exact reference selection,
path/reparse checks, bounded authorized-PID reads, independent target probes,
no key persistence, no network/UI/tools, and structured non-sensitive failures.

V2 has no MAC: padding and two decoded images validate a candidate, but do NOT
provide cryptographic authenticity. Python/OS memory cannot be reliably erased.
The caller owns consent and the newly created private output directory's ACL.
"""

import collections
import ctypes
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import struct
import time
import warnings

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from .backend import MBI, ReadOnlyProcess


V2 = b'\x07\x08\x56\x32\x08\x07'
MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_VIDEO_BYTES = 128 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_PROBE_PIXELS = 4_000_000
MAX_PROBE_BYTES = 4 * 1024 * 1024
MAX_PROBES = 8
MAX_SCAN_SECONDS = 45
MAX_PROCESS_BYTES = 1536 * 1024 * 1024
PROCESS_CHUNK = 8 * 1024 * 1024
MAX_CANDIDATES = 200_000
MAX_DIRECTORY_ENTRIES = 200_000
MAX_DIRECTORY_DEPTH = 32
REF = re.compile(r'[0-9a-f]{32}\Z')
IMAGE_NAME = re.compile(r'([0-9a-f]{32})(_t|_h)?\.(dat|jpe?g|png|gif|webp|bmp)\Z', re.I)
VIDEO_NAME = re.compile(r'([0-9a-f]{32})\.mp4\Z', re.I)
ASCII = re.compile(rb'(?<![a-zA-Z0-9])([a-zA-Z0-9]{32})(?![a-zA-Z0-9])')
UTF16 = re.compile(rb'(?:[a-zA-Z0-9]\x00){32}')
OTHER_ATTACHMENTS = {'表情', '语音', '文件/链接/卡片', '引用回复', '红包'}


class MediaError(Exception):
    """Only constant reason codes cross the media boundary, never raw errors."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _checked_path(path, *, root=None, directory=False):
    """Check every existing component *before* opening or traversing it.

    Do not resolve first: that would hide the very link we need to reject.
    Rechecked at I/O boundaries; this is not an OS-level atomic filesystem
    snapshot. Concurrent source replacement is rejected when observable.
    """
    path = Path(path)
    if (not path.is_absolute() or '..' in path.parts
            or str(path).startswith(('\\\\', '//'))):
        # Reject UNC/device paths before even querying their metadata.
        raise MediaError('unsafe_path')
    if root is not None and not path.is_relative_to(root):
        raise MediaError('unsafe_path')
    current = Path(path.anchor)
    for part in (None, *path.parts[1:]):
        if part is not None:
            current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            raise MediaError('source_missing') from None
        except OSError:
            raise MediaError('source_access_failed') from None
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
            raise MediaError('unsafe_path')
        if current != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise MediaError('unsafe_path')
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            # A hard-linked file could alias another conversation or data type.
            raise MediaError('unsafe_path')
    return info


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_file(path, root, limit):
    before = _checked_path(path, root=root)
    if before.st_size > limit:
        raise MediaError('file_too_large')
    try:
        with path.open('rb') as handle:
            opened = os.fstat(handle.fileno())
            after_open = _checked_path(path, root=root)
            if _fingerprint(opened) != _fingerprint(before) or _fingerprint(after_open) != _fingerprint(before):
                raise MediaError('source_changed')
            # Never request limit+1, including for videos. fstat detects growth.
            data = handle.read(before.st_size)
            after_read = os.fstat(handle.fileno())
        final = _checked_path(path, root=root)
        if (len(data) != before.st_size or _fingerprint(after_read) != _fingerprint(before)
                or _fingerprint(final) != _fingerprint(before)):
            raise MediaError('source_changed')
        return data
    except OSError:
        raise MediaError('source_read_failed') from None


def _index_files(root, refs, *, video=False):
    """List metadata only under the chosen root; open no file bodies here."""
    found = collections.defaultdict(list)
    reasons = set()
    if not refs:
        return found, reasons
    try:
        _checked_path(root, directory=True)
    except MediaError as error:
        return found, {error.code}
    pattern = VIDEO_NAME if video else IMAGE_NAME
    pending = [(root, 0)]
    entries = 0
    while pending:
        directory, depth = pending.pop()
        try:
            _checked_path(directory, root=root, directory=True)
            with os.scandir(directory) as children:
                for child in children:
                    entries += 1
                    if entries > MAX_DIRECTORY_ENTRIES:
                        reasons.add('directory_scan_limit')
                        return found, reasons
                    path = directory / child.name
                    info = child.stat(follow_symlinks=False)
                    # Never descend into junctions, symlinks or other reparse points.
                    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                        reasons.add('unsafe_path')
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if depth >= MAX_DIRECTORY_DEPTH:
                            reasons.add('directory_scan_limit')
                        else:
                            _checked_path(path, root=root, directory=True)
                            pending.append((path, depth + 1))
                        continue
                    match = pattern.fullmatch(child.name)
                    if match and match[1].lower() in refs:
                        _checked_path(path, root=root)
                        variant = 'video' if video else 'thumbnail' if (match[2] or '').lower() == '_t' else 'cached_image'
                        found[match[1].lower()].append((path, variant))
        except MediaError as error:
            reasons.add(error.code)
        except OSError:
            reasons.add('source_access_failed')
    for candidates in found.values():
        candidates.sort(key=lambda item: str(item[0]).casefold())
    return found, reasons


def _v2_lengths(data):
    if not data.startswith(V2) or len(data) < 31 or len(data) > MAX_IMAGE_BYTES:
        raise MediaError('v2_invalid_container')
    aes_size, xor_size = struct.unpack_from('<II', data, 6)
    padded_size = aes_size + 16 - aes_size % 16
    if not 0 < aes_size <= MAX_IMAGE_BYTES or 15 + padded_size + xor_size > len(data):
        raise MediaError('v2_invalid_container')
    return aes_size, xor_size, padded_size


def decrypt_image(data, key, xor_byte):
    """Decode the known V2 layout only; this container has no authentication tag."""
    aes_size, xor_size, padded_size = _v2_lengths(data)
    if len(key) != 16 or not isinstance(xor_byte, int) or not 0 <= xor_byte <= 255:
        raise MediaError('v2_validation_failed')
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    prefix = decryptor.update(data[15:15 + padded_size]) + decryptor.finalize()
    pad = prefix[-1]
    if not 1 <= pad <= 16 or prefix[-pad:] != bytes([pad]) * pad or len(prefix) - pad != aes_size:
        raise MediaError('v2_validation_failed')
    middle_end = len(data) - xor_size
    tail = bytes(value ^ xor_byte for value in data[middle_end:]) if xor_size else b''
    return prefix[:-pad] + data[15 + padded_size:middle_end] + tail


def image_format(data, *, max_pixels=MAX_IMAGE_PIXELS):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as candidate:
                fmt, dimensions = candidate.format, candidate.size
                if not 0 < dimensions[0] * dimensions[1] <= max_pixels:
                    raise MediaError('image_pixel_limit')
                candidate.verify()
            with Image.open(io.BytesIO(data)) as candidate:
                candidate.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise MediaError('image_validation_failed') from None
    extensions = {'JPEG': 'jpg', 'PNG': 'png', 'GIF': 'gif', 'WEBP': 'webp', 'BMP': 'bmp'}
    if fmt not in extensions:
        raise MediaError('unsupported_image_format')
    return extensions[fmt], dimensions


def _choose_probes(probes):
    unique = {}
    for probe in probes:
        if len(probe) <= MAX_PROBE_BYTES:
            unique.setdefault(hashlib.sha256(probe).digest(), probe)
    if len(unique) < 2:
        raise MediaError('v2_insufficient_thumbnails')
    groups = collections.defaultdict(list)
    for probe in unique.values():
        try:
            _, xor_size, _ = _v2_lengths(probe)
        except MediaError:
            continue
        # Only infer the supported JPEG trailer from independent target files.
        if xor_size >= 2 and probe[-2] ^ 0xFF == probe[-1] ^ 0xD9:
            groups[probe[-2] ^ 0xFF].append(probe)
    verified_layouts = [(xor_byte, values) for xor_byte, values in groups.items() if len(values) >= 2]
    if len(verified_layouts) != 1:
        raise MediaError('v2_xor_unsupported')
    return verified_layouts[0]


def find_image_key(pid, expected_exe, probes):
    """Only the supplied PID; two distinct thumbnails or no process access.

    Limits count requested bytes, not merely successful reads, so partial or
    failed process reads cannot evade the 1.5 GiB bound. No candidate is returned
    unless both target images pass padding, Pillow verify, and Pillow load.
    """
    xor_byte, selected = _choose_probes(probes)
    if not isinstance(pid, int) or pid <= 0 or not expected_exe:
        raise MediaError('v2_process_unavailable')
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    process = None
    tested = set()
    consumed = 0
    chunk = combined = tail = key = None

    def check_deadline():
        if time.monotonic() >= deadline:
            raise MediaError('v2_time_limit')

    try:
        process = ReadOnlyProcess(pid, expected_exe=expected_exe)
        process.deadline = min(process.deadline, deadline)
        address = 0
        while address < 0x800000000000:
            check_deadline()
            mbi = MBI()
            if not process.kernel.VirtualQueryEx(process.handle, address, ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            base, size = mbi.BaseAddress or 0, mbi.RegionSize
            if base + size <= address:
                break
            if mbi.State == 0x1000 and (mbi.Protect & 0xFF) in (2, 4, 8, 32, 64, 128) and not mbi.Protect & 0x100:
                tail = b''
                for offset in range(0, size, PROCESS_CHUNK):
                    check_deadline()
                    remaining = MAX_PROCESS_BYTES - consumed
                    if remaining <= 0:
                        raise MediaError('v2_read_limit')
                    length = min(PROCESS_CHUNK, size - offset, remaining)
                    consumed += length
                    chunk = process.read(base + offset, length)
                    check_deadline()
                    combined = tail + chunk
                    for pattern, stride in ((ASCII, 1), (UTF16, 2)):
                        for match in pattern.finditer(combined):
                            check_deadline()
                            key = match.group(0)[::stride][:16]
                            fingerprint = hashlib.sha256(key).digest()
                            if fingerprint in tested:
                                continue
                            if len(tested) >= MAX_CANDIDATES:
                                raise MediaError('v2_candidate_limit')
                            tested.add(fingerprint)
                            decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
                            head = decryptor.update(selected[0][15:31]) + decryptor.finalize()
                            if not head.startswith(b'\xff\xd8\xff'):
                                continue
                            try:
                                for probe in selected[:2]:
                                    check_deadline()
                                    image_format(decrypt_image(probe, key, xor_byte), max_pixels=MAX_PROBE_PIXELS)
                            except MediaError as error:
                                if error.code == 'v2_time_limit':
                                    raise
                                continue
                            check_deadline()
                            return key, xor_byte
                    tail = combined[-128:]
                    if length < min(PROCESS_CHUNK, size - offset):
                        raise MediaError('v2_read_limit')
            address = base + size
        check_deadline()
        raise MediaError('v2_key_not_found')
    except TimeoutError:
        raise MediaError('v2_time_limit') from None
    except MediaError:
        raise
    except Exception:
        # Backend process-identity checks may also raise psutil-specific errors.
        raise MediaError('v2_process_unavailable') from None
    finally:
        tested.clear()
        chunk = combined = tail = key = None
        if process is not None:
            try:
                process.close()
            except Exception:
                raise MediaError('v2_process_close_failed') from None


def _write_media(output_dir, name, data):
    _checked_path(output_dir, directory=True)
    media_dir = output_dir / 'media'
    try:
        try:
            media_dir.mkdir()
        except FileExistsError:
            pass
        _checked_path(media_dir, root=output_dir, directory=True)
        target = media_dir / name
        # Exclusive create: no overwrite and no following an existing file link.
        with target.open('xb') as handle:
            opened = os.fstat(handle.fileno())
            checked = _checked_path(target, root=output_dir)
            if _fingerprint(opened) != _fingerprint(checked):
                raise MediaError('unsafe_path')
            handle.write(data)
            handle.flush()
            written = os.fstat(handle.fileno())
        final = _checked_path(target, root=output_dir)
        if _fingerprint(final) != _fingerprint(written) or final.st_size != len(data):
            raise MediaError('output_changed')
    except OSError:
        raise MediaError('output_write_failed') from None
    return 'media/' + name


def _export_file(path, variant, root, message_id, output_dir, key, xor_byte, key_failure):
    video = variant == 'video'
    data = _read_file(path, root, MAX_VIDEO_BYTES if video else MAX_IMAGE_BYTES)
    if video:
        if len(data) < 16 or data[4:8] != b'ftyp' or not 16 <= int.from_bytes(data[:4], 'big') <= len(data):
            raise MediaError('unsupported_video_format')
        extension, dimensions = 'mp4', (None, None)
        description = '本地视频（仅检查 MP4 文件头，未播放验证）'
    else:
        if data.startswith(V2):
            _v2_lengths(data)
            if key is None:
                raise MediaError(key_failure or 'v2_insufficient_thumbnails')
            data = decrypt_image(data, key, xor_byte)
        extension, dimensions = image_format(data)
        description = '本地缩略图' if variant == 'thumbnail' else '本地缓存图片（不保证原图）'
        description += f' · {dimensions[0]}×{dimensions[1]}'
    identity = hashlib.sha256(str(message_id).encode('utf-8')).hexdigest()[:24]
    source = hashlib.sha256(str(path.relative_to(root)).encode('utf-8')).hexdigest()[:16]
    name = f'message-{identity}-{variant}-{source}.{extension}'
    relative = _write_media(output_dir, name, data)
    return {'file': relative, 'description': description, 'image': not video,
            'width': dimensions[0], 'height': dimensions[1], 'source_variant': variant}


def collect_media(account: Path, contact_id: str, messages: list[dict], *, pid: int,
                  expected_exe: str, output_dir: Path) -> dict:
    """Annotate supplied messages, without reading or modifying their content.

    state is complete/partial; unavailable_count counts attachment messages with
    no exported file (including unsupported types). files_count counts distinct
    emitted files. Thumbnail-only previews and any rejected candidate are partial.
    No source path, body, transfer key, memory candidate or raw exception is
    included in reports. Keys are never retained in messages or module globals.
    """
    account, output_dir = Path(account), Path(output_dir)
    reasons = set()
    relevant = []
    for message in messages:
        kind = message.get('type')
        if kind not in {'图片', '视频'} | OTHER_ATTACHMENTS:
            continue
        message['exported_media'] = []
        message['attachment_status'] = '未导出附件'
        relevant.append(message)
    if not relevant:
        return {'state': 'complete', 'files_count': 0, 'image_messages_with_preview': 0,
                'unavailable_count': 0, 'reason_codes': []}
    key = xor_byte = None
    key_failure = None
    try:
        if not isinstance(contact_id, str) or not contact_id or '\x00' in contact_id:
            raise MediaError('invalid_contact_identifier')
        _checked_path(account, directory=True)
        _checked_path(output_dir, directory=True)
        if output_dir.is_relative_to(account) or account.is_relative_to(output_dir):
            raise MediaError('unsafe_output_path')
        image_root = account / 'msg' / 'attach' / hashlib.md5(contact_id.encode('utf-8')).hexdigest()
        video_root = account / 'msg' / 'video'
        references = {}
        for message in relevant:
            raw_refs = message.get('media_references', [])
            if not isinstance(raw_refs, list):
                raw_refs = []
                reasons.add('invalid_media_reference')
            refs = {value for value in raw_refs if isinstance(value, str) and REF.fullmatch(value)}
            if len(refs) != len(set(value for value in raw_refs if isinstance(value, str))) or any(not isinstance(value, str) for value in raw_refs):
                reasons.add('invalid_media_reference')
            references[id(message)] = refs
        image_refs = set().union(*(references[id(m)] for m in relevant if m['type'] == '图片'))
        video_refs = set().union(*(references[id(m)] for m in relevant if m['type'] == '视频'))
        images, failures = _index_files(image_root, image_refs)
        reasons.update(failures)
        videos, failures = _index_files(video_root, video_refs, video=True)
        reasons.update(failures)

        # Only exact target thumbnails are read as probes; unrelated files and
        # large/cache variants never become process-key validation evidence.
        probes, seen = [], set()
        for candidates in images.values():
            for path, variant in candidates:
                if variant != 'thumbnail' or len(probes) >= MAX_PROBES:
                    continue
                try:
                    data = _read_file(path, image_root, MAX_PROBE_BYTES)
                    if data.startswith(V2):
                        _v2_lengths(data)
                        fingerprint = hashlib.sha256(data).digest()
                        if fingerprint not in seen:
                            seen.add(fingerprint)
                            probes.append(data)
                except MediaError:
                    # The normal export path records precise per-file failures;
                    # a >4 MiB thumbnail can still be exported as plaintext.
                    continue
        if probes:
            try:
                key, xor_byte = find_image_key(pid, expected_exe, probes)
            except MediaError as error:
                key_failure = error.code
                reasons.add(error.code)
        probes.clear()
        seen.clear()
        for message in relevant:
            kind = message['type']
            if kind in OTHER_ATTACHMENTS:
                message['attachment_status'] = '保留消息记录；此模式未导出该类附件'
                reasons.add('unsupported_attachment_type')
                continue
            refs = references[id(message)]
            index, root = (images, image_root) if kind == '图片' else (videos, video_root)
            candidates = sorted({candidate for ref in refs for candidate in index.get(ref, [])}, key=lambda item: str(item[0]).casefold())
            failures = set()
            if not refs:
                failures.add('missing_media_reference')
            elif not candidates:
                failures.add('media_not_found')
            for path, variant in candidates:
                try:
                    attachment = _export_file(path, variant, root, message.get('id', ''), output_dir, key, xor_byte, key_failure)
                    message['exported_media'].append(attachment)
                except MediaError as error:
                    failures.add(error.code)
            exported = message['exported_media']
            if kind == '视频' and exported:
                message['attachment_status'] = '已复制本地视频（未播放验证）'
            elif any(item['source_variant'] == 'cached_image' for item in exported):
                message['attachment_status'] = '已导出本地缓存图片；不保证原图'
            elif exported:
                message['attachment_status'] = '仅导出本地缩略图；未找到可验证的大图'
                failures.add('thumbnail_only')
            else:
                message['attachment_status'] = '附件不可用或不支持；保留原消息记录'
            if failures and exported:
                message['attachment_status'] += '；部分附件不可用'
            reasons.update(failures)
    except MediaError as error:
        reasons.add(error.code)
        for message in relevant:
            if not message['exported_media']:
                message['attachment_status'] = '附件路径或输出检查未通过；保留原消息记录'
    finally:
        key = xor_byte = None
    files = {item['file'] for message in relevant for item in message['exported_media']}
    unavailable = sum(not message['exported_media'] for message in relevant)
    return {'state': 'partial' if reasons or unavailable else 'complete',
            'files_count': len(files),
            'image_messages_with_preview': sum(message['type'] == '图片' and bool(message['exported_media']) for message in relevant),
            'unavailable_count': unavailable, 'reason_codes': sorted(reasons)}
