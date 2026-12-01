from contextlib import closing, ExitStack, redirect_stdout
import argparse
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from _fixtures import contacts, payload, shard
from wechat_history.bundle import write_bundle
from wechat_history.cli import checkpoint, configuration, export_live, item_key, main, signature
from wechat_history.records import HistoryError
from wechat_history.storage import atomic_json


class CliTests(unittest.TestCase):
    def config(self, root):
        account=root/'wxid_owner_abcd'
        account.mkdir()
        exe=root/'Weixin.exe'
        exe.write_bytes(b'synthetic-not-executable')
        return argparse.Namespace(account=str(account),exe=str(exe),owner=None,pid=999999,
            conversation=['测试联系人'],since=None,until=None,media='none',max_messages=200000,
            output=str(root/'run'),resume=False,authorized_local_read=True)

    def test_auth_required_before_any_sensitive_operation(self):
        args=argparse.Namespace(authorized_local_read=False)
        with self.assertRaisesRegex(HistoryError,'authorization_required'):
            configuration(args)

    def test_configuration_deduplicates_and_time_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            args=self.config(Path(directory))
            args.conversation=['测试联系人',' 测试联系人 ']
            args.since='2026-09-01'
            args.until='2026-10-01'
            config=configuration(args)
            self.assertEqual(config['owner'],'wxid_owner')
            self.assertEqual(len(config['selectors']),1)
            self.assertLess(config['since'],config['until'])

    def test_checkpoint_changes_and_corrupt_files_not_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            config=configuration(self.config(root))
            with patch('wechat_history.cli.private_directory',side_effect=lambda p:p.mkdir()),patch('wechat_history.cli.require_private'):
                run,manifest=checkpoint(root/'run',config,resume=False)
                out=run/'conversation-test'
                out.mkdir()
                write_bundle(out,payload())
                manifest['items'][item_key('测试联系人')]={'state':'completed','output':out.name,'selector':'测试联系人','contact_username':'wxid_friend'}
                atomic_json(run/'manifest.json',manifest)
                _,again=checkpoint(run,config,resume=True)
                self.assertEqual(again['signature'],signature(config))
                changed={**config,'media':'images'}
                with self.assertRaisesRegex(HistoryError,'configuration_mismatch'):
                    checkpoint(run,changed,resume=True)
                (out/'chat.md').write_text('changed')
                with self.assertRaisesRegex(HistoryError,'integrity_mismatch'):
                    checkpoint(run,config,resume=True)

    def test_render_and_verify_never_invoke_live_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            source=root/'input.json'
            source.write_text(json.dumps(payload()),encoding='utf-8')
            with patch('wechat_history.cli.discover_candidates',side_effect=AssertionError('live adapter called')),patch('wechat_history.cli.private_directory',side_effect=lambda p:p.mkdir()),redirect_stdout(io.StringIO()):
                self.assertEqual(main(['render','--input',str(source),'--output',str(root/'out')]),0)
                self.assertEqual(main(['verify','--input',str(root/'out')]),0)

    def test_doctor_no_memory_or_chat_read(self):
        with patch('wechat_history.cli.discover_candidates',side_effect=AssertionError('memory read')),patch('wechat_history.cli.open_snapshot',side_effect=AssertionError('chat read')),redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['doctor']),0)
            result=json.loads(output.getvalue())
            self.assertFalse(result['live_memory_read_performed'])

    def test_synthetic_pipeline_and_resume_skip_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            args=self.config(root)
            account=Path(args.account)
            contact_path=account/'contact.db'
            message_path=account/'message_0.db'
            people, messages=contacts(),shard()
            def open_fake(path,snapshot,candidates):
                return (people if path==contact_path else messages),{'database':path.name,'integrity_check':'ok','page_authentication':'passed'}
            with ExitStack() as stack:
                stack.enter_context(patch('wechat_history.cli.os.name','nt'))
                stack.enter_context(patch('wechat_history.cli.private_directory',side_effect=lambda p:p.mkdir()))
                stack.enter_context(patch('wechat_history.cli.require_private'))
                stack.enter_context(patch('wechat_history.cli.databases',return_value=(contact_path,[message_path])))
                discover=stack.enter_context(patch('wechat_history.cli.discover_candidates',return_value=set()))
                stack.enter_context(patch('wechat_history.cli.stable_snapshot',return_value={}))
                stack.enter_context(patch('wechat_history.cli.open_snapshot',side_effect=open_fake))
                stack.enter_context(redirect_stdout(io.StringIO()))
                self.assertEqual(export_live(args),0)
                self.assertEqual(discover.call_count,1)
                args.resume=True
                self.assertEqual(export_live(args),0)
                self.assertEqual(discover.call_count,1)
                manifest=json.loads((Path(args.output)/'manifest.json').read_text(encoding='utf-8'))
                self.assertEqual(next(iter(manifest['items'].values()))['message_count'],2)

    def test_unexpected_media_failure_preserves_verified_messages(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            args=self.config(root)
            args.media='images'
            account=Path(args.account)
            contact_path=account/'contact.db'
            message_path=account/'message_0.db'
            people,messages=contacts(),shard()
            def open_fake(path,snapshot,candidates):
                return (people if path==contact_path else messages),{'database':path.name,'integrity_check':'ok'}
            with ExitStack() as stack:
                stack.enter_context(patch('wechat_history.cli.os.name','nt'))
                stack.enter_context(patch('wechat_history.cli.private_directory',side_effect=lambda p:p.mkdir()))
                stack.enter_context(patch('wechat_history.cli.databases',return_value=(contact_path,[message_path])))
                stack.enter_context(patch('wechat_history.cli.discover_candidates',return_value=set()))
                stack.enter_context(patch('wechat_history.cli.stable_snapshot',return_value={}))
                stack.enter_context(patch('wechat_history.cli.open_snapshot',side_effect=open_fake))
                stack.enter_context(patch('wechat_history.media.collect_media',side_effect=RuntimeError('untrusted error text')))
                output=stack.enter_context(redirect_stdout(io.StringIO()))
                self.assertEqual(export_live(args),2)
                self.assertNotIn('untrusted error text',output.getvalue())
                manifest=json.loads((Path(args.output)/'manifest.json').read_text(encoding='utf-8'))
                item=next(iter(manifest['items'].values()))
                self.assertEqual(item['state'],'partial')
                exported=json.loads((Path(args.output)/item['output']/'chat.json').read_text(encoding='utf-8'))
                self.assertEqual(len(exported['messages']),2)
                self.assertEqual(exported['verification']['media']['reason_codes'],['media_adapter_failed'])

    def test_failed_retry_stays_bound_after_nickname_is_reassigned(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            args=self.config(root)
            account=Path(args.account)
            contact_path=account/'contact.db'
            message_path=account/'message_0.db'
            phase=[0]
            def open_fake(path,snapshot,candidates):
                if path==contact_path:
                    entries=[('wxid_friend','A','测试联系人'),('wxid_other','B','别名')]
                    if phase[0]:
                        entries=[('wxid_friend','A','旧备注'),('wxid_other','B','测试联系人')]
                    return contacts(entries),{'database':path.name,'integrity_check':'ok'}
                return shard(),{'database':path.name,'integrity_check':'ok'}
            with ExitStack() as stack:
                stack.enter_context(patch('wechat_history.cli.os.name','nt'))
                stack.enter_context(patch('wechat_history.cli.private_directory',side_effect=lambda p:p.mkdir()))
                stack.enter_context(patch('wechat_history.cli.require_private'))
                stack.enter_context(patch('wechat_history.cli.databases',return_value=(contact_path,[message_path])))
                stack.enter_context(patch('wechat_history.cli.discover_candidates',return_value=set()))
                stack.enter_context(patch('wechat_history.cli.stable_snapshot',return_value={}))
                stack.enter_context(patch('wechat_history.cli.open_snapshot',side_effect=open_fake))
                stack.enter_context(redirect_stdout(io.StringIO()))
                with patch('wechat_history.cli.write_bundle',side_effect=OSError('synthetic output failure')):
                    self.assertEqual(export_live(args),1)
                manifest=json.loads((Path(args.output)/'manifest.json').read_text(encoding='utf-8'))
                self.assertEqual(next(iter(manifest['items'].values()))['contact_username'],'wxid_friend')
                phase[0]=1
                args.resume=True
                self.assertEqual(export_live(args),0)
                manifest=json.loads((Path(args.output)/'manifest.json').read_text(encoding='utf-8'))
                item=next(iter(manifest['items'].values()))
                data=json.loads((Path(args.output)/item['output']/'chat.json').read_text(encoding='utf-8'))
                self.assertEqual(data['contact']['username'],'wxid_friend')
                self.assertEqual(len(data['messages']),2)


if __name__=='__main__':
    unittest.main()
