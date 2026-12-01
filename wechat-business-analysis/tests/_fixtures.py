import hashlib
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))


def connection():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    return conn


def contacts(entries=None):
    conn = connection()
    conn.execute('CREATE TABLE contact(username TEXT,nick_name TEXT,remark TEXT)')
    conn.executemany('INSERT INTO contact VALUES(?,?,?)', entries or [('wxid_owner','自己',''), ('wxid_friend','朋友','测试联系人'), ('group123@chatroom','测试群','')])
    return conn


def shard(username='wxid_friend', entries=None, mapping=None):
    conn = connection()
    conn.execute('CREATE TABLE Name2Id(user_name TEXT)')
    conn.executemany('INSERT INTO Name2Id(rowid,user_name) VALUES(?,?)', mapping or [(2,'wxid_owner'),(669,'wxid_friend')])
    table = 'Msg_' + hashlib.md5(username.encode()).hexdigest()
    conn.execute(f'CREATE TABLE "{table}" (local_id INTEGER,local_type INTEGER,server_id INTEGER,real_sender_id INTEGER,create_time INTEGER,message_content,sort_seq INTEGER,packed_info_data BLOB)')
    conn.executemany(f'INSERT INTO "{table}" VALUES(?,?,?,?,?,?,?,?)', entries or [(1,1,111,2,100,'人工测试消息',1,None),(2,1,222,669,200,'人工测试回复',2,None)])
    return conn


def payload(content='人工测试文本'):
    return {'contact': {'username':'wxid_friend','nick_name':'测试朋友','remark':''},
        'messages':[{'id':'abc123', 'content':content, 'time':'2026-09-01T00:00:00+08:00','sender':'我','type':'文本','type_code':1}],
        'verification': {'source_row_count':1, 'selected_row_count':1}}
