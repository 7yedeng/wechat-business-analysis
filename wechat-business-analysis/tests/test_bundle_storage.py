import json
import os
import subprocess
import shutil
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from _fixtures import payload
from wechat_history.bundle import normalize_payload, verify_bundle, write_bundle
from wechat_history.records import HistoryError
from wechat_history.storage import _windows_acl, atomic_text, checked_path, output_path, private_directory, relative_file, require_private, run_lock


class BundleTests(unittest.TestCase):
    def test_roundtrip_and_mutation_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            write_bundle(root,payload())
            self.assertEqual(verify_bundle(root)['message_count'],1)
            (root/'chat.md').write_text('tampered',encoding='utf-8')
            with self.assertRaisesRegex(HistoryError,'integrity_mismatch'):
                verify_bundle(root)

    def test_html_injection_and_markdown_remote_image_literal(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            write_bundle(root,payload('<script>alert(1)</script>\n![external](https://example.invalid/pixel.png)'))
            html=(root/'chat.html').read_text(encoding='utf-8')
            self.assertNotIn('<script>',html)
            self.assertIn('&lt;script&gt;',html)
            self.assertNotIn('src="https:',html)
            self.assertIn('    ![external]',(root/'chat.md').read_text(encoding='utf-8'))
            self.assertIn("default-src 'none'",html)

    def test_markdown_contact_and_sender_labels_are_literal(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            data=payload()
            data['contact']['remark']='<img src="https://example.invalid/tracker">'
            data['messages'][0]['sender']='![tracker](https://example.invalid/pixel)'
            write_bundle(root,data)
            text=(root/'chat.md').read_text(encoding='utf-8')
            self.assertNotIn('<img',text)
            self.assertNotIn('![tracker]',text)

    def test_existing_bundle_never_overwritten(self):
        with tempfile.TemporaryDirectory() as directory:
            write_bundle(directory,payload())
            with self.assertRaisesRegex(HistoryError,'overwrite'):
                write_bundle(directory,payload('changed'))

    def test_unverified_media_and_path_traversal_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            data=payload()
            data['messages'][0]['exported_media']=[{'file':'../../escape.jpg','image':True}]
            with self.assertRaisesRegex(HistoryError,'unsafe_artifact_path'):
                write_bundle(root,data)
            for relative in ('../escape','C:/secret','https://example.invalid/a','/root/a'):
                with self.assertRaises(HistoryError):
                    relative_file(root,relative)

    def test_offline_render_drops_untrusted_media_paths(self):
        data=payload()
        data['messages'][0]['exported_media']=[{'file':'../../private.env'}]
        data['messages'][0]['attachment_status']='present'
        cleaned=normalize_payload(data,strip_media=True)
        self.assertNotIn('exported_media',cleaned['messages'][0])
        self.assertIn('exported_media',data['messages'][0])

    def test_filtered_and_empty_bundles_verify(self):
        with tempfile.TemporaryDirectory() as directory:
            data=payload()
            data['verification']['source_row_count']=100
            write_bundle(directory,data)
            self.assertEqual(verify_bundle(directory)['message_count'],1)
        with tempfile.TemporaryDirectory() as directory:
            data=payload()
            data['messages']=[]
            data['verification']['selected_row_count']=0
            write_bundle(directory,data)
            self.assertEqual(verify_bundle(directory)['message_count'],0)

    def test_symlink_escape_rejected_when_supported(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'source.txt').write_text('synthetic')
            try:
                (root/'link.txt').symlink_to(root/'source.txt')
            except OSError:
                self.skipTest('Windows symlink privilege unavailable')
            with self.assertRaisesRegex(HistoryError,'reparse'):
                relative_file(root,'link.txt')

    def test_git_and_source_output_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'.git').mkdir()
            with self.assertRaisesRegex(HistoryError,'git_output'):
                output_path(root/'new')
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            with self.assertRaisesRegex(HistoryError,'source_output_overlap'):
                output_path(root/'inside',account=root)

    def test_unc_rejected_before_filesystem_lookup(self):
        with patch('wechat_history.storage.Path.absolute',side_effect=AssertionError('must not inspect network')):
            for value in ('\\\\server\\share\\history', '//server/share/history', '\\\\?\\C:\\history', '/\\server/share/file', '\\/server/share/file'):
                with self.assertRaisesRegex(HistoryError,'network_or_device'):
                    checked_path(value)

    def test_skill_directory_cannot_be_used_for_chat_output(self):
        with self.assertRaisesRegex(HistoryError,'skill_directory_output'):
            output_path(Path(__file__).resolve().parents[1]/'private-export')

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL integration')
    def test_real_windows_private_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root=private_directory(Path(directory)/'private-synthetic')
            # The creation command independently asserts protected inheritance.
            require_private(root)
            atomic_text(root/'synthetic.txt','non-sensitive artificial fixture')
            self.assertEqual((root/'synthetic.txt').read_text(),'non-sensitive artificial fixture')

    def test_acl_environment_filters_module_path_case_insensitively(self):
        environment={'PSMODULEPATH':'synthetic-upper', 'PsModulePath':'synthetic-mixed',
                     'PATH':'synthetic-path'}
        result=subprocess.CompletedProcess([],0,stdout='WECHAT_ACL_OK',stderr='')
        with patch('wechat_history.storage.os.environ',environment), \
             patch('wechat_history.storage.shutil.which',return_value='synthetic-powershell.exe'), \
             patch('wechat_history.storage.subprocess.run',return_value=result) as runner:
            _windows_acl(Path('C:/synthetic-unread'))
        options=runner.call_args.kwargs
        self.assertFalse(any(key.casefold()=='psmodulepath' for key in options['env']))
        self.assertEqual(options['env']['PATH'],'synthetic-path')
        self.assertEqual(options['env']['WECHAT_HISTORY_ACL_DIR'],str(Path('C:/synthetic-unread')))
        self.assertEqual(options['encoding'],'utf-8')
        self.assertEqual(options['errors'],'replace')

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL negative integration')
    def test_windows_acl_rejects_everyone_and_missing_owner_using_real_shell(self):
        actual_run=subprocess.run
        cases=[
            "$acl = [System.Security.AccessControl.DirectorySecurity]::new(); $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','Allow')); $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new([System.Security.Principal.SecurityIdentifier]::new('S-1-1-0'),'Read','Allow'))",
            "$acl = [System.Security.AccessControl.DirectorySecurity]::new(); $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($system,'FullControl','Allow'))"
        ]
        # Run the real PowerShell validator against purely in-memory synthetic ACLs.
        for replacement in cases:
            def injected(command,**kwargs):
                command=list(command)
                self.assertIn('$acl = Get-Acl -LiteralPath $p',command[-1])
                command[-1]=command[-1].replace('$acl = Get-Acl -LiteralPath $p',replacement)
                return actual_run(command,**kwargs)
            with patch('wechat_history.storage.subprocess.run',side_effect=injected):
                with self.assertRaisesRegex(HistoryError,'private_acl_setup_or_check_failed'):
                    _windows_acl(Path('C:/synthetic-unread'))

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL setter negative integration')
    def test_windows_acl_setter_failure_is_not_success(self):
        actual_run=subprocess.run
        def injected(command,**kwargs):
            command=list(command)
            command[-1]=command[-1].replace('Set-Acl -LiteralPath $p -AclObject $acl',"throw 'synthetic setter failed'")
            return actual_run(command,**kwargs)
        with patch('wechat_history.storage.subprocess.run',side_effect=injected):
            with self.assertRaisesRegex(HistoryError,'private_acl_setup_or_check_failed'):
                _windows_acl(Path('C:/synthetic-unread'),set_new=True)

    @unittest.skipUnless(os.name == 'nt', 'Windows PowerShell fallback integration')
    def test_builtin_windows_powershell_fallback(self):
        original_which=shutil.which
        with tempfile.TemporaryDirectory() as directory:
            with patch('wechat_history.storage.shutil.which',side_effect=lambda name:None if name=='pwsh.exe' else original_which(name)):
                root=private_directory(Path(directory)/'ps5-private-synthetic')
                require_private(root)

    def test_bundle_identity_bound_on_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            write_bundle(directory,payload())
            with self.assertRaisesRegex(HistoryError,'conversation_identity_mismatch'):
                verify_bundle(directory,expected_username='wxid_different')

    def test_atomic_write_failure_preserves_previous_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            path=root/'item.json'
            path.write_text('old')
            with patch('wechat_history.storage.os.replace',side_effect=OSError('test failure')):
                with self.assertRaises(OSError):
                    atomic_text(path,'new')
            self.assertEqual(path.read_text(),'old')
            self.assertEqual(len(list(root.iterdir())),1)

    def test_lock_prevents_concurrent_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            with run_lock(directory):
                with self.assertRaisesRegex(HistoryError,'run_locked'):
                    with run_lock(directory):
                        pass
            self.assertFalse((Path(directory)/'.run.lock').exists())


if __name__=='__main__':
    unittest.main()
