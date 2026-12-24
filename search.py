from __future__ import annotations

import asyncio
import math
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from rapidfuzz import fuzz

TG_DEN = 'https://tgden.com/api/catalog'
TG_TOP = 'https://tgtop.org/api/v1/search'
PAGE_BATCH = 30
HANDLE = re.compile(r'[A-Za-z][A-Za-z0-9_]{4,31}', re.ASCII)
ARABIC = re.compile('[\u0600-\u06ff]')
ALIASES = (
    ('الفلك', 'علم الفلك', 'astronomy', 'astronomia', 'نجوم وكواكب'),
    ('برمجة', 'البرمجة', 'تعلم البرمجة', 'programming', 'coding'),
    ('تعلم الانجليزية', 'تعليم الانجليزية', 'learn english', 'english lessons'),
    ('الذكاء الاصطناعي', 'ذكاء اصطناعي', 'artificial intelligence', 'machine learning'),
    ('التصوير الفوتوغرافي', 'تصوير فوتوغرافي', 'photography'),
    ('الطبخ', 'طبخ', 'وصفات', 'cooking', 'recipes'),
    ('اللياقة البدنية', 'لياقة بدنية', 'fitness', 'exercise'),
    ('الرياضيات', 'رياضيات', 'mathematics', 'math'),
)


def norm(s: str) -> str:
    s = unaccent(s).translate(str.maketrans('أإآٱىيکـ', 'ااااييك '))
    return ' '.join(re.findall(r'[^\W_]+', s, flags=re.UNICODE))


def unaccent(s: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKD', s.casefold())
                   if unicodedata.category(c) != 'Mn')


def query_variants(query: str) -> list[str]:
    corrected = norm(query)
    variants = [query.removeprefix('@')]
    for family in ALIASES:
        if corrected not in {norm(x) for x in family}:
            continue
        foreign = [x for x in family if bool(ARABIC.search(x)) != bool(ARABIC.search(query))]
        variants += foreign[:1]
        variants += [x for x in family if norm(x) != corrected and x not in variants][:1]
        break
    if len(variants) < 3 and 1 < len(corrected.split()) <= 6:
        tail = corrected.split()[-1]
        if len(tail) > 3 and tail not in map(norm, variants):
            variants.append(tail)
    return variants[:3]


