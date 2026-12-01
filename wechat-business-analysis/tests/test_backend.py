import hashlib
import hmac
import os
from pathlib import Path
import struct
import sqlite3
import unittest
from contextlib import closing

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import zstandard
import _fixtures
from wechat_history import backend as exporter
from wechat_history.records import safe_content


def encrypt_page(plain, pgno, key, salt):
    iv = os.urandom(16)
    start = 16 if pgno == 1 else 0
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = enc.update(plain[start:-80]) + enc.finalize()
    data = ciphertext + iv
    mac = hmac.new(exporter.auth_key(key, salt), data + struct.pack('<I', pgno), hashlib.sha512).digest()
    return (salt if pgno == 1 else b'') + data + mac


def make_wal(frames):
    header = struct.pack('>IIIIII', 0x377F0682, 3007000, 4096, 1, 100, 200)
    rolling = exporter.checksum(header, '<')
    result = header + struct.pack('>II', *rolling)
    for pgno, commit_size, data in frames:
        prefix = struct.pack('>II', pgno, commit_size)
        rolling = exporter.checksum(prefix + data, '<', rolling)
        result += prefix + header[16:24] + struct.pack('>II', *rolling) + data
    return result


class ExportTests(unittest.TestCase):
    def test_exact_name_normalization(self):
        self.assertEqual(exporter.norm('测试联系人（订阅示例）'), exporter.norm('测试联系人 (订阅示例)'))
        self.assertNotEqual(exporter.norm('测试联系人（订阅示例）'), exporter.norm('测试联系人'))

    def test_authenticated_roundtrip(self):
        key, salt = os.urandom(32), os.urandom(16)
        for pgno in (1, 2, 80):
            plain = (exporter.MAGIC if pgno == 1 else b'') + os.urandom(4096 - 80 - (16 if pgno == 1 else 0)) + bytes(80)
            encrypted = encrypt_page(plain, pgno, key, salt)
            self.assertEqual(exporter.decrypt_page(encrypted, pgno, key, exporter.auth_key(key, salt)), plain)
            changed = bytearray(encrypted)
            changed[100] ^= 1
            with self.assertRaises(RuntimeError):
                exporter.decrypt_page(bytes(changed), pgno, key, exporter.auth_key(key, salt))

    def test_key_requires_authentication(self):
        key, salt = os.urandom(32), os.urandom(16)
        plain = exporter.MAGIC + os.urandom(4000) + bytes(80)
        encrypted = encrypt_page(plain, 1, key, salt)
        got, _ = exporter.match_key(encrypted, [(os.urandom(32), None), (key, None)])
        self.assertEqual(got, key)

    def test_wal_committed_boundary(self):
        data = bytes(4096)
        wal = make_wal([(1, 2, data), (2, 0, data)])
        frames, size, report = exporter.committed_wal(wal)
        self.assertEqual((len(frames), size, report['uncommitted_frames_ignored']), (1, 2, 1))

    def test_wal_previous_generation(self):
        data = bytes(4096)
        wal = make_wal([(1, 1, data)])
        stale = bytearray(wal[32:])
        stale[8] ^= 1
        frames, size, report = exporter.committed_wal(wal + stale)
        self.assertEqual((len(frames), size), (1, 1))
        self.assertEqual(report['tail_boundary'], 'previous_generation_tail')

    def test_wal_bad_checksum_fails_closed(self):
        wal = bytearray(make_wal([(1, 1, bytes(4096))]))
        wal[-1] ^= 1
        with self.assertRaises(RuntimeError):
            exporter.committed_wal(bytes(wal))

    def test_wal_truncated_frame_tail_fails_closed(self):
        wal = make_wal([(1, 1, bytes(4096))]) + b'partial'
        with self.assertRaises(RuntimeError):
            exporter.committed_wal(wal)

    def test_zstd(self):
        value = '仅测试人工生成消息'.encode()
        self.assertEqual(exporter.decode_content(zstandard.ZstdCompressor().compress(value)), (value.decode(), 'zstd'))

    def test_media_transport_secrets_not_exported(self):
        text = '<msg><img aeskey="sensitive"/><appmsg><title>测试文件</title></appmsg></msg>'
        self.assertEqual(safe_content(text, 49), '测试文件')

    def test_nested_quote_media_secrets_omitted(self):
        text = '<msg><appmsg><title>请重试</title><refermsg><content>&lt;msg&gt;&lt;img aeskey="secret" cdnthumburl="private-transport"/&gt;&lt;/msg&gt;</content></refermsg></appmsg></msg>'
        self.assertEqual(safe_content(text, 49), '请重试\n[引用图片]')
        self.assertEqual(safe_content('请重试\n<?xml version="1.0"?><msg><img aeskey="secret"/></msg>', 49), '请重试\n[引用图片]')

    def test_source_has_no_ui_or_network_or_process_write(self):
        source = Path(exporter.__file__).read_text(encoding='utf-8')
        for forbidden in ('WriteProcessMemory', 'CreateRemoteThread', 'SendInput', 'import requests', 'import socket', 'import subprocess', 'import wechatauto'):
            self.assertNotIn(forbidden, source)


if __name__ == '__main__':
    unittest.main()
