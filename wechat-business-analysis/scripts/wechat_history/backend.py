"""One authorized WeChat conversation, local-only, no UI or process writes.

Cipher-object discovery and SQLCipher layout adapted from wechatauto/db.py,
fanyuantaier/wechatauto-replica commit c350cd66a1e23711e2089c03473aaaf8b42cff41,
Apache-2.0 (LICENSE.upstream.txt). This is NOT the upstream package initializer.
Changes: explicit PID/account; bounded two-pass read-only discovery; no key cache;
stable in-memory snapshots; authenticated pages; committed WAL frames only;
exact single-contact selection; no network/media downloads or unrelated queries.
"""

import ctypes
from ctypes import wintypes
import datetime as dt
import hashlib
import hmac
import io
from pathlib import Path
import re
import sqlite3
import struct
import time
import unicodedata

import psutil
import zstandard
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

PAGE = 4096
RESERVE = 80
MAGIC = b'SQLite format 3\x00'
MARKER = b'com.Tencent.WCDB.Config.Cipher'
MASK = bytes.fromhex('d2c7442458020000004889442450488b450048844c2448488944254048584c24')
HEX_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
LOCAL_TZ = dt.timezone(dt.timedelta(hours=8))
TYPE_NAMES = {1: '文本', 3: '图片', 34: '语音', 43: '视频', 47: '表情',
              48: '位置', 49: '文件/链接/卡片', 50: '音视频通话', 10000: '系统消息', 11000: '表情'}


def status(stage, **fields):
    # Library use is silent: no secret or record content in console logs.
    pass


def norm(value):
    if not value:
        return ''
    if isinstance(value, bytes):
        value = value.decode('utf-8', 'replace')
    return ''.join(unicodedata.normalize('NFKC', value).split()).casefold()


class MBI(ctypes.Structure):
    _fields_ = [('BaseAddress', ctypes.c_void_p), ('AllocationBase', ctypes.c_void_p),
                ('AllocationProtect', wintypes.DWORD), ('pad1', wintypes.DWORD),
                ('RegionSize', ctypes.c_size_t), ('State', wintypes.DWORD),
                ('Protect', wintypes.DWORD), ('Type', wintypes.DWORD), ('pad2', wintypes.DWORD)]


class ReadOnlyProcess:
    def __init__(self, pid, expected_exe):
        expected = str(Path(expected_exe).resolve(strict=True))
        if Path(expected).name.casefold() != 'weixin.exe' or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise RuntimeError('Requires an explicitly selected 64-bit Weixin process')
        if psutil.Process(pid).exe().casefold() != expected.casefold():
            raise RuntimeError('PID is not the authorized Weixin executable')
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        self.kernel.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
            ctypes.POINTER(MBI), ctypes.c_size_t]
        self.kernel.VirtualQueryEx.restype = ctypes.c_size_t
        self.kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.kernel.OpenProcess(0x0010 | 0x0400, False, pid)
        if not self.handle:
            raise PermissionError('Read-only OpenProcess failed; no privilege escalation attempted')
        self.deadline = time.monotonic() + 120
        self.bytes_read = 0

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None

    def read(self, address, length):
        if time.monotonic() > self.deadline:
            raise TimeoutError('Read-only discovery exceeded its time limit')
        if not (0x10000 <= address < 0x800000000000 and 0 < length <= 8 * 1024 * 1024):
            return b''
        self.bytes_read += length
        if self.bytes_read > 4 * 1024 * 1024 * 1024:
            raise RuntimeError('Process read bound exceeded')
        buf = ctypes.create_string_buffer(length)
        count = ctypes.c_size_t()
        self.kernel.ReadProcessMemory(self.handle, address, buf, length, ctypes.byref(count))
        return buf.raw[:count.value]

    def find(self, patterns):
        results = {pattern: [] for pattern in patterns}
        address = 0
        overlap = max(map(len, patterns)) - 1
        while address < 0x800000000000:
            if time.monotonic() > self.deadline:
                raise TimeoutError('Process discovery exceeded its deadline')
            mbi = MBI()
            if not self.kernel.VirtualQueryEx(self.handle, address, ctypes.byref(mbi), ctypes.sizeof(mbi)):
                break
            base = mbi.BaseAddress or 0
            size = mbi.RegionSize
            if mbi.State == 0x1000 and (mbi.Protect & 0xFF) in (2, 4, 8, 32, 64, 128) and not mbi.Protect & 0x100:
                tail = b''
                for offset in range(0, size, 8 * 1024 * 1024):
                    chunk = self.read(base + offset, min(8 * 1024 * 1024, size - offset))
                    combined = tail + chunk
                    for pattern in patterns:
                        pos = combined.find(pattern)
                        while pos >= 0:
                            results[pattern].append(base + offset - len(tail) + pos)
                            if len(results[pattern]) > 2000:
                                raise RuntimeError('Unexpected number of discovery anchors')
                            pos = combined.find(pattern, pos + 1)
                    tail = chunk[-overlap:] if overlap and chunk else b''
            if base + size <= address:
                break
            address = base + size
        return results


