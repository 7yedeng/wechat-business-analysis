from contextlib import closing
import unittest
import zstandard

from _fixtures import contacts, shard
from wechat_history.records import HistoryError, collect_records, resolve_contact, safe_content, time_bound


class RecordTests(unittest.TestCase):
    def test_exact_contact_and_normalized_remark(self):
        with closing(contacts([('wxid_a','A','测试（A）'),('wxid_b','B','B')])) as conn:
            self.assertEqual(resolve_contact(conn,'测试 (A)')['username'],'wxid_a')
            self.assertEqual(resolve_contact(conn,'wxid_b')['username'],'wxid_b')
            with self.assertRaisesRegex(HistoryError,'contact_not_found'):
                resolve_contact(conn,'测试')

    def test_ambiguous_names_never_guessed(self):
        with closing(contacts([('wxid_a','同名',''),('wxid_b','同名','')])) as conn:
            with self.assertRaisesRegex(HistoryError,'ambiguous_contact'):
                resolve_contact(conn,'同名')

    def test_bound_username_never_falls_back_to_someones_nickname(self):
        with closing(contacts([('wxid_b','wxid_a','')])) as conn:
            with self.assertRaisesRegex(HistoryError,'contact_not_found'):
                resolve_contact(conn,'wxid_a',username_only=True)

    def test_multiple_shards_have_separate_sender_ids(self):
        with closing(contacts()) as people, closing(shard()) as first, closing(shard(mapping=[(2,'wxid_friend'),(669,'wxid_owner')])) as second:
            messages, report = collect_records(people,[('message_0.db',first),('message_1.db',second)],resolve_contact(people,'wxid_friend'),'wxid_owner')
            self.assertEqual([m['sender'] for m in messages],['我','对方','对方','我'])
            self.assertEqual(report['duplicate_server_ids_preserved'],2)
            self.assertEqual(len({m['id'] for m in messages}),4)

    def test_filtered_count_ledger_and_exclusive_end(self):
        with closing(contacts()) as people, closing(shard()) as conn:
            messages, report = collect_records(people,[('message_0.db',conn)],resolve_contact(people,'wxid_friend'),'wxid_owner',since=100,until=200)
            self.assertEqual([m['timestamp'] for m in messages],[100])
            self.assertEqual((report['source_row_count'],report['selected_row_count'],report['excluded_by_time']),(2,1,1))

    def test_empty_time_filter_retains_source_evidence(self):
        with closing(contacts()) as people, closing(shard()) as conn:
            messages, report = collect_records(people,[('message_0.db',conn)],resolve_contact(people,'wxid_friend'),'wxid_owner',since=999)
            self.assertEqual(messages,[])
            self.assertEqual(report['source_row_count'],2)
            self.assertIsNone(report['earliest'])

    def test_group_members_not_all_called_other(self):
        group='group123@chatroom'
        rows=[(1,1,1,2,100,'wxid_owner:\n自己发言',1,None),(2,1,2,669,200,'wxid_friend:\n成员发言',2,None),(3,1,3,777,300,'陌生成员发言',3,None)]
        with closing(contacts()) as people, closing(shard(group, rows, [(2,'wxid_owner'),(669,'wxid_friend'),(777,'wxid_member')])) as conn:
            messages, report=collect_records(people,[('message_0.db',conn)],resolve_contact(people,group),'wxid_owner')
            self.assertEqual([m['sender'] for m in messages],['我','测试联系人','wxid_member'])
            self.assertEqual(messages[1]['content'],'成员发言')
            self.assertEqual(report['conversation_kind'],'group')

    def test_unknown_sender_kept_unknown(self):
        with closing(contacts()) as people, closing(shard(mapping=[(9,'wxid_owner')])) as conn:
            messages, report=collect_records(people,[('message_0.db',conn)],resolve_contact(people,'wxid_friend'),'wxid_owner')
            self.assertEqual(report['unknown_sender_count'],2)
            self.assertTrue(all(m['sender']=='未知发送方' for m in messages))

    def test_zstd_and_unparsed_binary_count(self):
        rows=[(1,1,1,2,100,zstandard.ZstdCompressor().compress('测试压缩'.encode()),1,None),(2,1,2,669,200,b'\xff\x81\x00',2,None)]
        with closing(contacts()) as people, closing(shard(entries=rows)) as conn:
            messages, report=collect_records(people,[('message_0.db',conn)],resolve_contact(people,'wxid_friend'),'wxid_owner')
            self.assertEqual(messages[0]['content'],'测试压缩')
            self.assertEqual(report['unparsed_binary_count'],1)

    def test_limit_fails_not_silent_truncation(self):
        with closing(contacts()) as people, closing(shard()) as conn:
            with self.assertRaisesRegex(HistoryError,'record_limit'):
                collect_records(people,[('message_0.db',conn)],resolve_contact(people,'wxid_friend'),'wxid_owner',limit=1)

    def test_time_offset_and_invalid_range(self):
        self.assertEqual(time_bound('2026-09-01'),time_bound('2026-08-31T16:00:00Z'))
        with self.assertRaises(HistoryError):
            time_bound('bad date')

    def test_nested_card_never_leaks_media_keys(self):
        text='<msg><appmsg><title>回复</title><content>&lt;msg&gt;&lt;img aeskey="secret" cdnthumburl="private"/&gt;&lt;/msg&gt;</content></appmsg></msg>'
        self.assertEqual(safe_content(text,49),'回复\n[引用图片]')
        self.assertNotIn('secret',safe_content('前文\n<msg><img aeskey="secret"/></msg>',49))
        self.assertEqual(safe_content('<!DOCTYPE x><msg/>',49),'[不解析含实体声明的卡片]')


if __name__=='__main__':
    unittest.main()
