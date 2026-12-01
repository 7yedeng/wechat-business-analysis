from contextlib import closing
import sqlite3
import unittest

from _fixtures import contacts
from wechat_history.contacts import CONTACT_SCAN_LIMIT, search_contacts
from wechat_history.records import HistoryError


class ContactSearchTests(unittest.TestCase):
    def test_ranks_exact_prefix_and_contains_matches(self):
        rows = [
            ('wxid_contains', 'A list of Alice fans', ''),
            ('wxid_prefix', 'Alice Cooper', ''),
            ('wxid_exact', 'Alice', ''),
        ]
        with closing(contacts(rows)) as conn:
            result = search_contacts(conn, 'alice')
        self.assertEqual([item['username'] for item in result['items']],
                         ['wxid_exact', 'wxid_prefix', 'wxid_contains'])
        self.assertEqual([item['match'] for item in result['items']], [
            {'label': 'exact', 'score': 100},
            {'label': 'prefix', 'score': 80},
            {'label': 'contains', 'score': 60},
        ])
        self.assertEqual(result['mode'], 'literal')

    def test_normalizes_nfkc_whitespace_and_case_for_chinese_and_latin(self):
        rows = [('wxid_cn', '测试（ A ）', '备注'), ('wxid_chinese', '这里有张三同学', '')]
        with closing(contacts(rows)) as conn:
            exact = search_contacts(conn, ' 测试 (a) ')
            contains = search_contacts(conn, ' 张三 ')
        self.assertEqual(exact['items'][0]['match']['label'], 'exact')
        self.assertEqual(contains['items'][0]['username'], 'wxid_chinese')
        self.assertEqual(contains['items'][0]['match']['label'], 'contains')

    def test_fuzzy_is_opt_in_and_supports_a_near_typo(self):
        with closing(contacts([('wxid_alice', 'Alice', '')])) as conn:
            literal = search_contacts(conn, 'alcie')
            approximate = search_contacts(conn, 'alcie', fuzzy=True)
        self.assertEqual(literal['items'], [])
        self.assertEqual(approximate['mode'], 'fuzzy')
        self.assertEqual(approximate['items'][0]['match']['label'], 'fuzzy')
        self.assertLess(approximate['items'][0]['match']['score'], 60)

    def test_short_fuzzy_queries_do_not_approximate(self):
        with closing(contacts([('wxid_abc', 'abcd', '')])) as conn:
            result = search_contacts(conn, 'abc', fuzzy=True)
        # This direct substring match remains available, but there is no fuzzy fallback.
        self.assertEqual(result['items'][0]['match']['label'], 'prefix')

    def test_same_display_name_keeps_distinct_usernames(self):
        with closing(contacts([('wxid_a', '同名', ''), ('wxid_b', '同名', '')])) as conn:
            result = search_contacts(conn, '同名')
        self.assertEqual([item['username'] for item in result['items']], ['wxid_a', 'wxid_b'])
        self.assertEqual(len(result['items']), 2)

    def test_duplicate_username_metadata_is_deduplicated_and_current_match_returned(self):
        rows = [
            ('wxid_renamed', '旧昵称', '旧备注'),
            ('wxid_renamed', '新昵称', '新备注'),
            ('wxid_other', '新昵称', ''),
        ]
        with closing(contacts(rows)) as conn:
            renamed = search_contacts(conn, '新备注')
            same_name = search_contacts(conn, '新昵称')
        self.assertEqual(len(renamed['items']), 1)
        self.assertEqual(renamed['items'][0]['username'], 'wxid_renamed')
        self.assertEqual((renamed['items'][0]['nick_name'], renamed['items'][0]['remark']),
                         ('新昵称', '新备注'))
        self.assertEqual([item['username'] for item in same_name['items']],
                         ['wxid_other', 'wxid_renamed'])

    def test_person_group_filters_use_chatroom_suffix(self):
        rows = [
            ('wxid_person', '测试联系人', ''),
            ('group123@chatroom', '测试群', ''),
            ('wxid_named_group', 'group123@chatroom', ''),
        ]
        with closing(contacts(rows)) as conn:
            all_items = search_contacts(conn, '测试')
            people = search_contacts(conn, '测试', kind='person')
            groups = search_contacts(conn, '测试', kind='group')
        self.assertEqual({item['username'] for item in all_items['items']},
                         {'wxid_person', 'group123@chatroom'})
        self.assertEqual([item['username'] for item in people['items']], ['wxid_person'])
        self.assertEqual([item['username'] for item in groups['items']], ['group123@chatroom'])
        self.assertEqual(groups['items'][0]['kind'], 'group')

    def test_ordering_pagination_and_next_offset_are_deterministic(self):
        rows = [('wxid_c', '共同名称', ''), ('wxid_a', '共同名称', ''),
                ('wxid_b', '共同名称', '')]
        with closing(contacts(rows)) as conn:
            first = search_contacts(conn, '共同', limit=1)
            second = search_contacts(conn, '共同', limit=1, offset=first['next_offset'])
            last = search_contacts(conn, '共同', limit=2, offset=2)
        self.assertEqual(first['items'][0]['username'], 'wxid_a')
        self.assertTrue(first['has_more'])
        self.assertEqual(first['next_offset'], 1)
        self.assertEqual(second['items'][0]['username'], 'wxid_b')
        self.assertTrue(second['has_more'])
        self.assertEqual(second['next_offset'], 2)
        self.assertEqual([item['username'] for item in last['items']], ['wxid_c'])
        self.assertFalse(last['has_more'])
        self.assertIsNone(last['next_offset'])

    def test_literal_sql_metacharacters_are_not_wildcards_or_sql(self):
        rows = [
            ('wxid_literal', "50%_it's ' OR 1=1 --", ''),
            ('wxid_other', 'plain contact', ''),
        ]
        with closing(contacts(rows)) as conn:
            metacharacters = search_contacts(conn, '%_')
            quote = search_contacts(conn, "' OR 1=1 --")
        self.assertEqual([item['username'] for item in metacharacters['items']], ['wxid_literal'])
        self.assertEqual([item['username'] for item in quote['items']], ['wxid_literal'])

    def test_tuple_rows_are_supported(self):
        conn = contacts([('wxid_tuple', 'Tuple Contact', '')])
        conn.row_factory = None
        with closing(conn):
            result = search_contacts(conn, 'tuple')
        self.assertEqual(result['items'][0]['username'], 'wxid_tuple')

    def test_reads_contact_table_only(self):
        with closing(contacts([('wxid_safe', 'Safe Contact', '')])) as conn:
            conn.execute('CREATE TABLE message(local_content TEXT)')
            reads = set()

            def authorize(action, arg1, arg2, database, trigger):
                if action == sqlite3.SQLITE_READ:
                    reads.add(arg1)
                    if arg1 != 'contact':
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            conn.set_authorizer(authorize)
            try:
                result = search_contacts(conn, 'safe')
            finally:
                conn.set_authorizer(None)
        self.assertEqual([item['username'] for item in result['items']], ['wxid_safe'])
        self.assertEqual(reads, {'contact'})

    def test_rejects_empty_and_out_of_bounds_arguments(self):
        with closing(contacts()) as conn:
            bad_queries = ['', ' \t\n', 'x' * 129, None, 7]
            for query in bad_queries:
                with self.subTest(query=query), self.assertRaises(ValueError):
                    search_contacts(conn, query)

            for limit in (0, 51, True, 1.5):
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    search_contacts(conn, 'friend', limit=limit)
            for offset in (-1, 1001, True, 1.5):
                with self.subTest(offset=offset), self.assertRaises(ValueError):
                    search_contacts(conn, 'friend', offset=offset)
            for invalid_kind in ('Person', 'other', None):
                with self.subTest(kind=invalid_kind), self.assertRaises(ValueError):
                    search_contacts(conn, 'friend', kind=invalid_kind)
            with self.assertRaises(ValueError):
                search_contacts(conn, 'friend', fuzzy=1)

    def test_contact_scan_limit_fails_instead_of_returning_partial_results(self):
        conn = contacts()
        with closing(conn):
            conn.execute('DELETE FROM contact')
            conn.executemany(
                'INSERT INTO contact(username,nick_name,remark) VALUES(?,?,?)',
                ((f'wxid_{index:06d}', 'test name', '')
                 for index in range(CONTACT_SCAN_LIMIT + 1)),
            )
            with self.assertRaisesRegex(HistoryError, 'contact_scan_limit_exceeded'):
                search_contacts(conn, 'test')


if __name__ == '__main__':
    unittest.main()
