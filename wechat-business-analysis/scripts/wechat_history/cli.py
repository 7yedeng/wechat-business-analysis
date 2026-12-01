"""Explicit, local-only CLI. Importing this module does not open WeChat."""
import argparse
import datetime as dt
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import sys
import uuid

from . import VERSION
from .backend import LOCAL_TZ, discover_candidates, open_snapshot, stable_snapshot
from .bundle import canonical_digest, normalize_payload, verify_bundle, write_bundle
from .records import HistoryError, collect_records, norm, resolve_contact, time_bound
from .storage import atomic_json, checked_path, json_read, output_path, private_directory, require_private, run_lock


def emit(stage, **fields):
    print(json.dumps({'stage': stage, **fields}, ensure_ascii=False), flush=True)


def now():
    return dt.datetime.now(LOCAL_TZ).isoformat()


def databases(account):
    storage = checked_path(account / 'db_storage', must_exist=True)
    contact = checked_path(storage / 'contact/contact.db', must_exist=True)
    message_dir = checked_path(storage / 'message', must_exist=True)
    shards = sorted(p for p in message_dir.glob('message_*.db') if re.fullmatch(r'message_\d+\.db', p.name))
    if not shards:
        raise HistoryError('no_supported_message_shards')
    for path in [contact, *shards]:
        checked_path(path, must_exist=True)
        checked_path(Path(str(path) + '-wal'))
    return contact, shards


def doctor(args):
    result = {'tool_version': VERSION, 'platform': platform.system(), 'python': platform.python_version(),
        'pointer_bits': 64 if sys.maxsize > 2**32 else 32, 'live_read_supported_platform': os.name == 'nt',
        'tested_weixin_version': '4.1.13.65', 'live_memory_read_performed': False, 'messages_read': False}
    result['dependencies'] = {n: importlib.metadata.version(n) for n in ('cryptography', 'zstandard', 'psutil', 'Pillow')}
    if args.account:
        account = checked_path(args.account, must_exist=True)
        contact, shards = databases(account)
        result['database_count'] = len(shards) + 1
        result['message_shards'] = [{'file': p.name, 'bytes': p.stat().st_size} for p in shards]
        result['account_layout'] = 'wechat4_db_storage'
    if args.pid is not None:
        import psutil
        process = psutil.Process(args.pid)
        result['selected_process'] = {'pid': args.pid, 'exe': process.exe()}
    emit('doctor', **result)
    return 0


def configuration(args):
    if not args.authorized_local_read:
        raise HistoryError('explicit_local_read_authorization_required')
    account = checked_path(args.account, must_exist=True)
    exe = checked_path(args.exe, must_exist=True)
    if exe.name.casefold() != 'weixin.exe':
        raise HistoryError('unsupported_executable')
    owner = args.owner
    if not owner:
        match = re.fullmatch(r'(wxid_.+)_[0-9a-fA-F]{4}', account.name)
        if not match:
            raise HistoryError('owner_identifier_required')
        owner = match.group(1)
    if not isinstance(owner, str) or not owner.strip() or owner.endswith('@chatroom'):
        raise HistoryError('invalid_owner_identifier')
    selectors = []
    for selector in args.conversation:
        if not norm(selector) or len(selector) > 256:
            raise HistoryError('invalid_conversation_selector')
        if norm(selector) not in {norm(s) for s in selectors}:
            selectors.append(selector)
    if len(selectors) > 50:
        raise HistoryError('batch_limit_50_explicit_conversations')
    since, until = time_bound(args.since), time_bound(args.until)
    if since is not None and until is not None and since >= until:
        raise HistoryError('invalid_time_range')
    if not 1 <= args.max_messages <= 200000:
        raise HistoryError('invalid_message_limit')
    # Retrieval additions do not change the v0.1 export/resume contract.
    return {'version': '0.1.0', 'account': str(account), 'exe': str(exe), 'owner': owner,
        'selectors': selectors, 'since': since, 'until': until, 'media': args.media,
        'max_messages': args.max_messages}


