"""Offline synthetic fixtures only; never instantiate a real process reader.

Run from the skill directory:
    python -B -m unittest discover -s tests -p test_media.py -v
"""

import copy
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from wechat_history import media


CONTACT = 'synthetic_fixture_contact'
REF_A = 'a' * 32
REF_B = 'b' * 32
REF_C = 'c' * 32
KEY = b'ABCDEFGHIJKLMNOP'
XOR = 0x65
CANDIDATE = KEY + b'0123456789abcdef'


def picture(color='red', size=(19, 13), fmt='JPEG'):
    buffer = io.BytesIO()
    Image.new('RGB', size, color).save(buffer, format=fmt)
    return buffer.getvalue()


def v2_image(plain, *, key=KEY, xor_byte=XOR, aes_size=128, invalid_padding=False):
    pad = 16 - aes_size % 16
    prefix = plain[:aes_size] + (b'\0' * pad if invalid_padding else bytes([pad]) * pad)
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    encrypted = encryptor.update(prefix) + encryptor.finalize()
    return (media.V2 + struct.pack('<II', aes_size, 2) + b'\0' + encrypted
            + plain[aes_size:-2] + bytes(value ^ xor_byte for value in plain[-2:]))


def message(refs, *, kind='图片', identity='fixture-message', local_id=1):
    return {'id': hashlib.sha256(identity.encode()).hexdigest()[:24],
            'local_id': local_id, 'source_db': 'synthetic.db', 'type': kind,
            'type_code': {'图片': 3, '视频': 43, '文本': 1, '表情': 47}.get(kind, 49),
            'media_references': refs, 'content': '人工消息正文，必须原样保留。'}


class FakeProcess:
    """All region metadata and bytes are Python-created; no OS process APIs."""

    def __init__(self, payload, *, region_size=None):
        self.payload = payload
        self.region_size = len(payload) if region_size is None else region_size
        self.base = 0x10000
        self.deadline = float('inf')
        self.kernel = SimpleNamespace(VirtualQueryEx=self.query)
        self.handle = object()
        self.requests = []
        self.closed = False

    def query(self, handle, address, pointer, size):
        if address >= self.base + self.region_size:
            return 0
        mbi = pointer._obj
        mbi.BaseAddress = self.base
        mbi.RegionSize = self.region_size
        mbi.State = 0x1000
        mbi.Protect = 4
        return size

    def read(self, address, length):
        self.requests.append((address, length))
        return self.payload[address - self.base:address - self.base + length]

    def close(self):
        self.closed = True


class MediaTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='wechat-media-synthetic-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.account = self.root / 'synthetic-account'
        self.image_root = self.account / 'msg' / 'attach' / hashlib.md5(CONTACT.encode()).hexdigest()
        self.video_root = self.account / 'msg' / 'video'
        self.output = self.root / 'synthetic-output'
        self.image_root.mkdir(parents=True)
        self.video_root.mkdir(parents=True)
        self.output.mkdir()
        guard = patch.object(media, 'ReadOnlyProcess', side_effect=AssertionError('Real process access forbidden in tests'))
        self.process_guard = guard.start()
        self.addCleanup(guard.stop)

    def put(self, relative, data, *, root=None):
        target = (self.image_root if root is None else root) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def collect(self, messages, **kwargs):
        return media.collect_media(self.account, CONTACT, messages, pid=424242,
                                   expected_exe='synthetic-only/Weixin.exe', output_dir=self.output, **kwargs)

    def probes(self):
        return [v2_image(picture('red')), v2_image(picture('blue', (23, 17)))]

    def test_plaintext_exact_selection_no_unrelated_reads_or_traversal(self):
        wanted = self.put('2026-01/Img/' + REF_A + '.dat', picture())
        self.put('2026-01/Img/' + REF_B + '.jpg', b'UNRELATED_BODY')
        self.put('2026-01/Img/' + REF_A + '-extra.jpg', b'WRONG_SUFFIX')
        self.put('2026-01/Img/0' + REF_A + '.jpg', b'WRONG_PREFIX')
        other_contact = self.image_root.parent / hashlib.md5(b'other-fixture-contact').hexdigest()
        self.put(REF_A + '.jpg', b'OTHER_CONVERSATION', root=other_contact)
        text_file = self.put(REF_C + '.jpg', picture('green'))
        messages = [message([REF_A]), message([REF_C], kind='文本', identity='text')]
        originals = copy.deepcopy(messages)
        opened = []
        scanned = []
        original_open = Path.open
        original_scan = os.scandir

        def track_open(path, mode='r', *args, **kwargs):
            if mode == 'rb' and path.is_relative_to(self.account):
                opened.append(path)
            return original_open(path, mode, *args, **kwargs)

        def track_scan(path):
            scanned.append(Path(path))
            return original_scan(path)

        with patch.object(Path, 'open', track_open), patch.object(media.os, 'scandir', track_scan):
            report = self.collect(messages)
        self.assertEqual(opened, [wanted])
        self.assertNotIn(text_file, opened)
        self.assertFalse(any(path.is_relative_to(other_contact) for path in scanned))
        self.assertNotIn(self.image_root.parent, scanned)
        self.assertEqual(report['state'], 'complete')
        self.assertEqual(report['files_count'], 1)
        self.assertEqual(report['image_messages_with_preview'], 1)
        self.assertEqual(messages[0]['content'], originals[0]['content'])
        self.assertEqual(messages[1], originals[1])
        item = messages[0]['exported_media'][0]
        self.assertEqual((item['width'], item['height']), (19, 13))
        self.assertEqual(item['source_variant'], 'cached_image')
        self.assertEqual((self.output / item['file']).read_bytes(), picture())
        self.process_guard.assert_not_called()

    def test_v2_roundtrip_and_plaintext_format_validation(self):
        plain = picture()
        decoded = media.decrypt_image(v2_image(plain), KEY, XOR)
        self.assertEqual(decoded, plain)
        self.assertEqual(media.image_format(decoded), ('jpg', (19, 13)))
        self.assertEqual(media.image_format(picture(fmt='PNG'))[0], 'png')

    def test_v2_invalid_padding_rejected_not_claimed_authenticated(self):
        data = v2_image(picture(), invalid_padding=True)
        with self.assertRaises(media.MediaError) as caught:
            media.decrypt_image(data, KEY, XOR)
        self.assertEqual(caught.exception.code, 'v2_validation_failed')

    def test_v2_invalid_lengths_rejected(self):
        data = bytearray(v2_image(picture()))
        struct.pack_into('<II', data, 6, 0xFFFFFFFF, 0xFFFFFFFF)
        with self.assertRaises(media.MediaError) as caught:
            media.decrypt_image(bytes(data), KEY, XOR)
        self.assertEqual(caught.exception.code, 'v2_invalid_container')

    def test_v2_wrong_key_rejected(self):
        with self.assertRaises(media.MediaError):
            media.decrypt_image(v2_image(picture()), b'bad-key-fixture!!', XOR)

    def test_image_verify_and_load_are_both_required(self):
        fake = SimpleNamespace(format='JPEG', size=(19, 13), verify=lambda: None)
        fake.load = lambda: (_ for _ in ()).throw(OSError('synthetic private failure'))
        context = unittest.mock.MagicMock()
        context.__enter__.return_value = fake
        with patch.object(media.Image, 'open', return_value=context) as opened:
            with self.assertRaises(media.MediaError) as caught:
                media.image_format(b'artificial')
        self.assertEqual(opened.call_count, 2)
        self.assertEqual(str(caught.exception), 'image_validation_failed')

    def test_two_independent_target_thumbnails_verify_authorized_fake_pid(self):
        fake = FakeProcess(b'prefix!' + CANDIDATE + b'!suffix')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake) as constructor:
            found, xor_byte = media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        constructor.assert_called_once_with(424242, expected_exe='synthetic-only/Weixin.exe')
        self.assertEqual((found, xor_byte), (KEY, XOR))
        self.assertTrue(fake.closed)

    def test_utf16_key_and_chunk_boundary(self):
        fake = FakeProcess(b'!' * 13 + CANDIDATE.decode().encode('utf-16-le') + b'!')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake), patch.object(media, 'PROCESS_CHUNK', 24):
            key, xor_byte = media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        self.assertEqual((key, xor_byte), (KEY, XOR))
        self.assertTrue(fake.closed)

    def test_second_probe_validation_failure_does_not_accept_key(self):
        corrupt_plain = b'\xff\xd8\xff' + b'x' * 600 + b'\xff\xd9'
        probes = [v2_image(picture()), v2_image(corrupt_plain)]
        fake = FakeProcess(b'!' + CANDIDATE + b'!')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake):
            with self.assertRaises(media.MediaError) as caught:
                media.find_image_key(424242, 'synthetic-only/Weixin.exe', probes)
        self.assertEqual(caught.exception.code, 'v2_key_not_found')
        self.assertTrue(fake.closed)

    def test_one_or_duplicate_probe_never_opens_process(self):
        probe = self.probes()[0]
        for probes in ([], [probe], [probe, probe]):
            with self.subTest(count=len(probes)):
                with self.assertRaises(media.MediaError) as caught:
                    media.find_image_key(424242, 'synthetic-only/Weixin.exe', probes)
                self.assertEqual(caught.exception.code, 'v2_insufficient_thumbnails')
        self.process_guard.assert_not_called()

    def test_collect_insufficient_target_thumbnails_ignores_other_conversations(self):
        self.put(REF_A + '_t.dat', self.probes()[0])
        self.put(REF_A + '.dat', v2_image(picture('green')))
        self.put(REF_B + '_t.dat', self.probes()[1])  # no message reference
        other = self.image_root.parent / hashlib.md5(b'other').hexdigest()
        self.put(REF_C + '_t.dat', self.probes()[1], root=other)
        messages = [message([REF_A])]
        with patch.object(media, '_read_file', wraps=media._read_file) as reader:
            report = self.collect(messages)
        self.assertIn('v2_insufficient_thumbnails', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)
        self.assertEqual(report['unavailable_count'], 1)
        self.assertTrue(all(REF_A in call.args[0].name for call in reader.call_args_list))
        self.assertFalse((self.output / 'media').exists())
        self.process_guard.assert_not_called()

    def test_successful_v2_export_preserves_thumbnail_and_cache_variants(self):
        self.put(REF_A + '_t.dat', self.probes()[0])
        self.put(REF_B + '_t.dat', self.probes()[1])
        self.put(REF_A + '_h.dat', v2_image(picture('green', (41, 37))))
        self.put(REF_B + '.dat', v2_image(picture('yellow', (47, 29))))
        messages = [message([REF_A]), message([REF_B], identity='second')]
        originals = [item['content'] for item in messages]
        fake = FakeProcess(b'!' + CANDIDATE + b'!')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake):
            report = self.collect(messages)
        self.assertEqual(report['state'], 'complete')
        self.assertEqual(report['files_count'], 4)
        self.assertEqual(report['image_messages_with_preview'], 2)
        self.assertEqual([item['content'] for item in messages], originals)
        for msg in messages:
            self.assertEqual({item['source_variant'] for item in msg['exported_media']}, {'thumbnail', 'cached_image'})
            for item in msg['exported_media']:
                self.assertRegex(item['file'], r'^media/[a-zA-Z0-9_.-]+\.jpg$')
                media.image_format((self.output / item['file']).read_bytes())
        serialized = json.dumps([report, messages])
        self.assertNotIn(KEY.decode(), serialized)
        self.assertNotIn('local_media', serialized)
        self.assertTrue(fake.closed)

    def test_plaintext_still_exports_when_v2_is_unsupported(self):
        self.put(REF_A + '_t.dat', self.probes()[0])
        self.put(REF_A + '.png', picture(fmt='PNG'))
        messages = [message([REF_A])]
        report = self.collect(messages)
        self.assertEqual(report['files_count'], 1)
        self.assertEqual(report['state'], 'partial')
        self.assertEqual(report['unavailable_count'], 0)
        self.assertIn('v2_insufficient_thumbnails', report['reason_codes'])

    def test_thumbnail_only_is_honest_partial(self):
        self.put(REF_A + '_t.jpg', picture())
        messages = [message([REF_A])]
        report = self.collect(messages)
        self.assertIn('thumbnail_only', report['reason_codes'])
        self.assertEqual(report['state'], 'partial')
        self.assertEqual(report['image_messages_with_preview'], 1)
        self.assertIn('缩略图', messages[0]['attachment_status'])

    def test_memory_read_budget_counts_requested_not_returned_bytes(self):
        fake = FakeProcess(b'', region_size=128)
        with patch.object(media, 'ReadOnlyProcess', return_value=fake), patch.object(media, 'MAX_PROCESS_BYTES', 24), patch.object(media, 'PROCESS_CHUNK', 16):
            with self.assertRaises(media.MediaError) as caught:
                media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        self.assertEqual(caught.exception.code, 'v2_read_limit')
        self.assertEqual(sum(length for _, length in fake.requests), 24)
        self.assertTrue(fake.closed)

    def test_time_limit_is_checked_outside_process_read(self):
        fake = FakeProcess(b'no-key')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake), patch.object(media.time, 'monotonic', side_effect=[0.0, 0.0, 46.0]):
            with self.assertRaises(media.MediaError) as caught:
                media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        self.assertEqual(caught.exception.code, 'v2_time_limit')
        self.assertEqual(fake.requests, [])
        self.assertTrue(fake.closed)

    def test_raw_process_errors_and_key_never_enter_report(self):
        self.put(REF_A + '_t.dat', self.probes()[0])
        self.put(REF_B + '_t.dat', self.probes()[1])
        with patch.object(media, 'ReadOnlyProcess', side_effect=PermissionError('private-path secret-key-marker')):
            report = self.collect([message([REF_A, REF_B])])
        self.assertIn('v2_process_unavailable', report['reason_codes'])
        serialized = json.dumps(report)
        self.assertNotIn('private-path', serialized)
        self.assertNotIn('secret-key-marker', serialized)

    def test_backend_specific_exception_is_sanitized(self):
        class SyntheticBackendError(Exception):
            pass

        with patch.object(media, 'ReadOnlyProcess', side_effect=SyntheticBackendError('private-backend-value')):
            with self.assertRaises(media.MediaError) as caught:
                media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        self.assertEqual(str(caught.exception), 'v2_process_unavailable')

    def test_process_close_failure_is_sanitized(self):
        fake = FakeProcess(b'!' + CANDIDATE + b'!')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake), patch.object(fake, 'close', side_effect=OSError('private-close-value')):
            with self.assertRaises(media.MediaError) as caught:
                media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        self.assertEqual(str(caught.exception), 'v2_process_close_failed')

    def test_bad_xor_evidence_does_not_open_process(self):
        first, second = self.probes()
        second = second[:-1] + bytes([second[-1] ^ 1])
        with self.assertRaises(media.MediaError) as caught:
            media.find_image_key(424242, 'synthetic-only/Weixin.exe', [first, second])
        self.assertEqual(caught.exception.code, 'v2_xor_unsupported')
        self.process_guard.assert_not_called()

    def test_candidate_budget_is_enforced(self):
        fake = FakeProcess(b'!' + b'W' * 32 + b'!' + CANDIDATE + b'!')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake), patch.object(media, 'MAX_CANDIDATES', 1):
            with self.assertRaises(media.MediaError) as caught:
                media.find_image_key(424242, 'synthetic-only/Weixin.exe', self.probes())
        self.assertEqual(caught.exception.code, 'v2_candidate_limit')
        self.assertTrue(fake.closed)

    def test_collect_corrupt_v2_does_not_write_failed_file(self):
        self.put(REF_A + '_t.dat', self.probes()[0])
        self.put(REF_B + '_t.dat', self.probes()[1])
        self.put(REF_A + '.dat', v2_image(picture('green'), invalid_padding=True))
        messages = [message([REF_A, REF_B])]
        fake = FakeProcess(b'!' + CANDIDATE + b'!')
        with patch.object(media, 'ReadOnlyProcess', return_value=fake):
            report = self.collect(messages)
        self.assertIn('v2_validation_failed', report['reason_codes'])
        self.assertEqual(report['files_count'], 2)
        self.assertEqual(len(list((self.output / 'media').iterdir())), 2)
        self.assertTrue(all(item['source_variant'] == 'thumbnail' for item in messages[0]['exported_media']))

    def test_collect_invalid_v2_header_reports_container_failure(self):
        self.put(REF_A + '.dat', media.V2 + bytes(30))
        report = self.collect([message([REF_A])])
        self.assertIn('v2_invalid_container', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)
        self.process_guard.assert_not_called()

    def test_parent_traversal_and_root_escape_are_rejected(self):
        target = self.put(REF_A + '.jpg', picture())
        for path, root in ((self.image_root / '..' / self.image_root.name / target.name, self.image_root),
                           (target, self.output)):
            with self.subTest(path=path):
                with self.assertRaises(media.MediaError) as caught:
                    media._read_file(path, root, media.MAX_IMAGE_BYTES)
                self.assertEqual(caught.exception.code, 'unsafe_path')

    def test_source_changed_between_stat_and_open_is_rejected(self):
        target = self.put(REF_A + '.jpg', picture())
        original_open = Path.open

        def replace_before_open(path, mode='r', *args, **kwargs):
            if path == target and mode == 'rb':
                with original_open(path, 'wb') as replacement:
                    replacement.write(b'changed-synthetic-source')
            return original_open(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', replace_before_open):
            with self.assertRaises(media.MediaError) as caught:
                media._read_file(target, self.image_root, media.MAX_IMAGE_BYTES)
        self.assertEqual(caught.exception.code, 'source_changed')

    def test_output_replaced_after_write_is_not_reported_as_exported(self):
        self.put(REF_A + '.jpg', picture())
        check = media._checked_path
        target_checks = 0

        def replace_output(path, **kwargs):
            nonlocal target_checks
            if path.parent == self.output / 'media':
                target_checks += 1
                if target_checks == 2:
                    path.write_bytes(b'replaced-synthetic-output')
            return check(path, **kwargs)

        with patch.object(media, '_checked_path', replace_output):
            report = self.collect([message([REF_A])])
        self.assertIn('output_changed', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)

    def test_invalid_reference_cannot_be_used_as_path(self):
        messages = [message(['../' + REF_A, REF_B + '/escape', REF_C.upper(), None])]
        with patch.object(media, '_read_file', side_effect=AssertionError('No file should open')):
            report = self.collect(messages)
        self.assertIn('invalid_media_reference', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)

    def test_unc_network_path_rejected_before_metadata_access(self):
        with patch.object(Path, 'lstat', side_effect=AssertionError('Network metadata access forbidden')):
            with self.assertRaises(media.MediaError) as caught:
                media._checked_path(Path(r'\\synthetic-server\share\image.jpg'))
        self.assertEqual(caught.exception.code, 'unsafe_path')

    def test_contact_identifier_is_hashed_not_a_path(self):
        contact = '../synthetic-other-contact'
        root = self.account / 'msg' / 'attach' / hashlib.md5(contact.encode()).hexdigest()
        self.put(REF_A + '.jpg', picture(), root=root)
        report = media.collect_media(self.account, contact, [message([REF_A])], pid=424242,
                                     expected_exe='synthetic-only/Weixin.exe', output_dir=self.output)
        self.assertEqual(report['files_count'], 1)
        self.process_guard.assert_not_called()

    def test_reparse_point_on_intermediate_segment_is_rejected(self):
        self.put(REF_A + '.jpg', picture())
        original = Path.lstat
        marked = self.account / 'msg'

        def synthetic_reparse(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == marked:
                return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
            return result

        with patch.object(Path, 'lstat', synthetic_reparse), patch.object(media, '_read_file', side_effect=AssertionError('Must not read through reparse point')):
            report = self.collect([message([REF_A])])
        self.assertIn('unsafe_path', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)

    def test_output_reparse_point_is_rejected(self):
        self.put(REF_A + '.jpg', picture())
        (self.output / 'media').mkdir()
        original = Path.lstat

        def synthetic_reparse(path, *args, **kwargs):
            result = original(path, *args, **kwargs)
            if path == self.output / 'media':
                return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
            return result

        with patch.object(Path, 'lstat', synthetic_reparse):
            report = self.collect([message([REF_A])])
        self.assertIn('unsafe_path', report['reason_codes'])
        self.assertEqual(list((self.output / 'media').iterdir()), [])

    def test_hardlinked_source_is_rejected(self):
        original = self.put('unrelated.jpg', picture())
        os.link(original, self.image_root / (REF_A + '.jpg'))
        report = self.collect([message([REF_A])])
        self.assertIn('unsafe_path', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)

    def test_output_inside_account_is_rejected(self):
        unsafe = self.account / 'synthetic-output'
        unsafe.mkdir()
        report = media.collect_media(self.account, CONTACT, [message([REF_A])], pid=424242,
                                     expected_exe='synthetic-only/Weixin.exe', output_dir=unsafe)
        self.assertIn('unsafe_output_path', report['reason_codes'])

    def test_safe_filenames_and_shard_local_id_collisions(self):
        self.put(REF_A + '.jpg', picture())
        first = message([REF_A], identity='one', local_id=7)
        second = message([REF_A], identity='two', local_id=7)
        first['id'] = '../unsafe\\message:id'
        second['source_db'] = 'another-shard.db'
        report = self.collect([first, second])
        self.assertEqual(report['files_count'], 2)
        self.assertNotEqual(first['exported_media'][0]['file'], second['exported_media'][0]['file'])
        for item in (first, second):
            self.assertRegex(item['exported_media'][0]['file'], r'^media/[a-zA-Z0-9_.-]+$')

    def test_existing_output_file_is_not_overwritten(self):
        self.put(REF_A + '.jpg', picture())
        messages = [message([REF_A])]
        self.collect(messages)
        target = self.output / messages[0]['exported_media'][0]['file']
        target.write_bytes(b'preserve-existing-synthetic-data')
        report = self.collect([message([REF_A])])
        self.assertIn('output_write_failed', report['reason_codes'])
        self.assertEqual(target.read_bytes(), b'preserve-existing-synthetic-data')

    def test_video_exact_mp4_selection_and_metadata(self):
        video = struct.pack('>I4s4sI', 16, b'ftyp', b'isom', 0)
        wanted = self.put('2026-01/' + REF_A + '.mp4', video, root=self.video_root)
        self.put('2026-01/' + REF_A + '_extra.mp4', video, root=self.video_root)
        self.put(REF_B + '.mp4', b'UNRELATED_VIDEO', root=self.video_root)
        messages = [message([REF_A], kind='视频')]
        with patch.object(media, '_read_file', wraps=media._read_file) as reader:
            report = self.collect(messages)
        self.assertEqual([call.args[0] for call in reader.call_args_list], [wanted])
        self.assertEqual(report['files_count'], 1)
        self.assertEqual(report['image_messages_with_preview'], 0)
        item = messages[0]['exported_media'][0]
        self.assertEqual((item['image'], item['width'], item['height'], item['source_variant']), (False, None, None, 'video'))
        self.assertEqual((self.output / item['file']).read_bytes(), video)
        self.process_guard.assert_not_called()

    def test_video_oversize_rejected_before_open(self):
        self.put(REF_A + '.mp4', b'x' * 17, root=self.video_root)
        with patch.object(media, 'MAX_VIDEO_BYTES', 16), patch.object(Path, 'open', side_effect=AssertionError('Oversize file must not open')):
            report = self.collect([message([REF_A], kind='视频')])
        self.assertIn('file_too_large', report['reason_codes'])
        self.assertEqual(report['files_count'], 0)

    def test_unknown_image_and_video_are_not_converted(self):
        self.put(REF_A + '.dat', b'unknown-image-container')
        self.put(REF_B + '.mp4', b'unknown-video-container', root=self.video_root)
        report = self.collect([message([REF_A]), message([REF_B], kind='视频', identity='video')])
        self.assertEqual(report['files_count'], 0)
        self.assertEqual(report['unavailable_count'], 2)
        self.assertIn('image_validation_failed', report['reason_codes'])
        self.assertIn('unsupported_video_format', report['reason_codes'])
        self.assertFalse((self.output / 'media').exists())
        self.process_guard.assert_not_called()

    def test_empty_and_unsupported_types_do_not_access_process(self):
        report = self.collect([])
        self.assertEqual(report, {'state': 'complete', 'files_count': 0, 'image_messages_with_preview': 0,
                                  'unavailable_count': 0, 'reason_codes': []})
        report = self.collect([message([], kind='表情')])
        self.assertEqual(report['state'], 'partial')
        self.assertEqual(report['unavailable_count'], 1)
        self.assertIn('unsupported_attachment_type', report['reason_codes'])
        self.process_guard.assert_not_called()


if __name__ == '__main__':
    unittest.main()
