"""Bounded, read-only search over the contact table."""

import difflib
import heapq
import sqlite3
import time

from .records import HistoryError, norm


CONTACT_SCAN_LIMIT = 100_000
_QUERY_TIMEOUT_SECONDS = 5.0
_FUZZY_MIN_LENGTH = 4
_FUZZY_MAX_LENGTH = 128
_FUZZY_THRESHOLD = 0.74

_LABEL_SCORES = {'exact': 100, 'prefix': 80, 'contains': 60}


class _WorstFirst:
    """Heap wrapper whose root is the least-preferred bounded candidate."""

    __slots__ = ('rank', 'item')

    def __init__(self, rank, item):
        self.rank = rank
        self.item = item

    def __lt__(self, other):
        return self.rank > other.rank


def _text(value):
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode('utf-8', 'replace')
    return str(value)


def _contact_kind(username):
    return 'group' if username.endswith('@chatroom') else 'person'


def _direct_match(values, query):
    best = None
    for value in values:
        normalized = norm(value)
        if not normalized:
            continue
        if normalized == query:
            return 'exact', _LABEL_SCORES['exact']
        if normalized.startswith(query):
            match = ('prefix', _LABEL_SCORES['prefix'])
        elif query in normalized:
            match = ('contains', _LABEL_SCORES['contains'])
        else:
            continue
        if best is None or match[1] > best[1]:
            best = match
    return best


def _fuzzy_match(values, query):
    if len(query) < _FUZZY_MIN_LENGTH:
        return None

    best_score = None
    for value in values:
        candidate = norm(value)
        if not (_FUZZY_MIN_LENGTH <= len(candidate) <= _FUZZY_MAX_LENGTH):
            continue
        if abs(len(candidate) - len(query)) > max(1, min(len(candidate), len(query)) // 4):
            continue
        matcher = difflib.SequenceMatcher(None, query, candidate, autojunk=False)
        if matcher.quick_ratio() < _FUZZY_THRESHOLD:
            continue
        ratio = matcher.ratio()
        if ratio >= _FUZZY_THRESHOLD and (best_score is None or ratio > best_score):
            best_score = ratio
    if best_score is None:
        return None
    # Fuzzy scores stay below literal contains matches (60) in the ranking.
    return 'fuzzy', round(best_score * 59, 2)


def _match(username, nick_name, remark, query, fuzzy):
    values = (username, nick_name, remark)
    direct = _direct_match(values, query)
    if direct is not None:
        return direct
    return _fuzzy_match(values, query) if fuzzy else None


def _item_rank(item):
    username = item['username']
    nick_name = item['nick_name']
    remark = item['remark']
    return (-item['match']['score'], norm(username), username,
            norm(nick_name), nick_name, norm(remark), remark)


def _better_duplicate(candidate, current):
    if current is None:
        return True
    candidate_key = (-candidate['match']['score'], norm(candidate['nick_name']),
                     candidate['nick_name'], norm(candidate['remark']), candidate['remark'])
    current_key = (-current['match']['score'], norm(current['nick_name']),
                   current['nick_name'], norm(current['remark']), current['remark'])
    return candidate_key < current_key


def search_contacts(conn, query, *, limit=20, offset=0, kind='all', fuzzy=False):
    """Return a bounded, ranked page of contacts; never inspect message tables.

    ``mode`` describes the search strategy (``literal`` or ``fuzzy``). Fuzzy
    matching supplements exact/prefix/substring matching and is deliberately
    limited to normalized strings of at least four characters.
    """
    if not isinstance(query, str) or not query or len(query) > 128:
        raise ValueError('query_must_be_nonempty_and_at_most_128_characters')
    normalized_query = norm(query)
    if not normalized_query:
        raise ValueError('query_must_be_nonempty_and_at_most_128_characters')
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError('limit_must_be_between_1_and_50')
    if type(offset) is not int or not 0 <= offset <= 1000:
        raise ValueError('offset_must_be_between_0_and_1000')
    if kind not in ('all', 'person', 'group'):
        raise ValueError('kind_must_be_all_person_or_group')
    if type(fuzzy) is not bool:
        raise ValueError('fuzzy_must_be_a_boolean')

    deadline = time.monotonic() + _QUERY_TIMEOUT_SECONDS
    timed_out = False

    def progress():
        nonlocal timed_out
        if time.monotonic() >= deadline:
            timed_out = True
            return 1
        return 0

    def check_deadline():
        if time.monotonic() >= deadline:
            raise HistoryError('contact_search_timeout')

    conn.set_progress_handler(progress, 1000)
    try:
        # The LIMIT makes the guard itself stop after one more than the cap.
        scanned = conn.execute(
            f'SELECT COUNT(*) FROM (SELECT 1 FROM contact LIMIT {CONTACT_SCAN_LIMIT + 1})'
        ).fetchone()[0]
        if scanned > CONTACT_SCAN_LIMIT:
            raise HistoryError('contact_scan_limit_exceeded')

        keep = offset + limit + 1
        best = []
        current_username = None
        current_choice = None

        def offer_choice():
            if current_choice is None:
                return
            item = current_choice
            rank = _item_rank(item)
            wrapped = _WorstFirst(rank, item)
            if len(best) < keep:
                heapq.heappush(best, wrapped)
            elif rank < best[0].rank:
                heapq.heapreplace(best, wrapped)

        rows = conn.execute(
            'SELECT username,nick_name,remark FROM contact '
            "ORDER BY CAST(username AS TEXT), COALESCE(CAST(nick_name AS TEXT),''), "
            "COALESCE(CAST(remark AS TEXT),'')"
        )
        processed = 0
        for row in rows:
            check_deadline()
            processed += 1
            if processed > CONTACT_SCAN_LIMIT:
                raise HistoryError('contact_scan_limit_exceeded')
            username = _text(row[0])
            nick_name = _text(row[1])
            remark = _text(row[2])
            if not username:
                raise HistoryError('invalid_contact_identifier')

            if username != current_username:
                offer_choice()
                current_username = username
                current_choice = None

            if kind != 'all' and _contact_kind(username) != kind:
                continue
            found = _match(username, nick_name, remark, normalized_query, fuzzy)
            if found is None:
                continue
            item = {
                'username': username,
                'nick_name': nick_name,
                'remark': remark,
                'kind': _contact_kind(username),
                'match': {'label': found[0], 'score': found[1]},
            }
            if _better_duplicate(item, current_choice):
                current_choice = item
        offer_choice()

        ordered = sorted((entry.item for entry in best), key=_item_rank)
        page = ordered[offset:offset + limit]
        has_more = len(ordered) > offset + limit
        return {
            'items': page,
            'has_more': has_more,
            'next_offset': offset + len(page) if has_more else None,
            'query': query,
            'mode': 'fuzzy' if fuzzy else 'literal',
        }
    except sqlite3.Error:
        if timed_out:
            raise HistoryError('contact_search_timeout') from None
        raise HistoryError('unsupported_contact_schema') from None
    finally:
        conn.set_progress_handler(None, 0)
