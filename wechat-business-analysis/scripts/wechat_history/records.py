"""Message selection, shard-local identities, readable records. No process or disk writes."""
import collections
import datetime as dt
import hashlib
import re
import xml.etree.ElementTree as ET

from .backend import decode_content, norm, LOCAL_TZ, TYPE_NAMES


class HistoryError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def time_bound(value):
    if not value:
        return None
    try:
        value = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if value.tzinfo is None:
            value = value.replace(tzinfo=LOCAL_TZ)
        return int(value.timestamp())
    except (ValueError, OverflowError, OSError):
        raise HistoryError('invalid_time_bound') from None


def safe_content(text, type_code, depth=0):
    if type_code in (1, 10000):
        return text
    if depth > 4:
        return '[嵌套卡片]'
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        return '[不解析含实体声明的卡片]'
    embedded = re.search(r'<\?xml\b|<msg(?:\s|>)', text)
    if embedded and embedded.start() > 0:
        return text[:embedded.start()].rstrip() + '\n' + safe_content(text[embedded.start():], type_code, depth + 1)
    if text.lstrip().startswith('<'):
        try:
            root = ET.fromstring(text)
            items = []
            for tag in ('title', 'des', 'content', 'replacemsg', 'label', 'filename', 'fileext'):
                for element in root.iter(tag):
                    if element.text:
                        items.append(safe_content(element.text, type_code, depth + 1))
            fallback = '引用图片' if root.find('.//img') is not None and type_code != 3 else TYPE_NAMES.get(type_code, '消息')
            return '\n'.join(dict.fromkeys(items)) or '[' + fallback + ']'
        except ET.ParseError:
            return '[' + TYPE_NAMES.get(type_code, '消息') + '：卡片结构未解析]'
    return re.sub(r'(?i)(aeskey|cdnthumbaeskey|authkey)(\s*=\s*)[\"\'][^\"\']*[\"\']', r'\1\2[已省略]', text)


def resolve_contact(conn, selector, *, username_only=False):
    conn.create_function('target_norm', 1, norm, deterministic=True)
    try:
        exact = conn.execute('SELECT username,nick_name,remark FROM contact WHERE username=?', (selector,)).fetchall()
        rows = exact if username_only else exact or conn.execute('SELECT username,nick_name,remark FROM contact WHERE target_norm(remark)=? OR target_norm(nick_name)=?', (norm(selector), norm(selector))).fetchall()
    except Exception:
        raise HistoryError('unsupported_contact_schema') from None
    if not rows:
        raise HistoryError('contact_not_found')
    if len(rows) != 1:
        raise HistoryError('ambiguous_contact_use_exact_username')
    contact = dict(rows[0])
    if not isinstance(contact['username'], str) or not contact['username']:
        raise HistoryError('invalid_contact_identifier')
    return contact


def sender_map(conn, ids):
    if not ids:
        return {}
    # This is the message shard's namespace, never the resource database's rowids.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='Name2Id'").fetchone():
        return {}
    cols = {r[1] for r in conn.execute('PRAGMA table_info(Name2Id)')}
    column = next((n for n in ('user_name', 'username', 'userName') if n in cols), None)
    if not column:
        return {}
    result = {}
    ids = sorted(ids)
    for start in range(0, len(ids), 800):
        part = ids[start:start + 800]
        for row in conn.execute(f'SELECT rowid,"{column}" FROM Name2Id WHERE rowid IN ({",".join("?" for _ in part)})', part):
            result[int(row[0])] = row[1]
    return result


def display_names(contact_conn, usernames):
    names = {}
    users = sorted(user for user in usernames if isinstance(user, str) and user)
    for start in range(0, len(users), 800):
        part = users[start:start + 800]
        rows = contact_conn.execute(f'SELECT username,nick_name,remark FROM contact WHERE username IN ({",".join("?" for _ in part)})', part)
        for row in rows:
            names[row['username']] = row['remark'] or row['nick_name'] or row['username']
    return names


def media_references(text, packed):
    if isinstance(packed, str):
        packed = packed.encode('utf-8')
    refs = set(re.findall(r'(?i)(?:md5|rawmd5)=[\"\']([0-9a-f]{32})[\"\']', text))
    if packed:
        refs.update(match.decode('ascii') for match in re.findall(rb'[0-9a-fA-F]{32}', packed))
    return sorted(value.lower() for value in refs)


