"""Offline, escaped presentation and verifiable immutable message bundles."""
import collections
import copy
import hashlib
import html
import json
from pathlib import Path
import re

from . import VERSION
from .records import HistoryError, safe_content
from .storage import atomic_json, atomic_text, digest_file, json_read, relative_file


def canonical_digest(records):
    return hashlib.sha256(json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def markdown_label(text):
    text = html.escape(str(text).replace('\n', ' '), quote=False)
    return re.sub(r'([\\`*_{}\[\]()#+.!|>~\-])', r'\\\1', text)


def normalize_payload(payload, *, strip_media=False):
    data = copy.deepcopy(payload)
    if not isinstance(data, dict) or not isinstance(data.get('contact'), dict) or not isinstance(data.get('messages'), list):
        raise HistoryError('invalid_bundle_schema')
    if len(data['messages']) > 200000:
        raise HistoryError('record_limit_exceeded')
    for item in data['messages']:
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) for k in ('content', 'time', 'sender', 'type')):
            raise HistoryError('invalid_message_schema')
        item['content'] = safe_content(item['content'], int(item.get('type_code', 1)) & 0xFFFFFFFF)
        if strip_media:
            item.pop('exported_media', None)
            if item.get('attachment_status'):
                item['attachment_status'] = '离线重新渲染：未复制输入中的附件路径，原附件状态请查原导出'
    data.setdefault('verification', {})
    data['schema_version'] = '1'
    data['tool_version'] = VERSION
    return data


def write_bundle(out, payload):
    out = Path(out)
    if (out / 'verification.json').exists():
        raise HistoryError('bundle_overwrite_refused')
    data = normalize_payload(payload)
    messages, report = data['messages'], data['verification']
    report.pop('artifacts', None)
    report['message_count'] = len(messages)
    report['records_sha256'] = canonical_digest(messages)
    report['type_counts'] = dict(collections.Counter(m['type'] for m in messages))
    display = data['contact'].get('remark') or data['contact'].get('nick_name') or data['contact'].get('username') or '指定会话'
    report['contact_display'] = display
    notice = '这是本机快照，不能证明手机未同步、已删除或更早记录完整。图片及其他附件以逐条状态为准。'
    lines = ['# ' + markdown_label(display), '', notice, '', f'记录：{len(messages)} 条。', '']
    cards, attachment_files = [], set()
    for item in messages:
        heading = item['time'] + ' · ' + item['sender'] + ' · ' + item['type']
        body = '<pre>' + html.escape(item['content']) + '</pre>'
        # Indented literal blocks prevent authored messages being rendered as remote Markdown images.
        lines.extend(['## ' + markdown_label(heading), '', *['    ' + s for s in item['content'].splitlines()], ''])
        for attachment in item.get('exported_media', []):
            relative = attachment['file']
            if not re.fullmatch(r'media/[a-zA-Z0-9_.-]+', relative):
                raise HistoryError('unsafe_artifact_path')
            path = relative_file(out, relative)
            if attachment.get('image') and path.suffix.lower() not in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp'):
                raise HistoryError('unsupported_image_extension')
            attachment_files.add(relative)
            caption = str(attachment.get('description', '本地附件'))
            if attachment.get('image'):
                body += '<figure><img loading="lazy" src="' + relative + '" alt="' + html.escape(caption, quote=True) + '"><figcaption>' + html.escape(caption) + '</figcaption></figure>'
            else:
                body += '<a download href="' + relative + '">' + html.escape(caption) + '</a>'
            lines.extend(['本地附件：`' + relative + '`', ''])
        if item.get('attachment_status'):
            body += '<p class="note">' + html.escape(item['attachment_status']) + '</p>'
            lines.extend(['附件状态：' + markdown_label(item['attachment_status']), ''])
        cards.append('<article><header>' + html.escape(heading) + '</header>' + body + '</article>')
    page = '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    page += '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src \'self\' data:; style-src \'unsafe-inline\'; base-uri \'none\'; form-action \'none\'">'
    page += '<title>本地聊天记录</title><style>body{font:16px/1.7 system-ui;background:#edf1f5;color:#182337;max-width:950px;margin:30px auto;padding:0 20px}article{background:white;padding:18px 22px;margin:14px 0;border-radius:10px}header,.note,figcaption{color:#526277;font-size:13px}pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit}img{max-width:100%;max-height:700px;object-fit:contain}figure{margin:16px 0}</style>'
    page += '<h1>' + html.escape(display) + '</h1><p>' + str(len(messages)) + ' 条。' + notice + '</p>' + ''.join(cards) + '</html>'
    if len(json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')) > 128 * 1024 * 1024:
        raise HistoryError('bundle_size_limit_narrow_time_range')
    atomic_json(out / 'chat.json', data)
    atomic_text(out / 'chat.md', '\n'.join(lines))
    atomic_text(out / 'chat.html', page)
    names = ['chat.json', 'chat.md', 'chat.html', *sorted(attachment_files)]
    report['artifacts'] = {name: {'bytes': relative_file(out, name).stat().st_size, 'sha256': digest_file(relative_file(out, name))} for name in names}
    atomic_json(out / 'verification.json', report)
    return report


def verify_bundle(root, *, expected_username=None):
    root = Path(root)
    report = json_read(root / 'verification.json')
    artifacts = report.get('artifacts', {})
    if not {'chat.json', 'chat.md', 'chat.html'} <= set(artifacts):
        raise HistoryError('missing_bundle_artifacts')
    for name, expected in artifacts.items():
        # Legacy first-run artifacts used Windows separators; normalize them, still reject traversal.
        path = relative_file(root, name.replace('\\', '/'))
        if path.stat().st_size != expected['bytes'] or digest_file(path) != expected['sha256']:
            raise HistoryError('artifact_integrity_mismatch')
    data = json_read(root / 'chat.json')
    if expected_username is not None and data['contact'].get('username') != expected_username:
        raise HistoryError('checkpoint_conversation_identity_mismatch')
    if len(data['messages']) != report['message_count']:
        raise HistoryError('record_count_mismatch')
    if 'records_sha256' in report and canonical_digest(data['messages']) != report['records_sha256']:
        raise HistoryError('records_digest_mismatch')
    expected_count = report.get('selected_row_count', report.get('source_row_count'))
    if expected_count is not None and expected_count != len(data['messages']):
        raise HistoryError('selected_row_count_mismatch')
    for item in data['messages']:
        for media in item.get('exported_media', []):
            if media['file'] not in artifacts and media['file'].replace('/', '\\') not in artifacts:
                raise HistoryError('unverified_media_reference')
    return {'state': 'verified', 'message_count': len(data['messages']), 'artifact_count': len(artifacts), 'hashes_match': True}