def discover_candidates(pid, expected_exe):
    process = ReadOnlyProcess(pid, expected_exe)
    candidates = set()
    try:
        anchors = process.find([MARKER])[MARKER]
        if not anchors:
            raise RuntimeError('No cipher configuration anchor found in the authorized PID')
        pairs = {struct.pack('<QQ', address, len(MARKER)) for address in anchors}
        matches = process.find(pairs)
        for pair, references in matches.items():
            for address in references:
                node = process.read(address - 16, 80)
                if len(node) < 64 or node[16:32] != pair:
                    continue
                pointer = struct.unpack_from('<Q', node, 40)[0]
                obj = process.read(pointer + 0x88, 40)
                if len(obj) < 24:
                    continue
                data_pointer, data_length = struct.unpack_from('<QQ', obj, 8)
                if not 0 < data_length <= 1024:
                    continue
                blob = process.read(data_pointer, data_length)
                if len(blob) != data_length:
                    continue
                decoded = bytes(value ^ MASK[i % len(MASK)] for i, value in enumerate(blob))
                for match in HEX_RE.finditer(decoded):
                    run = match.group(1).decode('ascii')
                    starts = {0}
                    if len(run) > 96:
                        starts.update(range(0, len(run) - 63, 32))
                        starts.add(len(run) - 64)
                    for start in starts:
                        key = bytes.fromhex(run[start:start + 64])
                        if len(key) != 32 or len(set(key)) < 15:
                            continue
                        candidates.add((key, None))
                        if start + 96 <= len(run):
                            candidates.add((key, bytes.fromhex(run[start + 64:start + 96])))
        status('memory_read_complete', candidate_count=len(candidates), keys_saved=False)
        return candidates
    finally:
        process.close()


def auth_key(key, salt):
    return hashlib.pbkdf2_hmac('sha512', key, bytes(v ^ 0x3A for v in salt), 2, dklen=32)


def page_valid(page, number, mac_key):
    start = 16 if number == 1 else 0
    digest = hmac.new(mac_key, page[start:PAGE - 64] + struct.pack('<I', number), hashlib.sha512).digest()
    return hmac.compare_digest(digest, page[-64:])


def match_key(page, candidates):
    for key, explicit_salt in candidates:
        for salt in (page[:16], explicit_salt):
            if salt is not None:
                mac_key = auth_key(key, salt)
                if page_valid(page, 1, mac_key):
                    return key, mac_key
    raise RuntimeError('No verified key for a required database; no plaintext output generated')


def decrypt_page(page, number, key, mac_key):
    if len(page) != PAGE:
        raise RuntimeError('Truncated encrypted page')
    if not any(page):
        return page
    if not page_valid(page, number, mac_key):
        raise RuntimeError(f'Page authentication failed at page {number}')
    offset = 16 if number == 1 else 0
    decryptor = Cipher(algorithms.AES(key), modes.CBC(page[-80:-64])).decryptor()
    data = decryptor.update(page[offset:-80]) + decryptor.finalize()
    return (MAGIC if number == 1 else b'') + data + bytes(RESERVE)


def checksum(data, endian, state=(0, 0)):
    if len(data) % 8:
        raise ValueError('WAL checksum input alignment')
    first, second = state
    for a, b in struct.iter_unpack(endian + 'II', data):
        first = (first + a + second) & 0xFFFFFFFF
        second = (second + b + first) & 0xFFFFFFFF
    return first, second