def clean(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ''
    # Strip bidi controls as well as other control characters from third-party data.
    text = ''.join(c for c in value[:limit * 2] if not unicodedata.category(c).startswith('C'))
    return ' '.join(text.split())[:limit]


@dataclass
class Channel:
    handle: str
    title: str
    description: str
    count: int | None
    sources: set[str] = field(default_factory=set)
    provider_rank: int = 99
    count_source: str = ''


def decode(source: str, row: dict, idx: int) -> Channel | None:
    if row.get('entity_type') != 'channel' or row.get('is_private') or row.get('invite_hash'):
        return None
    if source == 'tgden' and row.get('is_private') is not False:
        return None
    handle = row.get('username' if source == 'tgden' else 'name')
    if not isinstance(handle, str) or not HANDLE.fullmatch(handle):
        return None
    handle = handle.lower()
    # Reserved Telegram site routes are not channel usernames.
    if handle in {'joinchat', 'proxy', 'share', 'login', 'confirmphone', 'addstickers', 'addemoji', 'setlanguage'}:
        return None
    summ = row.get('description_ai_summary' if source == 'tgden' else 'description')
    cats = row.get('categories')
    if isinstance(cats, list):
        cats = ' '.join(clean(x, 24) for x in cats[:8])
    else:
        cats = ''
    count = row.get('subscribers_count' if source == 'tgden' else 'members_count')
    count = count if type(count) is int and 0 <= count <= 1_000_000_000 else None
    return Channel(handle, clean(row.get('title'), 80) or handle,
                   f'{clean(summ, 540)} {cats}'.strip(), count,
                   {source}, idx, source if count is not None else '')


class Votes:
    """Aggregate only. No Telegram IDs, user profile, query log, or raw search text on disk."""

    def __init__(self, path: str):
        Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('CREATE TABLE IF NOT EXISTS votes (handle TEXT PRIMARY KEY, n INTEGER, last INTEGER)')
        self.db.commit()

    def add(self, handle: str) -> None:
        with self.db:
            now = int(time.time())
            self.db.execute('DELETE FROM votes WHERE last < ?', (now - 90 * 86400,))
            self.db.execute('INSERT INTO votes VALUES (?,1,?) ON CONFLICT(handle) DO UPDATE SET n=MIN(votes.n+1, 99), last=excluded.last', (handle, now))
            self.db.execute('DELETE FROM votes WHERE handle IN (SELECT handle FROM votes ORDER BY last DESC LIMIT -1 OFFSET 10000)')

    def counts(self, handles: list[str]) -> dict[str, int]:
        if not handles:
            return {}
        binds = ','.join('?' for _ in handles)
        return dict(self.db.execute(f'SELECT handle,n FROM votes WHERE last>=? AND handle IN ({binds})',
                                    (int(time.time()) - 90 * 86400, *handles)))

    def close(self) -> None:
        self.db.close()


@dataclass
class SearchResult:
    channels: list[Channel]
    partial: bool
    offline: bool


def merge_rank(entries: list[Channel], query: str, variants: list[str], counts: dict[str, int]) -> list[Channel]:
    unique: dict[str, Channel] = {}
    for entry in entries:
        hit = unique.get(entry.handle)
        if hit is None:
            unique[entry.handle] = Channel(entry.handle, entry.title, entry.description,
                                           entry.count, set(entry.sources), entry.provider_rank, entry.count_source)
            continue
        hit.sources.update(entry.sources)
        hit.provider_rank = min(hit.provider_rank, entry.provider_rank)
        if len(entry.description) > len(hit.description):
            hit.description = entry.description
        if hit.title.casefold() == hit.handle and entry.title.casefold() != entry.handle:
            hit.title = entry.title
        if entry.count is not None and (hit.count is None or entry.count_source == 'tgden'):
            hit.count = entry.count
            hit.count_source = entry.count_source

    primary = norm(query)
    terms = [primary] + [norm(q) for q in variants if norm(q) and norm(q) != primary]

    def score(hit: Channel) -> float:
        title = norm(hit.title)
        heading = f'{title} {norm(hit.handle)}'.strip()
        about = norm(hit.description)
        relevance = max((max(
            0.92 * fuzz.WRatio(q, heading), 0.77 * fuzz.WRatio(q, about),
            97.0 if q == title else 0.0,
        ) - (0 if i == 0 else 9 + i)) for i, q in enumerate(terms))
        exact = 120 if query.removeprefix('@').casefold() == hit.handle else 0
        return (exact + relevance + 7 / (1 + hit.provider_rank / 4)
                + min(4, 0.66 * math.log1p(hit.count or 0))
                + min(5, 1.4 * math.log1p(counts.get(hit.handle, 0)))
                + (2 if len(hit.sources) > 1 else 0))

    return sorted(unique.values(), key=lambda ch: (-score(ch), ch.handle))


class Searcher:
    def __init__(self, client: httpx.AsyncClient, votes: Votes):
        self.client = client
        self.votes = votes
        self.blocked_until: dict[str, float] = {}
        self.slots = asyncio.Semaphore(6)

    async def _fetch(self, source: str, q: str, offset: int = 0) -> tuple[list[Channel], int, bool]:
        async with self.slots:
            if self.blocked_until.get(source, 0) > time.monotonic():
                return [], 0, False
            if source == 'tgden':
                url, params, key = TG_DEN, {'q': q, 'type': 'channel', 'limit': PAGE_BATCH, 'offset': offset}, 'items'
            else:
                url, params, key = TG_TOP, {'q': q, 'scope': 'entities', 'limit': 15}, 'channels'
            try:
                response = await asyncio.wait_for(self.client.get(url, params=params), timeout=3.6)
                if response.status_code == 429:
                    seconds = response.headers.get('Retry-After', '')
                    pause = min(900, max(10, int(seconds))) if re.fullmatch(r'[0-9]{1,5}', seconds) else 60
                    self.blocked_until[source] = time.monotonic() + pause
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, dict) or not isinstance(data.get(key), list) or data.get('isDemo'):
                    return [], 0, False
                rows = data[key]
                records = [c for i, r in enumerate(rows[:PAGE_BATCH]) if isinstance(r, dict)
                           and (c := decode(source, r, offset + i)) is not None]
                total = data.get('total', len(rows))
                return records, total if type(total) is int else len(rows), True
            except (asyncio.TimeoutError, httpx.HTTPError, ValueError):
                return [], 0, False

    async def search(self, query: str) -> SearchResult:
        variants = query_variants(query)
        tasks = [self._fetch('tgden', q) for q in variants] + [self._fetch('tgtop', variants[0])]
        primary, *secondary = await asyncio.gather(*tasks)
        outcomes = [primary, *secondary]
        if primary[2] and primary[1] > PAGE_BATCH:
            outcomes.append(await self._fetch('tgden', variants[0], PAGE_BATCH))
        entries = [entry for hits, _, _ in outcomes for entry in hits]
        counts = self.votes.counts(list({ch.handle for ch in entries}))
        return SearchResult(merge_rank(entries, query, variants, counts)[:90],
                            partial=not all(ok for _, _, ok in outcomes),
                            offline=not any(ok for _, _, ok in outcomes))
