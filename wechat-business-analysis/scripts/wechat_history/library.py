"""Private, offline index of explicitly supplied, verified chat bundles.

This module has no live WeChat adapter. Every citation is a source hash and a
zero-based row in one immutable imported snapshot, not a search-result offset.
"""

from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata

from .bundle import verify_bundle
from .records import HistoryError
from .storage import checked_path, output_path, private_directory, relative_file, require_private, run_lock


_DB_NAME = 'library.sqlite3'
_APPLICATION_ID = 0x57484C42  # WHLB; never accept an unrelated SQLite database.
_SCHEMA_VERSION = 2
_MAX_CHAT_BYTES = 128 * 1024 * 1024
_MAX_BODY_BYTES = 128 * 1024
_MAX_QUERY = 128
_MAX_OFFSET = 10000
_MAX_SOURCES = 1000
_MAX_ROWS = 2_000_000
_SEARCH_SNIPPET = 240
_CONTEXT_BODY = 4000
_REF = re.compile(r'([0-9a-f]{64}):([0-9]{1,6})\Z')


def _account_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or '\x00' in value:
        raise HistoryError('invalid_library_account_id')
    return value


def _db_path(directory, *, existing=True):
    root = output_path(directory)
    if existing:
        require_private(root)
    db = checked_path(root / _DB_NAME, must_exist=existing)
    if existing:
        if not db.is_file() or db.stat().st_nlink != 1:
            raise HistoryError('unsafe_library_database_file')
        if os.name == 'nt':
            require_private(db)
        elif db.stat().st_mode & 0o077:
            raise HistoryError('library_database_permissions_not_private')
        # DELETE journaling is used. A sidecar could be a redirected path, or
        # require recovery; neither should occur during a read-only command.
        for suffix in ('-journal', '-wal', '-shm'):
            sidecar = db.with_name(db.name + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                raise HistoryError('unexpected_library_sidecar')
    return root, db


def _connect(db, *, readonly):
    uri = db.as_uri() + ('?mode=ro' if readonly else '?mode=rw')
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA foreign_keys=ON')
        if readonly:
            conn.execute('PRAGMA query_only=ON')
        if (conn.execute('PRAGMA application_id').fetchone()[0] != _APPLICATION_ID or
                conn.execute('PRAGMA user_version').fetchone()[0] != _SCHEMA_VERSION):
            raise HistoryError('not_a_wechat_history_library')
        objects = conn.execute("SELECT type,name FROM sqlite_master WHERE type IN ('table','view','trigger')").fetchall()
        if any(row['type'] in ('view', 'trigger') for row in objects):
            raise HistoryError('library_schema_invalid')
        required = {'library_meta', 'contact', 'source', 'message', 'version'}
        if not required <= {row['name'] for row in objects if row['type'] == 'table'}:
            raise HistoryError('library_schema_invalid')
        meta = conn.execute('SELECT account_id,search_engine FROM library_meta WHERE id=1').fetchone()
        if not meta or meta['search_engine'] not in ('fts5_trigram', 'indexed_scan'):
            raise HistoryError('library_schema_invalid')
        return conn
    except (sqlite3.Error, HistoryError) as error:
        if 'conn' in locals():
            conn.close()
        if isinstance(error, HistoryError):
            raise
        raise HistoryError('library_corrupt_or_unavailable') from None


def _utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def init_library(directory, account_id):
    """Create one new private directory and bind it to one explicit owner ID."""
    account_id = _account_id(account_id)
    root = output_path(directory)
    private_directory(root)  # exist_ok=False is intentional.
    db = checked_path(root / _DB_NAME)
    try:
        conn = sqlite3.connect(db)
        if os.name != 'nt':
            db.chmod(0o600)
        conn.execute('PRAGMA trusted_schema=OFF')
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute(f'PRAGMA application_id={_APPLICATION_ID}')
        conn.execute(f'PRAGMA user_version={_SCHEMA_VERSION}')
        conn.executescript('''
            CREATE TABLE library_meta (
                id INTEGER PRIMARY KEY CHECK(id=1),
                account_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                search_engine TEXT NOT NULL
            );
            CREATE TABLE contact (
                username TEXT PRIMARY KEY,
                nick_name TEXT NOT NULL,
                remark TEXT NOT NULL
            );
            CREATE TABLE source (
                source_id TEXT PRIMARY KEY,
                source_dir TEXT NOT NULL,
                conversation TEXT NOT NULL REFERENCES contact(username),
                chat_sha256 TEXT NOT NULL,
                imported_at TEXT NOT NULL,
                snapshot_time TEXT,
                state TEXT NOT NULL,
                owner_verification TEXT NOT NULL,
                message_count INTEGER NOT NULL,
                source_row_count INTEGER,
                selected_row_count INTEGER,
                since_inclusive INTEGER,
                until_exclusive INTEGER,
                earliest TEXT,
                latest TEXT
            );
            CREATE INDEX source_conversation ON source(conversation,imported_at);
            CREATE TABLE message (
                id INTEGER PRIMARY KEY,
                source_id TEXT NOT NULL REFERENCES source(source_id),
                row_index INTEGER NOT NULL,
                conversation TEXT NOT NULL,
                stable_id TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                timestamp INTEGER,
                time_text TEXT NOT NULL,
                sender TEXT NOT NULL,
                message_type TEXT NOT NULL,
                content TEXT NOT NULL,
                UNIQUE(source_id,row_index)
            );
            CREATE INDEX message_context ON message(source_id,row_index);
            CREATE TABLE version (
                id INTEGER PRIMARY KEY,
                conversation TEXT NOT NULL,
                stable_id TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL,
                content TEXT NOT NULL,
                search_content TEXT NOT NULL,
                representative_id INTEGER NOT NULL REFERENCES message(id),
                UNIQUE(conversation,stable_id,payload_sha256)
            );
            CREATE INDEX version_representative ON version(representative_id);
        ''')
        engine = 'indexed_scan'
        try:
            conn.execute("CREATE VIRTUAL TABLE version_fts USING fts5(search_content, content='version', content_rowid='id', tokenize='trigram')")
            engine = 'fts5_trigram'
        except sqlite3.OperationalError as error:
            if not any(token in str(error).lower() for token in ('no such tokenizer', 'no such module', 'unknown tokenizer')):
                raise
        now = _utc_now()
        conn.execute('INSERT INTO library_meta VALUES(1,?,?,?,?)', (account_id, now, now, engine))
        conn.commit()
        conn.close()
        require_private(db)
        return {'state': 'created', 'account_id': account_id, 'engine': engine}
    except sqlite3.Error:
        if 'conn' in locals():
            conn.close()
        raise HistoryError('library_initialization_failed') from None


@contextmanager
def open_library(directory):
    """Expose a read-only Row connection, including the contact table."""
    _, db = _db_path(directory)
    conn = _connect(db, readonly=True)
    try:
        conn.execute('BEGIN')  # Anchor later SELECTs to one SQLite read snapshot.
        yield conn
    finally:
        conn.close()


def _read_exact(path, limit):
    path = checked_path(path, must_exist=True)
    if not path.is_file():
        raise HistoryError('invalid_bundle_file')
    with path.open('rb') as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise HistoryError('bundle_size_limit_narrow_time_range')
    return raw


def _verified_input(bundle_dir):
    root = checked_path(bundle_dir, must_exist=True)
    if not root.is_dir():
        raise HistoryError('invalid_bundle_directory')
    require_private(root)
    for name in ('verification.json', 'chat.json'):
        if relative_file(root, name).stat().st_nlink != 1:
            raise HistoryError('unsafe_bundle_hardlink')
    before = _read_exact(root / 'verification.json', 1024 * 1024)
    verify_bundle(root)
    after = _read_exact(root / 'verification.json', 1024 * 1024)
    if before != after:
        raise HistoryError('source_mutated_during_import')
    try:
        report = json.loads(after)
        for name in report['artifacts']:
            if relative_file(root, name.replace('\\', '/')).stat().st_nlink != 1:
                raise HistoryError('unsafe_bundle_hardlink')
        expected = report['artifacts']['chat.json']
        chat = _read_exact(root / 'chat.json', _MAX_CHAT_BYTES)
        if len(chat) != expected['bytes'] or hashlib.sha256(chat).hexdigest() != expected['sha256']:
            raise HistoryError('source_mutated_during_import')
        if _read_exact(root / 'verification.json', 1024 * 1024) != before:
            raise HistoryError('source_mutated_during_import')
        payload = json.loads(chat)
        contact = payload['contact']
        messages = payload['messages']
        if (not isinstance(contact, dict) or not isinstance(messages, list) or
                len(messages) > 200000):
            raise HistoryError('invalid_bundle_schema')
        username = contact.get('username')
        if not isinstance(username, str) or not username or len(username) > 256 or '\x00' in username:
            raise HistoryError('invalid_contact_identifier')
        for field in ('nick_name', 'remark'):
            if not isinstance(contact.get(field, ''), str):
                raise HistoryError('invalid_bundle_schema')
        payload_report = payload.get('verification', {})
        if not isinstance(payload_report, dict):
            raise HistoryError('invalid_bundle_schema')
        report_owner = report.get('owner_username')
        payload_owner = payload_report.get('owner_username')
        if report_owner is not None and payload_owner is not None and report_owner != payload_owner:
            raise HistoryError('bundle_owner_mismatch')
        owner = report_owner if report_owner is not None else payload_owner
        if owner is not None and (not isinstance(owner, str) or not owner):
            raise HistoryError('invalid_bundle_owner')
        source_id = hashlib.sha256(b'wechat-history-source-v1\0' + username.encode('utf-8') + b'\0' + chat).hexdigest()
        return root, report, contact, messages, owner, source_id, hashlib.sha256(chat).hexdigest()
    except (KeyError, TypeError, ValueError, UnicodeError):
        raise HistoryError('invalid_bundle_schema') from None


def _timestamp(item):
    value = item.get('timestamp')
    if isinstance(value, int) and not isinstance(value, bool) and -(2**63) < value < 2**63:
        return value
    try:
        parsed = dt.datetime.fromisoformat(item['time'].replace('Z', '+00:00'))
        if parsed.tzinfo is not None:
            return int(parsed.timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    return None  # Never guess the timezone of an unqualified/unknown time.


def _aware_datetime(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _normalized(value):
    return unicodedata.normalize('NFKC', value).casefold()


def _epoch_iso(value):
    try:
        return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _message_values(item, index, source_id, username):
    if not isinstance(item, dict) or any(not isinstance(item.get(k), str) for k in ('content', 'time', 'sender', 'type')):
        raise HistoryError('invalid_message_schema')
    content = item['content']
    if len(content.encode('utf-8')) > _MAX_BODY_BYTES:
        raise HistoryError('message_body_limit_narrow_source')
    stable = item.get('id')
    if stable is None or stable == '':
        stable = f'position:{source_id}:{index}'
    elif not isinstance(stable, (str, int)) or isinstance(stable, bool) or len(str(stable)) > 256:
        raise HistoryError('invalid_message_id')
    else:
        stable = 'id:' + str(stable)
    stamp = _timestamp(item)
    fields = (item['time'], stamp, item['sender'], item['type'], content)
    digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    return (source_id, index, username, stable, digest, stamp, item['time'], item['sender'], item['type'], content)


def _report_int(report, key):
    value = report.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _insert_one(conn, values, engine):
    cursor = conn.execute('''INSERT INTO message
        (source_id,row_index,conversation,stable_id,payload_sha256,timestamp,time_text,sender,message_type,content)
        VALUES(?,?,?,?,?,?,?,?,?,?)''', values)
    message_id = cursor.lastrowid
    _, _, username, stable, digest, _, _, _, _, content = values
    present = conn.execute('SELECT id FROM version WHERE conversation=? AND stable_id=? AND payload_sha256=?',
                           (username, stable, digest)).fetchone()
    if present:
        # Search cites the freshest imported source. All old source rows remain
        # available for exact-context reads through their original refs.
        conn.execute('UPDATE version SET representative_id=? WHERE id=?', (message_id, present['id']))
    else:
        version_id = conn.execute('''INSERT INTO version
            (conversation,stable_id,payload_sha256,content,search_content,representative_id)
            VALUES(?,?,?,?,?,?)''', (username, stable, digest, content, _normalized(content), message_id)).lastrowid
        if engine == 'fts5_trigram':
            conn.execute('INSERT INTO version_fts(rowid,search_content) VALUES(?,?)', (version_id, _normalized(content)))


def import_bundle(directory, bundle_dir, account_id):
    """Verify one explicit bundle and atomically add or reuse its snapshot."""
    account_id = _account_id(account_id)
    root, db = _db_path(directory)
    source_path = checked_path(bundle_dir, must_exist=True)
    if source_path == root or source_path.is_relative_to(root) or root.is_relative_to(source_path):
        raise HistoryError('source_library_overlap_refused')
    source_dir, report, contact, messages, owner, source_id, chat_sha = _verified_input(bundle_dir)
    if owner is not None and owner != account_id:
        raise HistoryError('bundle_owner_account_mismatch')
    username = contact['username']
    with run_lock(root):
        # Recheck after waiting for a competing writer. The lock is not used by
        # read-only commands, which rely on SQLite's transaction snapshot.
        _, db = _db_path(root)
        conn = _connect(db, readonly=False)
        try:
            conn.execute('BEGIN IMMEDIATE')
            meta = conn.execute('SELECT account_id,search_engine FROM library_meta WHERE id=1').fetchone()
            if meta['account_id'] != account_id:
                raise HistoryError('library_account_mismatch')
            if conn.execute('SELECT 1 FROM source WHERE source_id=?', (source_id,)).fetchone():
                conn.rollback()
                return {'state': 'reused', 'source_id': source_id, 'message_count': len(messages),
                        'owner_verification': 'matched' if owner is not None else 'declared_only'}
            if (conn.execute('SELECT COUNT(*) FROM source').fetchone()[0] >= _MAX_SOURCES or
                    conn.execute('SELECT COUNT(*) FROM message').fetchone()[0] + len(messages) > _MAX_ROWS):
                raise HistoryError('library_capacity_limit')
            now = _utc_now()
            conn.execute('''INSERT INTO contact(username,nick_name,remark) VALUES(?,?,?)
                ON CONFLICT(username) DO UPDATE SET nick_name=excluded.nick_name,remark=excluded.remark''',
                (username, contact.get('nick_name', ''), contact.get('remark', '')))
            state = report.get('state') if report.get('state') in ('completed', 'partial') else 'unknown'
            snapshot = report.get('snapshot_time')
            snapshot = snapshot if _aware_datetime(snapshot) is not None else None
            conn.execute('''INSERT INTO source
                (source_id,source_dir,conversation,chat_sha256,imported_at,snapshot_time,state,
                 owner_verification,message_count,source_row_count,selected_row_count,
                 since_inclusive,until_exclusive,earliest,latest)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (source_id, str(source_dir), username, chat_sha, now, snapshot,
                 state, 'matched' if owner is not None else 'declared_only', len(messages),
                 _report_int(report, 'source_row_count'), _report_int(report, 'selected_row_count'),
                 _report_int(report, 'since_inclusive'), _report_int(report, 'until_exclusive'),
                 report.get('earliest') if isinstance(report.get('earliest'), str) else None,
                 report.get('latest') if isinstance(report.get('latest'), str) else None))
            first_time = last_time = None
            for index, item in enumerate(messages):
                values = _message_values(item, index, source_id, username)
                _insert_one(conn, values, meta['search_engine'])
                stamp = values[5]
                if stamp is not None:
                    first_time = stamp if first_time is None else min(first_time, stamp)
                    last_time = stamp if last_time is None else max(last_time, stamp)
            if not isinstance(report.get('earliest'), str) or not isinstance(report.get('latest'), str):
                conn.execute('''UPDATE source SET earliest=COALESCE(earliest,?),latest=COALESCE(latest,?)
                    WHERE source_id=?''', (_epoch_iso(first_time) if first_time is not None else None,
                                           _epoch_iso(last_time) if last_time is not None else None, source_id))
            conn.execute('UPDATE library_meta SET updated_at=? WHERE id=1', (now,))
            conn.commit()
            return {'state': 'added', 'source_id': source_id, 'message_count': len(messages),
                    'owner_verification': 'matched' if owner is not None else 'declared_only'}
        except (sqlite3.Error, HistoryError) as error:
            conn.rollback()
            if isinstance(error, HistoryError):
                raise
            raise HistoryError('library_import_failed') from None
        finally:
            conn.close()


def _bounded_text(content, cap, *, needle=None):
    start = 0
    if needle:
        normalized = _normalized(content)
        position = normalized.find(needle)
        if position >= 0:
            # Map a normalized match back to a nearby original-codepoint
            # position. NFKC may expand ligatures or fold full-width glyphs.
            original_position = 0
            mapped = 0
            for character in content:
                if mapped + len(_normalized(character)) > position:
                    break
                mapped += len(_normalized(character))
                original_position += 1
            start = max(0, original_position - 60)
    end = min(len(content), start + cap)
    return content[start:end], start > 0 or end < len(content)


def _row_item(row, *, context=False, needle=None):
    content, truncated = _bounded_text(row['content'], _CONTEXT_BODY if context else _SEARCH_SNIPPET, needle=needle)
    result = {'ref': f"{row['source_id']}:{row['row_index']}", 'source_id': row['source_id'],
              'source_dir': row['source_dir'], 'row_index': row['row_index'],
              'conversation': row['conversation'], 'time': row['time_text'],
              'timestamp': row['timestamp'], 'sender': row['sender'], 'type': row['message_type'],
              'truncated': truncated, 'snapshot_time': row['snapshot_time'],
              'imported_at': row['imported_at'], 'source_state': row['state'],
              'owner_verification': row['owner_verification']}
    result['content' if context else 'snippet'] = content
    return result


def _query_deadline(conn):
    deadline = time.monotonic() + 3
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)


def _read_error(error):
    if 'interrupted' in str(error).lower():
        raise HistoryError('library_query_time_limit') from None
    raise HistoryError('library_corrupt_or_unavailable') from None


def search_messages(directory, query, *, conversation=None, since=None, until=None,
                    sender=None, message_type=None, limit=20, offset=0):
    if not isinstance(query, str) or not query or len(query) > _MAX_QUERY or '\x00' in query:
        raise HistoryError('invalid_search_query')
    normalized_query = _normalized(query)
    if not normalized_query or len(normalized_query) > 256:
        raise HistoryError('invalid_search_query')
    if (not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100 or
            not isinstance(offset, int) or isinstance(offset, bool) or not 0 <= offset <= _MAX_OFFSET):
        raise HistoryError('invalid_search_page')
    if (since is not None and (not isinstance(since, int) or isinstance(since, bool)) or
            until is not None and (not isinstance(until, int) or isinstance(until, bool)) or
            since is not None and until is not None and since >= until):
        raise HistoryError('invalid_time_range')
    for value in (conversation, sender, message_type):
        if value is not None and (not isinstance(value, str) or not value or len(value) > 256 or '\x00' in value):
            raise HistoryError('invalid_search_filter')
    with open_library(directory) as conn:
        _query_deadline(conn)
        try:
            meta = conn.execute('SELECT updated_at,search_engine FROM library_meta WHERE id=1').fetchone()
            use_fts = meta['search_engine'] == 'fts5_trigram' and len(normalized_query) >= 3
            joins = 'JOIN message m ON m.id=v.representative_id JOIN source s ON s.source_id=m.source_id'
            conditions = ['instr(v.search_content,?)>0']
            params = [normalized_query]
            if use_fts:
                joins = 'JOIN version_fts f ON f.rowid=v.id ' + joins
                conditions.append('f.search_content MATCH ?')
                params.append('"' + normalized_query.replace('"', '""') + '"')
            if conversation is not None:
                conditions.append('m.conversation=?')
                params.append(conversation)
            if since is not None:
                conditions.append('m.timestamp>=?')
                params.append(since)
            if until is not None:
                conditions.append('m.timestamp<?')
                params.append(until)
            if sender is not None:
                conditions.append('instr(m.sender,?)>0')
                params.append(sender)
            if message_type is not None:
                conditions.append('m.message_type=?')
                params.append(message_type)
            sql = f'''SELECT m.*,s.source_dir,s.snapshot_time,s.imported_at,s.state,s.owner_verification
                FROM version v {joins} WHERE {' AND '.join(conditions)}
                ORDER BY m.timestamp IS NULL,m.timestamp DESC,m.id DESC LIMIT ? OFFSET ?'''
            rows = conn.execute(sql, (*params, limit + 1, offset)).fetchall()
            found = len(rows) > limit
            return {'items': [_row_item(row, needle=normalized_query) for row in rows[:limit]],
                    'has_more': found, 'next_offset': offset + limit if found else None,
                    'engine': 'fts5_trigram' if use_fts else 'indexed_scan',
                    'match_mode': 'nfkc_casefold_literal',
                    'library_updated_at': meta['updated_at']}
        except sqlite3.Error as error:
            _read_error(error)


def read_context(directory, ref, *, before=3, after=3):
    match = _REF.fullmatch(ref) if isinstance(ref, str) else None
    if not match:
        raise HistoryError('invalid_message_ref')
    if any(not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= 20 for n in (before, after)):
        raise HistoryError('invalid_context_window')
    source_id, index = match.group(1), int(match.group(2))
    with open_library(directory) as conn:
        _query_deadline(conn)
        try:
            base = '''SELECT m.*,s.source_dir,s.snapshot_time,s.imported_at,s.state,s.owner_verification
                FROM message m JOIN source s ON s.source_id=m.source_id'''
            anchor = conn.execute(base + ' WHERE m.source_id=? AND m.row_index=?', (source_id, index)).fetchone()
            if anchor is None:
                raise HistoryError('message_ref_not_found')
            left = conn.execute(base + ' WHERE m.source_id=? AND m.conversation=? AND m.row_index<? ORDER BY m.row_index DESC LIMIT ?',
                                (source_id, anchor['conversation'], index, before)).fetchall()
            right = conn.execute(base + ' WHERE m.source_id=? AND m.conversation=? AND m.row_index>? ORDER BY m.row_index LIMIT ?',
                                 (source_id, anchor['conversation'], index, after)).fetchall()
            return {'ref': ref, 'source_id': source_id, 'source_dir': anchor['source_dir'],
                    'conversation': anchor['conversation'], 'snapshot_time': anchor['snapshot_time'],
                    'imported_at': anchor['imported_at'], 'source_state': anchor['state'],
                    'items': [_row_item(row, context=True) for row in [*reversed(left), anchor, *right]]}
        except sqlite3.Error as error:
            _read_error(error)


def library_status(directory):
    with open_library(directory) as conn:
        _query_deadline(conn)
        try:
            meta = conn.execute('SELECT * FROM library_meta WHERE id=1').fetchone()
            sources = [dict(row) for row in conn.execute('''SELECT source_id,source_dir,conversation,imported_at,
                snapshot_time,state,owner_verification,message_count,source_row_count,selected_row_count,
                since_inclusive,until_exclusive,earliest,latest FROM source ORDER BY imported_at,source_id''')]
            warnings = []
            if any(row['state'] != 'completed' for row in sources):
                warnings.append('partial_or_unknown_source_state')
            if any(row['snapshot_time'] is None for row in sources):
                warnings.append('unknown_snapshot_time')
            snapshots = [(parsed, row['snapshot_time']) for row in sources
                         if (parsed := _aware_datetime(row['snapshot_time'])) is not None]
            if any(row['earliest'] is None or row['latest'] is None for row in sources):
                warnings.append('unknown_message_time_range')
            return {'account_id': meta['account_id'], 'created_at': meta['created_at'],
                    'updated_at': meta['updated_at'], 'engine': meta['search_engine'],
                    'source_count': len(sources), 'message_count': sum(row['message_count'] for row in sources),
                    'unique_message_versions': conn.execute('SELECT COUNT(*) FROM version').fetchone()[0],
                    'latest_snapshot_time': max(snapshots, default=(None, None))[1],
                    'warnings': warnings, 'sources': sources}
        except sqlite3.Error as error:
            _read_error(error)