def committed_wal(wal):
    if not wal:
        return [], None, {'valid_frames': 0, 'committed_frames': 0}
    if len(wal) < 32:
        raise RuntimeError('Truncated WAL header')
    magic, version, page_size = struct.unpack_from('>III', wal)
    if magic not in (0x377F0682, 0x377F0683) or version != 3007000 or page_size != PAGE:
        raise RuntimeError('Unsupported WAL format')
    endian = '<' if magic == 0x377F0682 else '>'
    rolling = checksum(wal[:24], endian)
    if rolling != struct.unpack_from('>II', wal, 24):
        raise RuntimeError('WAL header checksum failed')
    frames, commit_count, page_count = [], 0, None
    tail_reason = None
    for offset in range(32, len(wal) - (24 + PAGE) + 1, 24 + PAGE):
        frame = wal[offset:offset + 24 + PAGE]
        pgno, size = struct.unpack_from('>II', frame)
        if frame[8:16] != wal[16:24]:
            tail_reason = 'previous_generation_tail'
            break
        expected = checksum(frame[:8] + frame[24:], endian, rolling)
        if expected != struct.unpack_from('>II', frame, 16):
            raise RuntimeError('WAL frame checksum failed; refusing a potentially incomplete snapshot')
        if not 0 < pgno <= 262144 or size > 262144:
            raise RuntimeError('WAL page bound exceeded')
        rolling = expected
        frames.append((pgno, frame[24:]))
        if size:
            commit_count, page_count = len(frames), size
    if tail_reason is None and (len(wal) - 32) % (24 + PAGE):
        raise RuntimeError('Truncated WAL frame tail; refusing an incomplete snapshot')
    return frames[:commit_count], page_count, {
        'valid_frames': len(frames), 'committed_frames': commit_count,
        'uncommitted_frames_ignored': len(frames) - commit_count, 'tail_boundary': tail_reason}


def stable_snapshot(paths):
    files = [part for path in paths for part in (path, Path(str(path) + '-wal'))]
    for attempt in range(8):
        def read_all():
            output = {}
            total = 0
            for path in files:
                if path.exists():
                    if path.stat().st_size > 512 * 1024 * 1024:
                        raise RuntimeError('Snapshot file exceeds bounded size')
                    with path.open('rb') as handle:
                        data = handle.read(512 * 1024 * 1024 + 1)
                    total += len(data)
                    if len(data) > 512 * 1024 * 1024 or total > 1024 * 1024 * 1024:
                        raise RuntimeError('Snapshot exceeds bounded size')
                    output[str(path)] = data
                else:
                    output[str(path)] = b''
            return output
        first = read_all()
        second = read_all()
        if all(first[name] == second[name] for name in first):
            status('snapshot_stable', database_count=len(paths), attempt=attempt + 1)
            return first
        time.sleep(0.4)
    raise RuntimeError('Source is changing too quickly for a stable read-only snapshot')


def open_snapshot(path, snapshot, candidates):
    encrypted = snapshot[str(path)]
    if not encrypted or len(encrypted) % PAGE:
        raise RuntimeError('Encrypted database size is invalid')
    key, mac_key = match_key(encrypted[:PAGE], candidates)
    plaintext = bytearray()
    for start in range(0, len(encrypted), PAGE):
        plaintext.extend(decrypt_page(encrypted[start:start + PAGE], start // PAGE + 1, key, mac_key))
    wal = snapshot[str(path) + '-wal']
    frames, page_count, wal_report = committed_wal(wal)
    for number, page in frames:
        offset = (number - 1) * PAGE
        if len(plaintext) < offset + PAGE:
            plaintext.extend(bytes(offset + PAGE - len(plaintext)))
        plaintext[offset:offset + PAGE] = decrypt_page(page, number, key, mac_key)
    if page_count:
        plaintext = plaintext[:page_count * PAGE]
        plaintext[28:32] = struct.pack('>I', page_count)
    # Only the transient in-memory copy is changed from WAL to standalone mode.
    plaintext[18:20] = b'\x01\x01'
    conn = sqlite3.connect(':memory:')
    conn.deserialize(bytes(plaintext))
    conn.execute('PRAGMA trusted_schema=OFF')
    conn.execute('PRAGMA temp_store=MEMORY')
    conn.execute('PRAGMA query_only=ON')
    check = conn.execute('PRAGMA integrity_check').fetchall()
    if check != [('ok',)]:
        raise RuntimeError('Decrypted SQLite integrity check failed')
    conn.row_factory = sqlite3.Row
    conn.text_factory = lambda data: data.decode('utf-8') if valid_utf8(data) else data
    report = {'database': path.name, 'encrypted_sha256': hashlib.sha256(encrypted).hexdigest(),
              'wal_sha256': hashlib.sha256(wal).hexdigest(), 'integrity_check': 'ok',
              'page_authentication': 'passed', **wal_report}
    return conn, report


def valid_utf8(value):
    try:
        value.decode('utf-8')
        return True
    except UnicodeDecodeError:
        return False


def decode_content(value):
    if value is None:
        return '', 'empty'
    if isinstance(value, str):
        return value, 'utf8'
    if value.startswith(b'\x28\xb5\x2f\xfd'):
        with zstandard.ZstdDecompressor(max_window_size=16384).stream_reader(io.BytesIO(value)) as reader:
            data = reader.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise RuntimeError('Decompressed message exceeds limit')
        return data.decode('utf-8', 'replace'), 'zstd'
    if valid_utf8(value):
        return value.decode('utf-8'), 'utf8'
    return '', 'unparsed_binary'