def collect_records(contact_conn, shards, contact, owner, *, since=None, until=None, limit=200000):
    if since is not None and until is not None and since >= until:
        raise HistoryError('invalid_time_range')
    username = contact['username']
    group = username.endswith('@chatroom')
    table = 'Msg_' + hashlib.md5(username.encode('utf-8')).hexdigest()
    messages, coverage = [], []
    for name, conn in shards:
        present = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())
        if not present:
            coverage.append({'database': name, 'table_present': False, 'total_rows': 0, 'selected_rows': 0})
            continue
        columns = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
        required = ['local_id', 'local_type', 'server_id', 'real_sender_id', 'create_time', 'message_content', 'sort_seq']
        if not set(required) <= columns:
            raise HistoryError('unsupported_message_schema')
        chosen = required + [n for n in ('compress_content', 'packed_info_data') if n in columns]
        where, params = [], []
        if since is not None:
            where.append('create_time>=?')
            params.append(since)
        if until is not None:
            where.append('create_time<?')
            params.append(until)
        clause = (' WHERE ' + ' AND '.join(where)) if where else ''
        total = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        count = conn.execute(f'SELECT COUNT(*) FROM "{table}"{clause}', params).fetchone()[0]
        if len(messages) + count > limit:
            raise HistoryError('record_limit_exceeded_narrow_time_range')
        rows = conn.execute(f'SELECT {",".join(chosen)} FROM "{table}"{clause} ORDER BY sort_seq,local_id', params).fetchall()
        if len(rows) != count:
            raise HistoryError('row_count_mismatch')
        mapping = sender_map(conn, {int(row['real_sender_id']) for row in rows if row['real_sender_id'] is not None})
        for row in rows:
            raw = dict(row)
            text, codec = decode_content(raw['message_content'])
            if not text and raw.get('compress_content'):
                text, codec = decode_content(raw['compress_content'])
            kind = int(raw['local_type']) & 0xFFFFFFFF
            sender = mapping.get(raw['real_sender_id'])
            if group and sender and text.startswith(sender + ':\n'):
                text = text[len(sender) + 2:]
            known = sender == owner or (bool(sender) and group) or sender == username
            direction = 'system' if kind == 10000 else ('outgoing' if sender == owner else 'incoming' if known else 'unknown')
            display_type = TYPE_NAMES.get(kind, f'未知类型{kind}')
            if int(raw['local_type']) == 8594229559345:
                display_type = '红包'
            elif int(raw['local_type']) == 244813135921:
                display_type = '引用回复'
            message_id = hashlib.sha256(f'{username}\0{name}\0{raw["local_id"]}'.encode()).hexdigest()[:24]
            messages.append({'id': message_id, 'source_db': name, 'local_id': raw['local_id'],
                'server_id': str(raw['server_id']), 'sort_seq': raw['sort_seq'],
                'timestamp': int(raw['create_time']), 'time': dt.datetime.fromtimestamp(int(raw['create_time']), LOCAL_TZ).isoformat(),
                'sender': '系统' if direction == 'system' else '我' if direction == 'outgoing' else '未知发送方',
                'direction': direction, 'sender_username': sender, 'sender_id': raw['real_sender_id'],
                'type_code': raw['local_type'], 'type': display_type, 'content': safe_content(text, kind), 'decoding': codec,
                'media_references': media_references(text, raw.get('packed_info_data')) if kind in (3, 43) else [],
                'attachment_status': '未提取媒体或原始卡片' if kind in (3,34,43,47,49,11000) else None})
        coverage.append({'database': name, 'table_present': True, 'total_rows': total, 'selected_rows': count})
    names = display_names(contact_conn, {m['sender_username'] for m in messages}) if group else {}
    for message in messages:
        if message['direction'] == 'incoming':
            user = message['sender_username']
            message['sender'] = names.get(user, user) if group else '对方'
    messages.sort(key=lambda m: (m['timestamp'], m['sort_seq'], m['source_db'], m['local_id']))
    duplicates = sum(n - 1 for n in collections.Counter(m['server_id'] for m in messages if m['server_id'] not in ('0', 'None', '')).values() if n > 1)
    total = sum(item['total_rows'] for item in coverage)
    report = {'message_count': len(messages), 'source_row_count': total, 'selected_row_count': sum(c['selected_rows'] for c in coverage),
        'excluded_by_time': total - len(messages), 'earliest': messages[0]['time'] if messages else None,
        'latest': messages[-1]['time'] if messages else None, 'type_counts': dict(collections.Counter(m['type'] for m in messages)),
        'unknown_sender_count': sum(m['direction'] == 'unknown' for m in messages),
        'unparsed_binary_count': sum(m['decoding'] == 'unparsed_binary' for m in messages),
        'duplicate_server_ids_preserved': duplicates, 'shards': coverage,
        'conversation_kind': 'group' if group else 'direct', 'group_display_names_source': 'contact_table_not_group_nicknames' if group else None}
    return messages, report