def signature(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def checkpoint(root, config, *, resume):
    root = output_path(root, account=Path(config['account']))
    if resume:
        require_private(root)
        manifest = json_read(root / 'manifest.json')
        if manifest.get('signature') != signature(config) or manifest.get('config') != config:
            raise HistoryError('resume_configuration_mismatch')
        # Completed work is only reused if its actual artifacts still verify.
        allowed = {item_key(selector): selector for selector in config['selectors']}
        for key, item in manifest.get('items', {}).items():
            if key not in allowed or item.get('selector') != allowed[key]:
                raise HistoryError('checkpoint_scope_mismatch')
            if item['state'] in ('completed', 'partial'):
                if not item.get('contact_username'):
                    raise HistoryError('checkpoint_identity_missing_use_new_run')
                directory = checked_path(root / item['output'], must_exist=True)
                if not directory.is_relative_to(root):
                    raise HistoryError('unsafe_checkpoint_path')
                verify_bundle(directory, expected_username=item['contact_username'])
    else:
        private_directory(root)
        manifest = {'schema_version': '1', 'created_at': now(), 'signature': signature(config),
            'config': config, 'state': 'pending', 'items': {},
            'resume_semantics': 'reuse_verified_completed_snapshots_not_refresh',
            'ui_actions': False, 'network_upload': False, 'keys_saved': False}
        atomic_json(root / 'manifest.json', manifest)
    return root, manifest


def item_key(selector):
    return hashlib.sha256(norm(selector).encode()).hexdigest()[:20]


def save_manifest(root, manifest):
    manifest['updated_at'] = now()
    atomic_json(root / 'manifest.json', manifest)


def error_code(error):
    if isinstance(error, HistoryError):
        return error.code
    if isinstance(error, TimeoutError):
        return 'bounded_operation_timeout'
    if isinstance(error, PermissionError):
        return 'permission_denied_no_escalation'
    if isinstance(error, FileNotFoundError):
        return 'required_file_missing'
    if isinstance(error, FileExistsError):
        return 'output_already_exists_use_new_run_or_resume'
    # Never echo raw exceptions, SQL parameters, memory, keys, or message bodies.
    return {'RuntimeError': 'source_validation_or_format_failed', 'ValueError': 'invalid_data_or_arguments',
            'OperationalError': 'unsupported_database_schema', 'NoSuchProcess': 'selected_process_not_running'}.get(type(error).__name__, 'operation_failed')


def export_live(args):
    config = configuration(args)
    root, manifest = checkpoint(args.output, config, resume=args.resume)
    with run_lock(root):
        todo = [s for s in config['selectors'] if manifest['items'].get(item_key(s), {}).get('state') not in ('completed', 'partial')]
        if not todo:
            emit('resume_reused_verified_snapshots', conversation_count=len(manifest['items']), refreshed=False)
            return 2 if any(i['state'] == 'partial' for i in manifest['items'].values()) else 0
        manifest['state'] = 'running'
        save_manifest(root, manifest)
        connections, candidates, snapshot = {}, set(), {}
        try:
            if os.name != 'nt':
                raise HistoryError('live_read_requires_windows')
            account = Path(config['account'])
            contact_path, shards = databases(account)
            emit('authorized_read_start', conversation_count=len(todo), media=config['media'])
            candidates = discover_candidates(args.pid, config['exe'])
            emit('key_material_ready', persisted=False)
            snapshot = stable_snapshot([contact_path, *shards])
            snapshot_time = now()
            reports = []
            for path in [contact_path, *shards]:
                conn, report = open_snapshot(path, snapshot, candidates)
                connections[path.name] = conn
                reports.append(report)
                emit('database_verified', database=path.name)
            candidates.clear()
            snapshot.clear()
            contact_conn = connections[contact_path.name]
            shard_connections = [(path.name, connections[path.name]) for path in shards]
            for index, selector in enumerate(todo, 1):
                key = item_key(selector)
                old = manifest['items'].get(key, {})
                history = old.get('attempts', [])
                item = {'state': 'running', 'selector': selector, 'attempts': history}
                if old.get('contact_username'):
                    item['contact_username'] = old['contact_username']
                manifest['items'][key] = item
                save_manifest(root, manifest)
                try:
                    bound = item.get('contact_username')
                    contact = resolve_contact(contact_conn, bound or selector, username_only=bool(bound))
                    # Bind before reading messages, so output failures and later
                    # nickname changes cannot silently move the retry to a new person.
                    item['contact_username'] = contact['username']
                    save_manifest(root, manifest)
                    messages, report = collect_records(contact_conn, shard_connections, contact, config['owner'],
                        since=config['since'], until=config['until'], limit=config['max_messages'])
                    folder = 'conversation-' + key + '-' + uuid.uuid4().hex[:8]
                    staging = root / ('.pending-' + folder)
                    staging.mkdir(exist_ok=False)
                    if config['media'] == 'images':
                        from .media import collect_media
                        try:
                            media_report = collect_media(account, contact['username'], messages, pid=args.pid,
                                expected_exe=config['exe'], output_dir=staging)
                        except Exception:
                            # The already verified message snapshot remains usable even
                            # if a future media adapter encounters an unhandled format.
                            media_report = {'state': 'partial', 'files_count': 0, 'reason_codes': ['media_adapter_failed']}
                            for message in messages:
                                message.pop('exported_media', None)
                                if message.get('attachment_status'):
                                    message['attachment_status'] = '附件处理失败；已保留消息记录'
                    else:
                        media_report = {'state': 'not_requested', 'files_count': 0}
                    report.update({'snapshot_time': snapshot_time, 'databases': reports,
                        'owner_username': config['owner'],
                        'since_inclusive': config['since'], 'until_exclusive': config['until'],
                        'keys_saved': False, 'full_plaintext_databases_saved': False, 'ui_actions': False,
                        'network_upload': False, 'phone_only_history_verified': False, 'media': media_report,
                        'snapshot_consistency': 'two_identical_reads_not_cross_database_transaction'})
                    partial = bool(report['unknown_sender_count'] or report['unparsed_binary_count'] or
                        not any(s['table_present'] for s in report['shards']) or media_report.get('state') == 'partial')
                    report['state'] = 'partial' if partial else 'completed'
                    write_bundle(staging, {'contact': contact, 'messages': messages, 'verification': report})
                    verify_bundle(staging)
                    destination = root / folder
                    staging.rename(destination)
                    item.update({'state': report['state'], 'output': folder, 'message_count': len(messages), 'snapshot_time': snapshot_time})
                    item['attempts'].append({'state': report['state'], 'at': now()})
                    emit('conversation_exported', item=index, message_count=len(messages), state=item['state'])
                except Exception as error:
                    code = error_code(error)
                    item.update({'state': 'failed', 'error_code': code})
                    item['attempts'].append({'state': 'failed', 'at': now(), 'error_code': code})
                    emit('conversation_failed', item=index, code=code)
                save_manifest(root, manifest)
            states = [item['state'] for item in manifest['items'].values()]
            manifest['state'] = 'failed' if states and all(s == 'failed' for s in states) else 'partial' if any(s != 'completed' for s in states) else 'completed'
            manifest.pop('error_code', None)
            save_manifest(root, manifest)
            emit('run_finished', state=manifest['state'], output=str(root), conversation_count=len(states))
            return 1 if manifest['state'] == 'failed' else 2 if manifest['state'] == 'partial' else 0
        except Exception as error:
            manifest['state'] = 'failed'
            manifest['error_code'] = error_code(error)
            save_manifest(root, manifest)
            raise
        finally:
            candidates.clear()
            snapshot.clear()
            for connection in connections.values():
                connection.close()


def render(args):
    source = checked_path(args.input, must_exist=True)
    # Re-render existing data without invoking the process/database adapters.
    original = json_read(source)
    input_digest = canonical_digest(original)
    data = normalize_payload(original, strip_media=True)
    out = output_path(args.output)
    private_directory(out)
    data['verification'].update({'offline_render': True, 'input_payload_sha256': input_digest,
        'media': {'state': 'not_copied_offline_render'}, 'is_intermediate': False})
    write_bundle(out, data)
    result = verify_bundle(out)
    emit('offline_render_complete', output=str(out), **result)
    return 0


def find_contacts(args):
    from .contacts import search_contacts
    if (not norm(args.query) or len(args.query) > 128 or
            not 1 <= args.limit <= 50 or not 0 <= args.offset <= 1000):
        raise HistoryError('invalid_contact_search_arguments')
    filters = {'limit': args.limit, 'offset': args.offset,
               'kind': args.kind, 'fuzzy': args.fuzzy}
    if args.library:
        if args.pid is not None or args.exe or args.authorized_contact_read:
            raise HistoryError('offline_contacts_reject_live_arguments')
        from .library import open_library
        with open_library(args.library) as connection:
            result = search_contacts(connection, args.query, **filters)
        emit('contact_search', source='local_library', messages_read=False, result=result)
        return 0
    if not args.authorized_contact_read:
        raise HistoryError('explicit_contact_read_authorization_required')
    if args.pid is None or not args.exe:
        raise HistoryError('contact_search_requires_pid_and_exe')
    if os.name != 'nt':
        raise HistoryError('live_read_requires_windows')
    account = checked_path(args.account, must_exist=True)
    executable = checked_path(args.exe, must_exist=True)
    if executable.name.casefold() != 'weixin.exe':
        raise HistoryError('unsupported_executable')
    # Discovery is contacts-only: do not call databases() or open message shards.
    contact_path = checked_path(account / 'db_storage/contact/contact.db', must_exist=True)
    checked_path(Path(str(contact_path) + '-wal'))
    candidates, snapshot, connection = set(), {}, None
    try:
        candidates = discover_candidates(args.pid, str(executable))
        snapshot = stable_snapshot([contact_path])
        connection, _report = open_snapshot(contact_path, snapshot, candidates)
        candidates.clear()
        snapshot.clear()
        result = search_contacts(connection, args.query, **filters)
        emit('contact_search', source='live_contact_database', messages_read=False,
             captured_at=now(), result=result)
        return 0
    finally:
        candidates.clear()
        snapshot.clear()
        if connection is not None:
            connection.close()


def index_bundles(args):
    from .library import import_bundle, init_library
    if not 1 <= len(args.input) <= 50:
        raise HistoryError('index_batch_limit_50_explicit_bundles')
    library_path = output_path(args.library)
    # Do not create even an empty index inside an immutable source export.
    for source in args.input:
        source_path = checked_path(source)
        if library_path.is_relative_to(source_path) or source_path.is_relative_to(library_path):
            raise HistoryError('library_source_overlap')
    if not library_path.exists():
        init_library(library_path, args.account_id)
    results = []
    for position, source in enumerate(args.input, 1):
        try:
            result = import_bundle(library_path, source, args.account_id)
            results.append({'item': position, 'state': 'completed', 'result': result})
        except Exception as error:
            results.append({'item': position, 'state': 'failed', 'code': error_code(error)})
    failed = sum(item['state'] == 'failed' for item in results)
    state = 'failed' if failed == len(results) else 'partial' if failed else 'completed'
    emit('index_finished', state=state, library=str(library_path), results=results,
         live_read_performed=False)
    return 1 if state == 'failed' else 2 if state == 'partial' else 0


def search_index(args):
    from .library import search_messages
    since, until = time_bound(args.since), time_bound(args.until)
    if since is not None and until is not None and since >= until:
        raise HistoryError('invalid_time_range')
    result = search_messages(args.library, args.query, conversation=args.conversation,
        since=since, until=until, sender=args.sender, message_type=args.message_type,
        limit=args.limit, offset=args.offset)
    emit('message_search', live_read_performed=False, result=result)
    return 0


def read_index_context(args):
    from .library import read_context
    result = read_context(args.library, args.ref, before=args.before, after=args.after)
    emit('message_context', live_read_performed=False, result=result)
    return 0


def index_status(args):
    from .library import library_status
    if not 1 <= args.limit <= 100 or not 0 <= args.offset <= 1000:
        raise HistoryError('invalid_status_page')
    result = library_status(args.library)
    sources = result['sources']
    result['sources'] = sources[args.offset:args.offset + args.limit]
    result['has_more'] = len(sources) > args.offset + args.limit
    result['next_offset'] = args.offset + args.limit if result['has_more'] else None
    emit('library_status', live_read_performed=False, result=result)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description='本机微信指定会话只读导出与本地检索；不操作界面，不上传。')
    parser.add_argument('--version', action='version', version=VERSION)
    commands = parser.add_subparsers(dest='command', required=True)
    diagnostic = commands.add_parser('doctor', help='仅检查依赖、目录结构、显式PID；不读取聊天')
    diagnostic.add_argument('--account')
    diagnostic.add_argument('--pid', type=int)
    export = commands.add_parser('export', help='仅导出显式选择的联系人/群聊')
    export.add_argument('--account', required=True)
    export.add_argument('--pid', type=int, required=True)
    export.add_argument('--exe', required=True, help='所选微信进程的完整exe路径')
    export.add_argument('--owner', help='本人的数据库username；无法从账号目录可靠推导时必填')
    export.add_argument('--conversation', action='append', required=True, help='精确username、备注或昵称；可重复')
    export.add_argument('--since', help='包含该时间，缺省不限；无时区按UTC+8')
    export.add_argument('--until', help='不包含该时间，缺省不限；要包含某天用下一天00:00')
    export.add_argument('--media', choices=('none', 'images'), default='none')
    export.add_argument('--max-messages', type=int, default=200000)
    export.add_argument('--output', required=True, help='新的私密本地run目录；不在Git/同步/微信目录内')
    export.add_argument('--resume', action='store_true', help='仅续做失败/未完成会话；不会刷新已完成会话')
    export.add_argument('--authorized-local-read', action='store_true', help='确认用户已授权所选账号、会话、只读进程及DB读取')
    verification = commands.add_parser('verify', help='离线核对导出文件及消息条数')
    verification.add_argument('--input', required=True, help='包含verification.json的会话导出目录')
    renderer = commands.add_parser('render', help='仅从兼容chat.json重新生成阅读版；不复制任意附件路径')
    renderer.add_argument('--input', required=True)
    renderer.add_argument('--output', required=True)
    contacts = commands.add_parser('contacts', help='模糊查找联系人候选；不自动读取候选聊天')
    contact_source = contacts.add_mutually_exclusive_group(required=True)
    contact_source.add_argument('--library', help='仅搜索已导入索引中的会话资料')
    contact_source.add_argument('--account', help='经授权实时查询本人contact.db；不读取消息库')
    contacts.add_argument('--pid', type=int)
    contacts.add_argument('--exe')
    contacts.add_argument('--authorized-contact-read', action='store_true')
    contacts.add_argument('--query', required=True)
    contacts.add_argument('--kind', choices=('all', 'person', 'group'), default='all')
    contacts.add_argument('--fuzzy', action='store_true', help='额外启用近似拼写候选；不是拼音或语义搜索')
    contacts.add_argument('--limit', type=int, default=20)
    contacts.add_argument('--offset', type=int, default=0)
    index = commands.add_parser('index', help='离线校验并索引显式导出目录；可重复导入新快照')
    index.add_argument('--library', required=True)
    index.add_argument('--account-id', required=True, help='该库所属微信账号唯一标识；不是联系人的标识')
    index.add_argument('--input', action='append', required=True, help='会话导出目录，可重复；不递归导入')
    search = commands.add_parser('search', help='离线搜索索引内消息的字面关键词，返回有限片段')
    search.add_argument('--library', required=True)
    search.add_argument('--query', required=True)
    search.add_argument('--conversation', help='精确会话username，从contacts候选中确认')
    search.add_argument('--since')
    search.add_argument('--until')
    search.add_argument('--sender')
    search.add_argument('--message-type')
    search.add_argument('--limit', type=int, default=20)
    search.add_argument('--offset', type=int, default=0)
    context = commands.add_parser('context', help='读取命中引用所属同一会话快照的上下文')
    context.add_argument('--library', required=True)
    context.add_argument('--ref', required=True)
    context.add_argument('--before', type=int, default=3)
    context.add_argument('--after', type=int, default=3)
    status = commands.add_parser('status', help='查询本地索引覆盖范围、来源及更新时间，不返回正文')
    status.add_argument('--library', required=True)
    status.add_argument('--limit', type=int, default=20)
    status.add_argument('--offset', type=int, default=0)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.command == 'doctor':
            return doctor(args)
        if args.command == 'export':
            return export_live(args)
        if args.command == 'render':
            return render(args)
        handlers = {'contacts': find_contacts, 'index': index_bundles,
                    'search': search_index, 'context': read_index_context, 'status': index_status}
        if args.command in handlers:
            return handlers[args.command](args)
        emit('verification', **verify_bundle(checked_path(args.input, must_exist=True)))
        return 0
    except KeyboardInterrupt:
        emit('interrupted', code='user_interrupted_resume_requires_same_parameters')
        return 130
    except Exception as error:
        emit('failed', code=error_code(error))
        return 1
