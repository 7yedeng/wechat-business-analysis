"""Synthetic end-to-end retrieval; live boundaries are replaced, never exercised."""
from contextlib import redirect_stdout
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from _fixtures import contacts, payload
from wechat_history.bundle import write_bundle
from wechat_history.cli import main
from wechat_history.storage import private_directory


class RetrievalCliTests(unittest.TestCase):
    def command(self, arguments, expected=0):
        with redirect_stdout(io.StringIO()) as capture:
            code = main(arguments)
        value = json.loads(capture.getvalue())
        self.assertEqual(code, expected, value)
        return value

    def source(self, root, name, username, remark, texts):
        directory = root / name
        directory.mkdir()
        data = payload()
        data['contact'] = {'username': username, 'nick_name': remark, 'remark': remark}
        template = data['messages'][0]
        data['messages'] = []
        for position, content in enumerate(texts):
            message = copy.deepcopy(template)
            message.update(id=f'{username}-{position}', content=content,
                           time=f'2026-09-{position + 1:02d}T10:00:00+08:00')
            data['messages'].append(message)
        data['verification'].update(source_row_count=len(texts), selected_row_count=len(texts),
                                    owner_username='synthetic_owner',
                                    snapshot_time='2026-09-29T12:00:00+08:00', state='completed')
        write_bundle(directory, data)
        return directory

    def test_offline_find_search_context_batch_and_reimport(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = private_directory(Path(temporary) / 'private-fixtures')
            first = self.source(root, 'first', 'wxid_synthetic_a', '云桥 Plus 客户',
                                ['你好', '请问 Pro 20x 报价多少', '尚未付款，先咨询'])
            second = self.source(root, 'second', 'synthetic@chatroom', '云桥交流群',
                                 ['Pro 20x 群内询价'])
            library = str(root / 'library')
            with patch('wechat_history.cli.discover_candidates', side_effect=AssertionError('live read')), \
                 patch('wechat_history.cli.open_snapshot', side_effect=AssertionError('live database')):
                indexed = self.command(['index', '--library', library, '--account-id', 'synthetic_owner',
                                        '--input', str(first), '--input', str(second)])
                self.assertEqual(indexed['state'], 'completed')
                self.assertEqual(len(indexed['results']), 2)
                found = self.command(['contacts', '--library', library, '--query', '云桥', '--kind', 'person'])
                self.assertEqual(len(found['result']['items']), 1)
                username = found['result']['items'][0]['username']
                hits = self.command(['search', '--library', library, '--query', 'Pro 20x',
                                     '--conversation', username, '--since', '2026-09-02', '--until', '2026-09-03'])
                self.assertEqual(len(hits['result']['items']), 1)
                reference = hits['result']['items'][0]['ref']
                context = self.command(['context', '--library', library, '--ref', reference,
                                        '--before', '1', '--after', '1'])
                content = '\n'.join(item['content'] for item in context['result']['items'])
                self.assertIn('尚未付款', content)
                self.assertNotIn('群内询价', content)
                self.command(['index', '--library', library, '--account-id', 'synthetic_owner', '--input', str(first)])
                hits = self.command(['search', '--library', library, '--query', 'Pro 20x'])
                self.assertEqual(len(hits['result']['items']), 2)
                self.command(['status', '--library', library])
                rejected = self.command(['search', '--library', library, '--query', '报价',
                                         '--since', '2026-09-03', '--until', '2026-09-01'], 1)
                self.assertEqual(rejected['code'], 'invalid_time_range')

    def test_index_batch_retains_success_and_reports_corrupt_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = private_directory(Path(temporary) / 'private-fixtures')
            good = self.source(root, 'good', 'synthetic_good', '人工客户', ['订阅咨询'])
            corrupt = self.source(root, 'corrupt', 'synthetic_bad', '人工错误源', ['错误数据'])
            (corrupt / 'chat.md').write_text('synthetic tamper', encoding='utf-8')
            library = str(root / 'library')
            result = self.command(['index', '--library', library, '--account-id', 'synthetic_owner',
                                   '--input', str(good), '--input', str(corrupt)], 2)
            self.assertEqual(result['state'], 'partial')
            self.assertEqual([item['state'] for item in result['results']], ['completed', 'failed'])
            hits = self.command(['search', '--library', library, '--query', '订阅'])
            self.assertEqual(len(hits['result']['items']), 1)
            self.command(['index', '--library', library, '--account-id', 'different_owner', '--input', str(good)], 1)

    def test_live_contact_auth_and_invalid_query_block_memory_access(self):
        with patch('wechat_history.cli.discover_candidates', side_effect=AssertionError('memory read')):
            result = self.command(['contacts', '--account', 'C:/synthetic-unread', '--query', '客户'], 1)
            self.assertEqual(result['code'], 'explicit_contact_read_authorization_required')
            result = self.command(['contacts', '--account', 'C:/synthetic-unread', '--query', ' ',
                                   '--authorized-contact-read'], 1)
            self.assertEqual(result['code'], 'invalid_contact_search_arguments')

    def test_index_rejects_overlap_before_creating_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'synthetic-source'
            source.mkdir()
            library = source / 'index'
            result = self.command(['index', '--library', str(library), '--account-id', 'synthetic_owner',
                                   '--input', str(source)], 1)
            self.assertEqual(result['code'], 'library_source_overlap')
            self.assertFalse(library.exists())

    def test_status_limits_source_metadata_without_changing_totals(self):
        fake = {'source_count': 60, 'message_count': 90000,
                'sources': [{'source_id': str(index)} for index in range(60)]}
        with patch('wechat_history.library.library_status', return_value=fake):
            result = self.command(['status', '--library', 'C:/synthetic-unread', '--limit', '10', '--offset', '20'])['result']
        self.assertEqual(result['source_count'], 60)
        self.assertEqual(result['message_count'], 90000)
        self.assertEqual(len(result['sources']), 10)
        self.assertEqual(result['sources'][0]['source_id'], '20')
        self.assertEqual(result['next_offset'], 30)
        with patch('wechat_history.library.library_status', side_effect=AssertionError('must validate before IO')):
            self.command(['status', '--library', 'C:/synthetic-unread', '--limit', '101'], 1)

    def test_synthetic_live_contacts_open_no_message_shards(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            account = root / 'account'
            contact_file = account / 'db_storage/contact/contact.db'
            contact_file.parent.mkdir(parents=True)
            contact_file.write_bytes(b'synthetic-placeholder')
            executable = root / 'Weixin.exe'
            executable.write_bytes(b'synthetic-placeholder-not-executable')
            connection = contacts()
            with patch('wechat_history.cli.discover_candidates', return_value=set()) as memory, \
                 patch('wechat_history.cli.stable_snapshot', return_value={}) as snapshot, \
                 patch('wechat_history.cli.open_snapshot', return_value=(connection, {})) as opened, \
                 patch('wechat_history.cli.databases', side_effect=AssertionError('message discovery forbidden')):
                result = self.command(['contacts', '--account', str(account), '--pid', '999999',
                                       '--exe', str(executable), '--query', '测试', '--authorized-contact-read'])
            self.assertFalse(result['messages_read'])
            self.assertEqual(snapshot.call_args.args[0], [contact_file.resolve()])
            self.assertEqual(opened.call_args.args[0], contact_file.resolve())
            self.assertEqual(memory.call_count, 1)


if __name__ == '__main__':
    unittest.main()
