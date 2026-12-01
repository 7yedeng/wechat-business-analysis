"""Offline library regression tests; every bundle is artificial."""

import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from _fixtures import payload  # also bootstraps the local scripts package path
from wechat_history.bundle import verify_bundle, write_bundle
from wechat_history.library import (import_bundle, init_library, library_status,
                                    open_library, read_context, search_messages)
from wechat_history.records import HistoryError
from wechat_history.storage import private_directory


def message(identifier, content, stamp=100, *, sender='对方', kind='文本'):
    item = {'content': content, 'time': f'2026-09-01T00:00:{stamp % 60:02d}+08:00',
            'sender': sender, 'type': kind}
    if stamp is not None:
        item['timestamp'] = stamp
    if identifier is not None:
        item['id'] = identifier
    return item


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.library = self.root / 'library'
        init_library(self.library, 'synthetic_owner')

    def bundle(self, name, messages, *, username='synthetic_friend', owner='synthetic_owner',
               state='completed', snapshot='2026-09-01T00:00:00+08:00'):
        root = private_directory(self.root / name)
        data = payload()
        data['contact'] = {'username': username, 'nick_name': '人工联系人', 'remark': '测试备注'}
        data['messages'] = messages
        data['verification'] = {'source_row_count': len(messages), 'selected_row_count': len(messages),
                                'state': state}
        if snapshot is not None:
            data['verification']['snapshot_time'] = snapshot
        if owner is not None:
            data['verification']['owner_username'] = owner
        write_bundle(root, data)
        return root

    def test_idempotent_exact_source_and_contact_table(self):
        source = self.bundle('bundle-a', [message('one', '人工 needle')])
        added = import_bundle(self.library, source, 'synthetic_owner')
        self.assertEqual(added['state'], 'added')
        self.assertEqual(import_bundle(self.library, source, 'synthetic_owner')['state'], 'reused')
        result = search_messages(self.library, 'needle')
        self.assertEqual(len(result['items']), 1)
        self.assertEqual(result['items'][0]['source_id'], added['source_id'])
        self.assertEqual(result['items'][0]['row_index'], 0)
        self.assertEqual(result['items'][0]['source_dir'], str(source))
        status = library_status(self.library)
        self.assertEqual((status['source_count'], status['message_count'], status['unique_message_versions']), (1, 1, 1))
        with open_library(self.library) as conn:
            self.assertTrue(conn.in_transaction)
            self.assertIsInstance(conn.execute('SELECT * FROM contact').fetchone(), sqlite3.Row)
            self.assertEqual(conn.execute('SELECT username,nick_name,remark FROM contact').fetchone()['username'], 'synthetic_friend')
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute('DELETE FROM contact')

    def test_new_snapshot_versions_and_distinct_ids_same_text(self):
        first = self.bundle('bundle-a', [message('stable', 'needle old'),
                                         message('distinct', 'needle old'),
                                         message(None, 'needle legacy')])
        first_id = import_bundle(self.library, first, 'synthetic_owner')['source_id']
        second = self.bundle('bundle-b', [message('stable', 'needle old'),
                                          message('stable', 'needle changed'),
                                          message(None, 'needle legacy')], snapshot='2026-09-02T00:00:00+08:00')
        second_id = import_bundle(self.library, second, 'synthetic_owner')['source_id']
        result = search_messages(self.library, 'needle', limit=20)
        self.assertEqual(len(result['items']), 5)
        self.assertEqual(library_status(self.library)['message_count'], 6)
        self.assertEqual(library_status(self.library)['unique_message_versions'], 5)
        self.assertEqual(sum('needle old' in item['snippet'] for item in result['items']), 2)
        self.assertEqual(sum('needle changed' in item['snippet'] for item in result['items']), 1)
        self.assertEqual({item['source_id'] for item in result['items']}, {first_id, second_id})
        self.assertEqual(len([item for item in result['items'] if 'needle legacy' in item['snippet']]), 2)

    def test_filters_inclusive_exclusive_and_unknown_time(self):
        source = self.bundle('bundle-a', [message('one', '主题 A', 100, sender='我'),
                                          message('two', '主题 B', 200),
                                          message('three', '主题 C', 300, kind='图片'),
                                          {'id': 'unknown', 'content': '主题 U', 'time': '未知时间',
                                           'sender': '对方', 'type': '文本'}])
        import_bundle(self.library, source, 'synthetic_owner')
        group = self.bundle('bundle-group', [message('group', '主题 G', 200)], username='synthetic_group@chatroom')
        import_bundle(self.library, group, 'synthetic_owner')
        result = search_messages(self.library, '主题', conversation='synthetic_friend', since=200,
                                 until=300, sender='对', message_type='文本')
        self.assertEqual([item['snippet'] for item in result['items']], ['主题 B'])
        self.assertEqual(len(search_messages(self.library, '主题', since=200, until=301)['items']), 3)
        self.assertEqual(len(search_messages(self.library, '主题', conversation='wrong')['items']), 0)
        self.assertEqual(len(search_messages(self.library, '主题', message_type='图片')['items']), 1)
        unknown = [item for item in search_messages(self.library, '主题')['items'] if item['time'] == '未知时间']
        self.assertEqual(len(unknown), 1)
        self.assertIsNone(unknown[0]['timestamp'])

    def test_literal_fts_metacharacters_and_short_chinese(self):
        source = self.bundle('bundle-a', [message('one', 'abc"def *?[x] %_ 你好 Ｐｒｏ'),
                                          message('two', 'ABC"def unrelated')])
        import_bundle(self.library, source, 'synthetic_owner')
        for term in ('*?[x]', '%_', '你好'):
            with self.subTest(term=term):
                result = search_messages(self.library, term)
                self.assertEqual(len(result['items']), 1)
                self.assertIn(term, result['items'][0]['snippet'])
        self.assertEqual(len(search_messages(self.library, 'abc"def')['items']), 2)
        self.assertEqual(len(search_messages(self.library, 'ABC"def')['items']), 2)
        folded = search_messages(self.library, 'pro')
        self.assertEqual(folded['match_mode'], 'nfkc_casefold_literal')
        self.assertEqual(len(folded['items']), 1)
        self.assertIn('Ｐｒｏ', folded['items'][0]['snippet'])
        self.assertEqual(search_messages(self.library, '不存在')['items'], [])

    def test_context_is_exact_snapshot_and_bounded(self):
        original = self.bundle('bundle-a', [message(str(n), f'original row {n} needle') for n in range(5)])
        original_id = import_bundle(self.library, original, 'synthetic_owner')['source_id']
        ref = next(item['ref'] for item in search_messages(self.library, 'original row 2')['items'])
        newer = self.bundle('bundle-b', [message(str(n), f'newer row {n} needle') for n in range(5)])
        import_bundle(self.library, newer, 'synthetic_owner')
        context = read_context(self.library, ref, before=1, after=1)
        self.assertEqual([item['row_index'] for item in context['items']], [1, 2, 3])
        self.assertTrue(all(item['source_id'] == original_id for item in context['items']))
        self.assertTrue(all('original' in item['content'] for item in context['items']))
        self.assertEqual(context['items'][1]['ref'], ref)
        with self.assertRaisesRegex(HistoryError, 'invalid_context_window'):
            read_context(self.library, ref, before=21)
        with self.assertRaisesRegex(HistoryError, 'message_ref_not_found'):
            read_context(self.library, 'f' * 64 + ':0')
        long_body = self.bundle('bundle-long', [message('long', 'long ' * 2000)])
        import_bundle(self.library, long_body, 'synthetic_owner')
        long_ref = search_messages(self.library, 'long')['items'][0]['ref']
        self.assertTrue(read_context(self.library, long_ref)['items'][0]['truncated'])
        self.assertLessEqual(len(read_context(self.library, long_ref)['items'][0]['content']), 4000)

    def test_owner_binding_declared_only_and_coverage_warnings(self):
        mismatch = self.bundle('bundle-bad', [message('one', 'bad')], owner='another_owner')
        with self.assertRaisesRegex(HistoryError, 'bundle_owner_account_mismatch'):
            import_bundle(self.library, mismatch, 'synthetic_owner')
        source = self.bundle('bundle-legacy', [message('one', 'legacy')], owner=None,
                             state='partial', snapshot=None)
        result = import_bundle(self.library, source, 'synthetic_owner')
        self.assertEqual(result['owner_verification'], 'declared_only')
        status = library_status(self.library)
        self.assertEqual(status['sources'][0]['state'], 'partial')
        self.assertEqual(status['sources'][0]['owner_verification'], 'declared_only')
        self.assertIn('partial_or_unknown_source_state', status['warnings'])
        self.assertIn('unknown_snapshot_time', status['warnings'])
        self.assertIsNone(status['latest_snapshot_time'])
        self.assertIsNotNone(status['sources'][0]['earliest'])
        self.assertIsNotNone(status['sources'][0]['latest'])
        with self.assertRaisesRegex(HistoryError, 'library_account_mismatch'):
            import_bundle(self.library, source, 'different_owner')

    def test_snapshot_freshness_compares_actual_offset_time(self):
        earlier = '2026-09-01T23:00:00+14:00'
        later = '2026-09-01T12:00:00+00:00'
        first = self.bundle('bundle-a', [message('one', 'first')], snapshot=earlier)
        second = self.bundle('bundle-b', [message('two', 'second')], snapshot=later)
        import_bundle(self.library, first, 'synthetic_owner')
        import_bundle(self.library, second, 'synthetic_owner')
        status = library_status(self.library)
        self.assertEqual(status['latest_snapshot_time'], later)
        self.assertNotIn('unknown_snapshot_time', status['warnings'])

    def test_source_mutation_after_verification_rejected(self):
        source = self.bundle('bundle-a', [message('one', 'stable')])
        def mutate(path):
            result = verify_bundle(path)
            with (source / 'chat.json').open('ab') as handle:
                handle.write(b' ')
            return result
        with patch('wechat_history.library.verify_bundle', side_effect=mutate):
            with self.assertRaisesRegex(HistoryError, 'source_mutated_during_import'):
                import_bundle(self.library, source, 'synthetic_owner')
        self.assertEqual(library_status(self.library)['source_count'], 0)

    def test_transaction_failure_rolls_back_all_rows(self):
        source = self.bundle('bundle-a', [message('one', 'first'), message('two', 'second')])
        from wechat_history import library as module
        original = module._insert_one
        calls = 0
        def fail_second(conn, values, engine):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise sqlite3.OperationalError('artificial failure')
            return original(conn, values, engine)
        with patch('wechat_history.library._insert_one', side_effect=fail_second):
            with self.assertRaisesRegex(HistoryError, 'library_import_failed'):
                import_bundle(self.library, source, 'synthetic_owner')
        status = library_status(self.library)
        self.assertEqual((status['source_count'], status['message_count'], status['unique_message_versions']), (0, 0, 0))
        self.assertEqual(import_bundle(self.library, source, 'synthetic_owner')['state'], 'added')

    def test_page_and_body_caps_and_read_only_files(self):
        source = self.bundle('bundle-a', [message(str(n), f'needle {n}') for n in range(5)])
        import_bundle(self.library, source, 'synthetic_owner')
        db = self.library / 'library.sqlite3'
        before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.library.iterdir()}
        page = search_messages(self.library, 'needle', limit=2)
        self.assertTrue(page['has_more'])
        self.assertEqual(page['next_offset'], 2)
        self.assertEqual(len(search_messages(self.library, 'needle', limit=2, offset=page['next_offset'])['items']), 2)
        self.assertIsNone(search_messages(self.library, 'needle', limit=2, offset=4)['next_offset'])
        read_context(self.library, page['items'][0]['ref'])
        library_status(self.library)
        after = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.library.iterdir()}
        self.assertEqual(before, after)
        self.assertTrue(db.exists())
        with self.assertRaisesRegex(HistoryError, 'invalid_search_page'):
            search_messages(self.library, 'needle', offset=10001)
        oversized = self.bundle('bundle-long', [message('big', 'x' * (128 * 1024 + 1))])
        with self.assertRaisesRegex(HistoryError, 'message_body_limit'):
            import_bundle(self.library, oversized, 'synthetic_owner')

    def test_path_overlap_hardlink_and_unrelated_database(self):
        source = self.bundle('bundle-a', [message('one', 'safe')])
        with self.assertRaisesRegex(HistoryError, 'source_library_overlap'):
            import_bundle(self.library, self.root, 'synthetic_owner')
        nested = self.bundle('bundle-nested', [message('two', 'safe')])
        nested_library = nested / 'child-library'
        init_library(nested_library, 'synthetic_owner')
        with self.assertRaisesRegex(HistoryError, 'source_library_overlap'):
            import_bundle(nested_library, nested, 'synthetic_owner')
        unrelated = private_directory(self.root / 'unrelated')
        sqlite3.connect(unrelated / 'library.sqlite3').close()
        if os.name != 'nt':
            (unrelated / 'library.sqlite3').chmod(0o600)
        with self.assertRaisesRegex(HistoryError, 'not_a_wechat_history_library'):
            import_bundle(unrelated, source, 'synthetic_owner')
        alias = self.root / 'hardlink.sqlite3'
        try:
            os.link(self.library / 'library.sqlite3', alias)
        except OSError:
            self.skipTest('filesystem does not permit hardlinks')
        with self.assertRaisesRegex(HistoryError, 'unsafe_library_database_file'):
            library_status(self.library)

    def test_injected_view_or_trigger_rejected(self):
        source = self.bundle('bundle-a', [message('one', 'safe')])
        db = self.library / 'library.sqlite3'
        with closing(sqlite3.connect(db)) as conn:
            with conn:
                conn.execute('CREATE VIEW injected AS SELECT content FROM message')
        with self.assertRaisesRegex(HistoryError, 'library_schema_invalid'):
            import_bundle(self.library, source, 'synthetic_owner')
        with closing(sqlite3.connect(db)) as conn:
            with conn:
                conn.execute('DROP VIEW injected')
                conn.execute("CREATE TRIGGER injected AFTER INSERT ON message BEGIN SELECT 1; END")
        with self.assertRaisesRegex(HistoryError, 'library_schema_invalid'):
            library_status(self.library)

    def test_source_symlink_rejected_if_supported(self):
        source = self.bundle('bundle-a', [message('one', 'safe')])
        chat = source / 'chat.json'
        original = source / 'chat-original.json'
        chat.rename(original)
        try:
            chat.symlink_to(original)
        except OSError:
            self.skipTest('Windows symlink privilege unavailable')
        with self.assertRaisesRegex(HistoryError, 'reparse'):
            import_bundle(self.library, source, 'synthetic_owner')


if __name__ == '__main__':
    unittest.main()
