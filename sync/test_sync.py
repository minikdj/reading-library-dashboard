"""Unit tests for sync/goodreads_sync.py. Offline: a fake of the Notion API stands in for the workspace.

Run with: python3 -m unittest discover sync
"""
import io
import json
import os
import re
import sys
import unittest
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ.setdefault('NOTION_TOKEN', 'test-token')

import goodreads_sync as gs  # noqa: E402

gs.QUIET = True

FIX = HERE / 'fixtures'
os.environ.setdefault('NOTION_QUEUE_DS', 'queue-ds-for-tests')
BOOKS_DS, READS_DS, AUTHORS_DS, LOG_DS = gs.cfg('NOTION_BOOKS_DS'), gs.cfg('NOTION_READS_DS'), gs.cfg('NOTION_AUTHORS_DS'), gs.cfg('NOTION_LOG_DS')
QUEUE_DS = gs.cfg('NOTION_QUEUE_DS')
EDITIONS_DS = gs.cfg('NOTION_EDITIONS_DS')


# ---------------------------------------------------------------- a fake Notion API
def _plain(arr):
    return ''.join(t.get('plain_text') or t.get('text', {}).get('content', '') for t in arr or [])


def _normalise(props):
    """Write-shape properties -> the read shape the API returns (plain_text on rich text)."""
    out = {}
    for k, v in props.items():
        v = json.loads(json.dumps(v))
        for key in ('title', 'rich_text'):
            if key in v:
                for t in v[key]:
                    t.setdefault('plain_text', t.get('text', {}).get('content', ''))
        out[k] = v
    return out


def _match(flt, page):
    if not flt:
        return True
    if 'and' in flt:
        return all(_match(f, page) for f in flt['and'])
    if 'or' in flt:
        return any(_match(f, page) for f in flt['or'])
    p = page['properties'].get(flt['property']) or {}
    if 'relation' in flt:
        ids, c = [r['id'] for r in p.get('relation', [])], flt['relation']
        if 'contains' in c:
            if not re.fullmatch(r'[0-9a-z-]{4,36}', c['contains']) or c['contains'] == 'planned':
                raise RuntimeError(f"Notion POST query -> 400: relation.contains should be a valid uuid, instead was {c['contains']!r}")
            return c['contains'] in ids
        if 'is_empty' in c:
            return not ids
        if 'is_not_empty' in c:
            return bool(ids)
    if 'select' in flt:
        name, c = (p.get('select') or {}).get('name'), flt['select']
        if 'equals' in c:
            return name == c['equals']
        if 'does_not_equal' in c:
            return name != c['does_not_equal']
        if 'is_empty' in c:
            return name is None
        if 'is_not_empty' in c:
            return name is not None
    for key in ('rich_text', 'title'):
        if key in flt:
            text, c = _plain(p.get('rich_text') or p.get('title')), flt[key]
            if 'equals' in c:
                return text == c['equals']
            if 'starts_with' in c:
                return text.startswith(c['starts_with'])
            if 'contains' in c:
                return c['contains'] in text
            if 'is_empty' in c:
                return text == ''
            if 'is_not_empty' in c:
                return text != ''
    if 'checkbox' in flt:
        return bool(p.get('checkbox')) == flt['checkbox']['equals']
    if 'date' in flt:
        start, c = (p.get('date') or {}).get('start'), flt['date']
        if 'is_empty' in c:
            return start is None
        if 'is_not_empty' in c:
            return start is not None
        if start is None:
            return False
        if 'on_or_after' in c:
            return start >= c['on_or_after']
        if 'after' in c:
            return start > c['after']
        if 'before' in c:
            return start < c['before']
        if 'on_or_before' in c:
            return start <= c['on_or_before']
        if 'equals' in c:
            return start[:10] == c['equals'][:10]
    if 'number' in flt:
        n, c = p.get('number'), flt['number']
        if 'equals' in c:
            return n == c['equals']
        if 'is_empty' in c:
            return n is None
    raise AssertionError(f'FakeNotion: unsupported filter {flt}')


class FakeNotion:
    """Enough of the Notion API for the sync: pages per data source, the filters the script uses, writes recorded."""

    def __init__(self):
        self.pages, self.writes, self.dry_run, self._n = {}, [], False, 0
        self.databases = []

    def seed(self, ds, props, page_id=None):
        self._n += 1
        pid = page_id or f'{self._n:032x}'  # Notion ids are 32 hex digits; the script checks that before querying
        self.pages[pid] = {'id': pid, 'ds': ds, 'properties': _normalise(props)}
        return pid

    def query_all(self, ds_id, flt=None, page_size=100):
        return [json.loads(json.dumps(p)) for p in self.pages.values() if p['ds'] == ds_id and _match(flt, p)]

    def create_page(self, ds_id, props):
        self.writes.append(('create', ds_id, props))
        return {'id': self.seed(ds_id, props)}

    def update_page(self, page_id, props):
        self.writes.append(('update', page_id, props))
        self.pages[page_id]['properties'].update(_normalise(props))
        return {'id': page_id}

    def retrieve_page(self, page_id):
        return json.loads(json.dumps(self.pages[page_id]))

    def create_database(self, parent_page_id, title, properties):
        self.databases.append({'parent': {'type': 'page_id', 'page_id': parent_page_id}, 'title': title, 'properties': properties})
        return f'ds-{len(self.databases)}'

    # test helpers
    def creates(self, ds=None):
        return [w[2] for w in self.writes if w[0] == 'create' and (ds is None or w[1] == ds)]

    def updates(self, page_id=None):
        return [w[2] for w in self.writes if w[0] == 'update' and (page_id is None or w[1] == page_id)]

    def prop(self, page_id, name):
        return self.pages[page_id]['properties'].get(name)


def text(s):
    return {'rich_text': [{'text': {'content': s}}]}


def title(s):
    return {'title': [{'text': {'content': s}}]}


def rel(*ids):
    return {'relation': [{'id': i} for i in ids if i]}


def date(s):
    return {'date': {'start': s}} if s else {'date': None}


def select(s):
    return {'select': {'name': s}} if s else {'select': None}


def rss_item(guid, pub, title_text, desc_html, link=''):
    return {'title': title_text, 'description': desc_html, 'link': link, 'guid': guid, 'pubDate': pub,
            'book_id': '', 'isbn': '', 'isbn13': '', 'author_name': '', 'num_pages': '', 'user_read_at': '', 'user_date_added': ''}


class Workspace:
    """A small library in a FakeNotion: authors, books (with page ids), reads."""

    def __init__(self):
        self.n = FakeNotion()
        self.books = {}

    def author(self, name, sort_name=None):
        return self.n.seed(AUTHORS_DS, {'Name': title(name), 'Sort name': text(sort_name or ''), 'Roles': {'multi_select': [{'name': 'Author'}]}})

    def book(self, t, author=None, lists=(), wishlisted=None, notes='', author_id=None, source=None, year=None, pages=None):
        aid = author_id or (self.author(author) if author else None)
        pid = self.n.seed(BOOKS_DS, {'Title': title(t), 'Author': rel(aid), 'Lists': {'multi_select': [{'name': x} for x in lists]},
                                     'Wishlisted': date(wishlisted), 'Notes': text(notes), 'Source': select(source),
                                     'Original year': {'number': year}, 'Pages': {'number': pages}})
        self.books[t] = pid
        return pid

    def edition(self, t, book, fmt='Paper', publisher='', owned=True, disposed=None):
        return self.n.seed(EDITIONS_DS, {'Edition': title(t), 'Book': rel(book), 'Format': select(fmt), 'Publisher': text(publisher),
                                         'Owned': {'checkbox': owned}, 'Disposed': date(disposed)})

    def read(self, t, book, started=None, ended=None, outcome=None, estimated=False, pages_read=None, notes='', edition=None, inferred=False):
        return self.n.seed(READS_DS, {'Read': title(t), 'Book': rel(book), 'Started': date(started), 'Ended': date(ended), 'Outcome': select(outcome),
                                      'Dates estimated': {'checkbox': estimated}, 'Pages read': {'number': pages_read}, 'Notes': text(notes),
                                      'Edition': rel(edition), 'Edition inferred': {'checkbox': inferred}})

    def log(self, guid, read, book, kind, when, page=None):
        props = {'Name': title(f'x · {kind} · {when[:10]}'), 'Read': rel(read), 'Book': rel(book), 'Kind': select(kind), 'When': date(when),
                 'Goodreads id': text(guid), 'Source': select('Goodreads')}
        if page is not None:
            props['Page'] = {'number': page}
        return self.n.seed(LOG_DS, props)

    def question(self, kind, question, key, status='Open', answer='', confirm=False, event=None, guid='', book=None, read=None, asked='2026-10-16T23:45:00-04:00', proposed='', default_applied=False):
        props = {'Question': title(question), 'Kind': select(kind), 'Status': select(status), 'Key': text(key), 'Answer': text(answer),
                 'Confirm': {'checkbox': confirm}, 'Event': text(json.dumps(event) if event else ''), 'Goodreads id': text(guid), 'Book': rel(book), 'Read': rel(read),
                 'Asked': date(asked), 'Proposed': text(proposed), 'Default applied': {'checkbox': default_applied}}
        return self.n.seed(QUEUE_DS, props)

    def queue_rows(self, **flt):
        rows = [p for p in self.n.pages.values() if p['ds'] == QUEUE_DS]
        out = [gs.queue_norm(r) for r in rows]
        return [r for r in out if all(r.get(k) == v for k, v in flt.items())]

    def sync(self, items, shelf=None, state=None, now='2026-10-17T09:00:00-04:00', read_shelf=None, dnf_shelf=None, to_read=None, **kw):
        state = state if state is not None else {'book_cache': {}, 'runs': []}
        shelves = {k: list(v) for k, v in (('currently-reading', shelf), ('read', read_shelf), ('did-not-finish', dnf_shelf), ('to-read', to_read)) if v is not None}
        return gs.run_sync(self.n, list(items), shelves, state, now=now, **kw), state


PAGE_ITEM = rss_item('UserStatus1', 'Thu, 15 Oct 2026 21:12:03 -0400', 'Dan is on page 120 of 400 of The Brothers Karamazov',
                     'Dan is on page 120 of 400 of <a href="https://www.goodreads.com/book/show/4934.The_Brothers_Karamazov">The Brothers Karamazov</a> by '
                     '<a href="https://www.goodreads.com/author/show/3137322.Fyodor_Dostoevsky">Fyodor Dostoevsky</a>')
PCT_ITEM = rss_item('UserStatus2', 'Wed, 14 Oct 2026 22:40:00 -0400', 'Dan is 35% done with Middlemarch',
                    'Dan is 35% done with <a href="https://www.goodreads.com/book/show/19089.Middlemarch">Middlemarch</a> by George Eliot')
NOTE_ITEM = rss_item('UserStatus3', 'Sun, 04 Oct 2026 22:10:00 -0400', 'Dan is on page 53 of 964 of Lonesome Dove',
                     '<a href="/user/show/1-dan">Dan</a> is on page 53 of 964 of <a href="/book/show/56346987-lonesome-dove">Lonesome Dove</a>.<br/>'
                     '“Quite the bedtime story.”')
BY_ITEM = rss_item('ReadStatus4', 'Mon, 12 Oct 2026 08:05:00 -0400', 'Dan started reading Release It! by Michael Nygard',
                   'Dan started reading <a href="https://www.goodreads.com/book/show/1069827.Release_It_">Release It!: Design and Deploy Production-Ready Software</a>',
                   link='https://www.goodreads.com/review/show/2003')
SERIES_ITEM = rss_item('UserStatus5', 'Fri, 09 Oct 2026 20:00:00 -0400', 'Dan is on page 85 of 964 of Lonesome Dove (Lonesome Dove, #1)',
                       'Dan is on page 85 of 964 of <a href="/book/show/56346987-lonesome-dove">Lonesome Dove (Lonesome Dove, #1)</a>')
LIKED_ITEM = rss_item('Rating6', 'Thu, 15 Oct 2026 06:59:22 -0700', 'Dan liked a readstatus',
                      "<div class='updateAction'><strong><a href=\"/user/show/1-dan\">Dan</a></strong> liked <a href=\"/read_statuses/1\">Taylor’s status update</a></div>"
                      '<a href="/user/show/2-taylor">Taylor Lance</a> is currently reading <a href="/book/show/228974086-murder">Murder at the Grand Alpine Hotel</a>')
WTR_ITEM = rss_item('ReadStatus7', 'Fri, 09 Oct 2026 12:00:00 -0400', "Dan wants to read 'Oroonoko'",
                    'Dan wants to read <a class="bookTitle" href="/book/show/77.Oroonoko">Oroonoko</a> <span class="by">by</span> <a class="authorName" href="/author/show/9.Aphra_Behn">Aphra Behn</a>')
DNF_ITEM = rss_item('ReadStatus8', 'Fri, 16 Oct 2026 19:18:50 -0700', "Dan did not finish 'The Cauldron: The Making of the Modern Middle East'",
                    '<a href="/book/show/241861256-the-cauldron"><img src="x"/></a> Dan did not finish <a class="bookTitle" href="/book/show/241861256-the-cauldron">'
                    'The Cauldron: The Making of the Modern Middle East</a> <span class="by">by</span> <a class="authorName" href="/author/show/371093.Simon_Sebag_Montefiore">Simon Sebag Montefiore</a>',
                    link='https://www.goodreads.com/review/show/8529215161')
LATE_ITEM = rss_item('UserStatus9', 'Thu, 15 Oct 2026 23:30:00 -0700', 'Dan is on page 63 of 869 of Fundamentals of Software Architecture',
                     'Dan is on page 63 of 869 of <a href="/book/show/229076154-fundamentals-of-software-architecture">Fundamentals of Software Architecture</a>.')
FINISHED_ITEM = rss_item('ReadStatus10', 'Thu, 15 Oct 2026 05:29:00 -0700', "Dan finished reading 'Release It!: Design and Deploy Production-Ready Software'",
                         'Dan finished reading <a class="bookTitle" href="/book/show/38733031-release-it">Release It!: Design and Deploy Production-Ready Software</a> '
                         '<span class="by">by</span> <a class="authorName" href="/author/show/6089.Michael_T_Nygard">Michael T. Nygard</a>',
                         link='https://www.goodreads.com/review/show/8984202464')


def started_item(guid, pub, gr_id, title_text, author='Larry McMurtry'):
    return rss_item(guid, pub, f"Dan started reading '{title_text}'",
                    f'Dan started reading <a class="bookTitle" href="/book/show/{gr_id}-x">{title_text}</a> <span class="by">by</span> '
                    f'<a class="authorName" href="/author/show/1.x">{author}</a>', link='https://www.goodreads.com/review/show/1')


def progress_item(guid, pub, gr_id, title_text, page, total):
    return rss_item(guid, pub, f'Dan is on page {page} of {total} of {title_text}',
                    f'<a href="/user/show/1-dan">Dan</a> is on page {page} of {total} of <a href="/book/show/{gr_id}-x">{title_text}</a>.')


# ---------------------------------------------------------------- parser
class ParserTests(unittest.TestCase):
    def test_page_of_total(self):
        ev = gs.parse_update(PAGE_ITEM)
        self.assertEqual((ev['kind'], ev['page'], ev['total'], ev['percent']), ('progress', 120, 400, 30.0))
        self.assertEqual((ev['title'], ev['author'], ev['gr_book_id']), ('The Brothers Karamazov', 'Fyodor Dostoevsky', '4934'))
        self.assertEqual(ev['at'], '2026-10-15T21:12:03-04:00')

    def test_percent_only(self):
        ev = gs.parse_update(PCT_ITEM)
        self.assertEqual((ev['kind'], ev.get('page'), ev['percent'], ev['title']), ('progress', None, 35, 'Middlemarch'))

    def test_one_decimal_percent(self):
        ev = gs.parse_update(LATE_ITEM)
        self.assertEqual(ev['percent'], 7.2)  # 63/869 = 7.249…

    def test_note_with_curly_quotes(self):
        ev = gs.parse_update(NOTE_ITEM)
        self.assertEqual((ev['page'], ev['note']), (53, 'Quite the bedtime story.'))

    def test_by_author_suffix_in_title(self):
        ev = gs.parse_update(BY_ITEM)
        self.assertEqual((ev['kind'], ev['title'], ev['author']), ('started', 'Release It!: Design and Deploy Production-Ready Software', 'Michael Nygard'))

    def test_series_suffix_kept_for_the_matcher(self):
        ev = gs.parse_update(SERIES_ITEM)
        self.assertEqual((ev['kind'], ev['page'], ev['title']), ('progress', 85, 'Lonesome Dove (Lonesome Dove, #1)'))

    def test_liked_item_dropped(self):
        self.assertIsNone(gs.parse_update(LIKED_ITEM))

    def test_wants_to_read(self):
        ev = gs.parse_update(WTR_ITEM)
        self.assertEqual((ev['kind'], ev['title'], ev['author'], ev['gr_book_id']), ('wishlisted', 'Oroonoko', 'Aphra Behn', '77'))

    def test_did_not_finish(self):
        ev = gs.parse_update(DNF_ITEM)
        self.assertEqual((ev['kind'], ev['title'], ev['author'], ev['gr_book_id']),
                         ('dnf', 'The Cauldron: The Making of the Modern Middle East', 'Simon Sebag Montefiore', '241861256'))

    def test_finished_with_review_link(self):
        ev = gs.parse_update(FINISHED_ITEM)
        self.assertEqual((ev['kind'], ev['gr_book_id'], ev['review_url']), ('finished', '38733031', 'https://www.goodreads.com/review/show/8984202464'))

    def test_eastern_date_slicing(self):
        ev = gs.parse_update(LATE_ITEM)  # 23:30 Pacific = 02:30 Eastern the next day
        self.assertEqual(gs.local_date(ev['at']), '2026-10-16')
        props = gs.log_props(ev, {'id': 'b1', 'title': 'Fundamentals of Software Architecture'}, {'id': 'r1'})
        self.assertTrue(_plain(props['Name']['title']).endswith('· 2026-10-16'))
        self.assertEqual(props['When']['date']['start'], '2026-10-15T23:30:00-07:00')
        self.assertEqual(gs.local_date('2026-10-14'), '2026-10-14')

    @unittest.skipUnless((FIX / 'live_updates.xml').exists(), 'live fixture not present')
    def test_live_feed_items_have_goodreads_ids(self):
        items = gs.rss_items((FIX / 'live_updates.xml').read_bytes())
        self.assertEqual(len(items), 9)
        self.assertTrue(all(it['guid'].startswith(('ReadStatus', 'UserStatus', 'Rating')) for it in items))
        kinds = [e['kind'] for e in (gs.parse_update(it) for it in items) if e]
        self.assertEqual(kinds, ['dnf', 'progress', 'wishlisted', 'wishlisted', 'wishlisted', 'started', 'finished'])


# ---------------------------------------------------------------- matcher
def small_library():
    rows = [('Stalin: Waiting for Hitler', 'Stephen Kotkin'), ('Stalin: Paradoxes of Power', 'Stephen Kotkin'), ('Animal Liberation', 'Peter Singer'),
            ('Animal Liberation Now', 'Peter Singer'), ('Lonesome Dove', 'Larry McMurtry'), ('Release It!', 'Michael T. Nygard'),
            ('Fundamentals of Software Architecture', 'Mark Richards'), ('Foundation', 'Isaac Asimov'),
            ('Foundation: The History of England from Its Earliest Beginnings to the Tudors', 'Peter Ackroyd'), ('1984', 'George Orwell')]
    lib = gs.Library(None)
    lib.load_rows([{'id': f'b{i}', 'title': t, 'authors': [a]} for i, (t, a) in enumerate(rows)])
    return lib


class MatcherTests(unittest.TestCase):
    def setUp(self):
        self.lib = small_library()

    def m(self, t, a=None):
        book, why = self.lib.match(t, a)
        return book['title'] if book else why

    def test_subtitle_truncation(self):
        self.assertEqual(self.m('Fundamentals of Software Architecture: A Modern Engineering Approach', 'Mark Richards'), 'Fundamentals of Software Architecture')
        self.assertEqual(self.m('Release It!: Design and Deploy Production-Ready Software'), 'Release It!')

    def test_series_prefix(self):
        self.assertEqual(self.m('Lonesome Dove (Lonesome Dove, #1)', 'Larry McMurtry'), 'Lonesome Dove')

    def test_stalin_volumes(self):
        self.assertEqual(self.m('Stalin: Waiting for Hitler, 1929-1941', 'Stephen Kotkin'), 'Stalin: Waiting for Hitler')
        self.assertEqual(self.m('Stalin, Vol. 1: Paradoxes of Power, 1878-1928', 'Stephen Kotkin'), 'Stalin: Paradoxes of Power')
        self.assertIn('several books match', self.m('Stalin', 'Stephen Kotkin'))

    def test_animal_liberation(self):
        self.assertEqual(self.m('Animal Liberation Now', 'Peter Singer'), 'Animal Liberation Now')
        self.assertEqual(self.m('Animal Liberation: The Definitive Classic of the Animal Movement', 'Peter Singer'), 'Animal Liberation')

    def test_foundation_subtitle_mismatch(self):
        self.assertEqual(self.m('Foundation (Foundation, #1)', 'Isaac Asimov'), 'Foundation')
        self.assertEqual(self.m('Foundation: The History of England from Its Earliest Beginnings to the Tudors', 'Peter Ackroyd'),
                         'Foundation: The History of England from Its Earliest Beginnings to the Tudors')

    def test_alias(self):
        self.assertEqual(self.m('Nineteen Eighty-Four', 'George Orwell'), '1984')

    def test_no_match(self):
        self.assertEqual(self.m('A Book Nobody Owns'), 'no book with that title')

    def test_one_letter_main_title_is_not_a_prefix_of_every_word(self):
        # live case, 2026-11-29: "The Makioka Sisters" was asked about with the two "M: ..." books as candidates
        lib = gs.Library(None)
        lib.load_rows([{'id': 'b1', 'title': 'M: The Man Who Became Caravaggio', 'authors': ['Peter Robb']},
                       {'id': 'b2', 'title': 'M: Son of the Century', 'authors': ['Antonio Scurati']}])
        self.assertEqual(lib.match('The Makioka Sisters', "Jun'ichirō Tanizaki"), (None, 'no book with that title'))
        # with only one such book the old prefix test matched it outright, logging the event against the wrong work
        lib = gs.Library(None)
        lib.load_rows([{'id': 'b1', 'title': 'M: Son of the Century', 'authors': ['Antonio Scurati']}])
        self.assertEqual(lib.match('Middlemarch', 'George Eliot'), (None, 'no book with that title'))
        self.assertEqual(lib.match('M', 'Antonio Scurati')[0]['id'], 'b1')

    def test_goodreads_id_in_notes_finds_a_retitled_book_without_the_local_cache(self):
        # Actions starts from a fresh checkout, so book_cache is empty; the Book's Notes keep "GR <id>"
        lib = gs.Library(None)
        lib.load_rows([{'id': 'b1', 'title': 'Rashomon and Seventeen Other Stories', 'authors': ['Ryūnosuke Akutagawa'], 'gr_id': '1234'},
                       {'id': 'b2', 'title': 'Kokoro', 'authors': ['Natsume Sōseki']}])
        run = gs.Run(gs.Store(None, None, today='2026-12-04'), lib, None, {'book_cache': {}})
        ev = {'gr_book_id': '1234', 'title': 'Rashōmon (Penguin Classics Deluxe Edition)', 'author': 'Ryunosuke Akutagawa'}
        self.assertEqual(run.find_book(ev)[0]['id'], 'b1')
        # no id, or an id no Book carries: title matching as before
        self.assertEqual(run.find_book({'gr_book_id': None, 'title': 'Kokoro', 'author': 'Natsume Soseki'})[0]['id'], 'b2')
        self.assertEqual(run.find_book({'gr_book_id': '999', 'title': 'Kokoro', 'author': 'Natsume Soseki'})[0]['id'], 'b2')

    def test_prefix_fallback_still_matches_whole_words(self):
        lib = gs.Library(None)
        lib.load_rows([{'id': 'b1', 'title': 'The Story of Art', 'authors': ['E.H. Gombrich']}])
        self.assertEqual(lib.match('The Story of Art Pocket Edition', 'E.H. Gombrich')[0]['id'], 'b1')
        self.assertEqual(lib.match('The Story of Artemis', 'Someone Else'), (None, 'no book with that title'))


# ---------------------------------------------------------------- read_norm
class ReadNormTests(unittest.TestCase):
    def test_carries_book_and_flags(self):
        ws = Workspace()
        b = ws.book('Lonesome Dove', 'Larry McMurtry')
        r = ws.read('Lonesome Dove · 2026', b, started='2026-10-04', estimated=True, edition='e1', inferred=True, pages_read=None, notes='hi')
        rn = gs.read_norm(ws.n.retrieve_page(r))
        self.assertEqual(rn['book'], b)
        self.assertTrue(rn['dates_estimated'])
        self.assertEqual(rn['edition'], ['e1'])
        self.assertTrue(rn['edition_inferred'])
        self.assertIsNone(rn['pages_read'])
        self.assertEqual(rn['notes'], 'hi')
        self.assertIsNone(rn['outcome'])


# ---------------------------------------------------------------- rules (step 1: log rows and Started)
class StartedRuleTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.item = started_item('ReadStatus100', 'Sun, 04 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')

    def test_started_fills_blank(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book)
        self.ws.sync([self.item])
        up = self.ws.n.updates(r)
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0]['Started']['date']['start'], '2026-10-04')
        self.assertFalse(up[0]['Dates estimated']['checkbox'])
        self.assertIn('from Goodreads 2026-10-17', _plain(up[0]['Notes']['rich_text']))
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)

    def test_started_replaces_estimated(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-01', estimated=True, notes='Reread.')
        self.ws.sync([self.item])
        up = self.ws.n.updates(r)
        self.assertEqual(up[0]['Started']['date']['start'], '2026-10-04')
        notes = _plain(up[0]['Notes']['rich_text'])
        self.assertTrue(notes.startswith('Reread.'))
        self.assertIn('estimated 2026-10-01', notes)
        self.assertIn('from Goodreads', notes)

    def test_started_confirmed_left_alone(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-01', estimated=False)
        self.ws.sync([self.item])
        self.assertEqual(self.ws.n.updates(r), [])
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)  # the Started event is still logged


class LogRowTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Fundamentals of Software Architecture', 'Mark Richards')
        self.read = self.ws.read('Fundamentals of Software Architecture · 2026', self.book, started='2026-10-15')

    def test_progress_row(self):
        self.ws.sync([LATE_ITEM])
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual(len(rows), 1)
        p = rows[0]
        self.assertEqual(p['Read']['relation'][0]['id'], self.read)
        self.assertEqual((p['Page']['number'], p['Of pages']['number'], p['Percent']['number']), (63, 869, 7.2))
        self.assertEqual(p['Kind']['select']['name'], 'Progress')
        self.assertEqual(_plain(p['Goodreads id']['rich_text']), 'UserStatus9')
        self.assertTrue(_plain(p['Name']['title']).endswith('· 2026-10-16'))

    def test_rerun_is_idempotent(self):
        self.ws.sync([LATE_ITEM])
        self.ws.sync([LATE_ITEM])  # fresh state: dedupe must come from Notion, not state.json
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)

    def test_secondary_key_blocks_a_backfill_duplicate(self):
        # the same event is already in the log under a Backfill id: same Read, Kind, Eastern date and Page
        self.ws.log('Backfill:FSA:2026-10-16:p63', self.read, self.book, 'Progress', '2026-10-16', page=63)
        self.ws.sync([LATE_ITEM])
        self.assertEqual(self.ws.n.creates(LOG_DS), [])

    def test_secondary_key_needs_the_same_page(self):
        self.ws.log('Backfill:FSA:2026-10-16:p60', self.read, self.book, 'Progress', '2026-10-16', page=60)
        self.ws.sync([LATE_ITEM])
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)

    def test_dry_run_writes_nothing_but_checks_the_log(self):
        self.ws.log('UserStatus9', self.read, self.book, 'Progress', '2026-10-16T02:30:00-04:00', page=63)
        report, _ = self.ws.sync([LATE_ITEM], dry_run=True)
        self.assertEqual(self.ws.n.writes, [])  # no log row, no Sync run row
        self.assertEqual(report['written'], 0)
        self.assertEqual(report['already'], 1)

    def test_wishlisted_event_is_not_a_log_row(self):
        self.ws.book('Oroonoko', 'Aphra Behn')
        self.ws.sync([WTR_ITEM])
        self.assertEqual(self.ws.n.creates(LOG_DS), [])


class CacheTests(unittest.TestCase):
    def test_stale_book_cache_entry_dropped(self):
        ws = Workspace()
        b = ws.book('Lonesome Dove', 'Larry McMurtry')
        ws.read('Lonesome Dove · 2026', b)
        state = {'book_cache': {'56346987': 'trashed-after-a-merge'}, 'runs': []}
        ws.sync([SERIES_ITEM], state=state)
        self.assertEqual(state['book_cache'].get('56346987'), b)
        self.assertEqual(len(ws.n.creates(LOG_DS)), 1)


def shelf_item(t, author, added='Fri, 09 Oct 2026 19:04:19 -0700', read_at='', book_id='1', review='5001', pages='300'):
    it = rss_item(f'https://www.goodreads.com/review/show/{review}?utm_medium=api', added, t, '', link=f'https://www.goodreads.com/review/show/{review}')
    it.update({'author_name': author, 'user_date_added': added, 'user_read_at': read_at, 'book_id': book_id, 'num_pages': pages})
    return it


def sync_run_row(ws, asked, newest=None, oldest=None):
    return ws.question('Sync run', f'Sync run {asked}', 'run:' + asked, status='Done', asked=asked,
                       event={'at': asked, 'window': {'oldest': oldest, 'newest': newest, 'n': 9}})


class ReadingShelfTests(unittest.TestCase):
    """The currently-reading shelf, inside the fence."""

    def test_open_read_not_on_the_shelf_is_questioned(self):
        ws = Workspace()
        b1, b2 = ws.book('Lonesome Dove', 'Larry McMurtry'), ws.book('Middlemarch', 'George Eliot')
        ws.read('Lonesome Dove · 2026', b1, started='2026-10-04')
        r2 = ws.read('Middlemarch · 2026', b2, started='2026-10-01')
        report, _ = ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])
        qs = [(q['kind'], q['read']) for q in report['questions']]
        self.assertEqual(qs, [('Still reading', r2)])
        self.assertIn('Middlemarch · 2026', report['questions'][0]['question'])

    def test_read_opened_in_the_last_two_days_is_not_questioned(self):
        ws = Workspace()
        b2 = ws.book('Middlemarch', 'George Eliot')
        ws.read('Middlemarch · 2026', b2, started='2026-10-16')
        report, _ = ws.sync([], shelf=[])
        self.assertEqual(report['questions'], [])

    def test_shelf_item_with_no_open_read_creates_a_reread(self):
        ws = Workspace()
        b1 = ws.book('Lonesome Dove', 'Larry McMurtry')
        ws.read('Lonesome Dove · 2026', b1, started='2026-06-01', ended='2026-06-30', outcome='Finished', pages_read=858)
        report, _ = ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])
        new = ws.n.creates(READS_DS)
        self.assertEqual(len(new), 1)
        self.assertEqual((_plain(new[0]['Read']['title']), new[0]['Started']['date']['start'], new[0]['Dates estimated']['checkbox']), ('Lonesome Dove · 2026 (reread)', '2026-10-09', True))
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['book']), ('Edition', b1))
        rows = ws.n.creates(LOG_DS)
        self.assertEqual((len(rows), _plain(rows[0]['Goodreads id']['rich_text'])), (1, 'Shelf5001:started:2026-10-09'))

    def test_shelf_item_with_an_open_read_recovers_a_started_row(self):
        ws = Workspace()
        b1 = ws.book('Lonesome Dove', 'Larry McMurtry')
        r = ws.read('Lonesome Dove · 2026', b1)  # opened by chat, no Started
        ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])
        rows = ws.n.creates(LOG_DS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(_plain(rows[0]['Goodreads id']['rich_text']), 'Shelf5001:started:2026-10-09')
        self.assertEqual(rows[0]['Kind']['select']['name'], 'Started')
        up = ws.n.updates(r)[0]  # a shelf date is a guess: Started filled, Dates estimated stays ✓
        self.assertEqual(up['Started']['date']['start'], '2026-10-09')
        self.assertTrue(up['Dates estimated']['checkbox'])
        ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])  # night after night: no second row
        self.assertEqual(len(ws.n.creates(LOG_DS)), 1)

    def test_shelf_start_is_not_logged_when_the_read_already_has_a_started_row(self):
        ws = Workspace()
        b1 = ws.book('Lonesome Dove', 'Larry McMurtry')
        r = ws.read('Lonesome Dove · 2026 (reread)', b1, started='2026-10-04')
        ws.log('Backfill:LonesomeDove:2026-10-04:started', r, b1, 'Started', '2026-10-04')
        report, _ = ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])  # shelved 2026-10-09, the stray re-shelve
        self.assertEqual(ws.n.creates(LOG_DS), [])
        self.assertEqual(ws.n.updates(r), [])
        self.assertEqual(report['already'], 1)

    def test_shelf_date_never_replaces_a_feed_started(self):
        ws = Workspace()
        b1 = ws.book('Lonesome Dove', 'Larry McMurtry')
        r = ws.read('Lonesome Dove · 2026', b1, started='2026-10-04', estimated=True)
        ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])
        self.assertEqual(ws.n.updates(r), [])

    def test_unmatched_shelf_item_is_questioned(self):
        ws = Workspace()
        report, _ = ws.sync([], shelf=[shelf_item('A Book Notion Lacks', 'Nobody', book_id='7')])
        self.assertEqual(report['questions'][0]['kind'], 'Unmatched book')


class FenceTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Fundamentals of Software Architecture', 'Mark Richards')
        self.read = self.ws.read('Fundamentals of Software Architecture · 2026', self.book, started='2026-10-15')

    def test_first_run_takes_the_whole_feed(self):
        report, _ = self.ws.sync([LATE_ITEM])
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)
        self.assertIsNone(report['watermark'])

    def test_events_before_the_watermark_are_ignored(self):
        sync_run_row(self.ws, '2026-10-20T23:45:00-04:00')  # watermark = 2026-10-18T23:45 Eastern
        report, _ = self.ws.sync([LATE_ITEM], now='2026-10-21T23:45:00-04:00')  # LATE_ITEM is 2026-10-16
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        self.assertEqual(report['watermark'], '2026-10-18T23:45:00-04:00')
        self.assertEqual(report['fenced_out'], 1)

    def test_events_inside_the_48h_margin_are_taken(self):
        sync_run_row(self.ws, '2026-10-17T23:45:00-04:00')  # watermark = 2026-10-15T23:45 Eastern; LATE_ITEM is 02:30 on the 16th
        self.ws.sync([LATE_ITEM], now='2026-10-18T23:45:00-04:00')
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)

    def test_since_overrides_the_watermark(self):
        sync_run_row(self.ws, '2026-10-20T23:45:00-04:00')
        self.ws.sync([LATE_ITEM], now='2026-10-21T23:45:00-04:00', since='2026-10-01')
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)

    def test_run_row_records_window_and_watermark(self):
        sync_run_row(self.ws, '2026-10-15T23:45:00-04:00', newest='2026-10-15T20:00:00-04:00')
        self.ws.sync([LATE_ITEM, FINISHED_ITEM], now='2026-10-16T23:45:00-04:00')
        run = [r for r in self.ws.queue_rows(kind='Sync run') if r['asked'].startswith('2026-10-16')][0]
        self.assertEqual(run['event']['window'], {'oldest': '2026-10-15T05:29:00-07:00', 'newest': '2026-10-15T23:30:00-07:00', 'n': 2})
        self.assertEqual(run['event']['watermark'], '2026-10-13T23:45:00-04:00')


class ReadShelfTests(unittest.TestCase):
    """The read and did-not-finish shelves recover a Finished / DNF the feed aged out, inside the fence only."""

    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Release It!', 'Michael T. Nygard')
        sync_run_row(self.ws, '2026-10-14T23:45:00-04:00')  # watermark = 2026-10-12T23:45 Eastern
        self.now = '2026-10-16T23:45:00-04:00'

    def item(self, added='Thu, 15 Oct 2026 05:29:00 -0700', read_at='Thu, 15 Oct 2026 00:00:00 +0000', review='8984202464'):
        return shelf_item('Release It!: Design and Deploy Production-Ready Software', 'Michael T. Nygard', added=added, read_at=read_at, book_id='38733031', review=review)

    def test_item_before_the_watermark_is_never_compared(self):
        self.ws.read('Release It! · 2023', self.book, started='2023-01-01', ended='2023-02-01', outcome='Finished', pages_read=300)
        report, _ = self.ws.sync([], read_shelf=[self.item(added='Sat, 03 Oct 2026 05:29:00 -0700', read_at='Sat, 03 Oct 2026 00:00:00 +0000')], now=self.now)
        self.assertEqual(report['questions'], [])
        self.assertEqual(self.ws.n.creates(LOG_DS), [])

    def test_item_after_the_watermark_with_no_read_is_questioned(self):
        report, _ = self.ws.sync([], read_shelf=[self.item()], now=self.now)
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['book']), ('Finish date', self.book))
        self.assertEqual(q['event']['guid'], 'Shelf8984202464:finished:2026-10-15')
        self.assertEqual(self.ws.n.creates(LOG_DS), [])

    def test_item_whose_book_has_an_open_read_logs_the_finish(self):
        r = self.ws.read('Release It! · 2026', self.book, started='2026-09-29')
        self.ws.sync([], read_shelf=[self.item()], now=self.now)
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['Kind']['select']['name'], rows[0]['Read']['relation'][0]['id'], rows[0]['When']['date']['start']), ('Finished', r, '2026-10-15'))

    def test_item_agreeing_with_a_closed_read_attaches_quietly(self):
        r = self.ws.read('Release It! · 2026', self.book, started='2026-09-29', ended='2026-10-15', outcome='Finished', pages_read=568)
        report, _ = self.ws.sync([], read_shelf=[self.item()], now=self.now)
        self.assertEqual(report['questions'], [])
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual((len(rows), rows[0]['Read']['relation'][0]['id']), (1, r))
        self.assertEqual(self.ws.n.updates(r), [])  # never edits a closed Read

    def test_item_disagreeing_with_a_closed_read_is_questioned(self):
        r = self.ws.read('Release It! · 2026', self.book, started='2026-09-29', ended='2026-10-10', outcome='Finished', pages_read=568)
        report, _ = self.ws.sync([], read_shelf=[self.item()], now=self.now)
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['read']), ('Finish date', r))
        self.assertIn('2026-10-10', q['proposed'])
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        self.assertEqual(self.ws.n.updates(r), [])

    def test_feed_finish_and_shelf_finish_are_one_row(self):
        self.ws.read('Release It! · 2026', self.book, started='2026-09-29')
        self.ws.sync([FINISHED_ITEM], read_shelf=[self.item()], now=self.now)
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(_plain(rows[0]['Goodreads id']['rich_text']), 'ReadStatus10')  # the feed's own event wins

    def test_dnf_shelf_item_logs_a_dnf(self):
        b = self.ws.book('The Cauldron: The Making of the Modern Middle East', 'Simon Sebag Montefiore')
        r = self.ws.read('The Cauldron · 2026', b, started='2026-10-10')
        it = shelf_item('The Cauldron: The Making of the Modern Middle East', 'Simon Sebag Montefiore', added='Fri, 16 Oct 2026 19:18:50 -0700', read_at='', book_id='241861256', review='8529215161')
        self.ws.sync([], dnf_shelf=[it], now=self.now)
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual((rows[0]['Kind']['select']['name'], rows[0]['Read']['relation'][0]['id'], rows[0]['When']['date']['start']), ('DNF', r, '2026-10-16'))
        self.assertEqual(_plain(rows[0]['Goodreads id']['rich_text']), 'Shelf8529215161:dnf:2026-10-16')


class GapTests(unittest.TestCase):
    def test_gap_when_oldest_item_is_newer_than_last_newest(self):
        ws = Workspace()
        sync_run_row(ws, '2026-10-14T23:45:00-04:00', newest='2026-10-14T20:00:00-04:00')
        report, _ = ws.sync([FINISHED_ITEM, LATE_ITEM], now='2026-10-16T23:45:00-04:00')  # oldest 2026-10-15 05:29 PT > 2026-10-14 20:00 ET
        gaps = [q for q in report['questions'] if q['kind'] == 'Gap']
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['key'], 'gap:2026-10-14T20:00:00-04:00')
        self.assertTrue(gaps[0]['default_applied'])
        self.assertIn('2026-10-15', gaps[0]['question'])

    def test_no_gap_when_the_window_overlaps(self):
        ws = Workspace()
        sync_run_row(ws, '2026-10-15T23:45:00-04:00', newest='2026-10-15T20:00:00-04:00')
        report, _ = ws.sync([FINISHED_ITEM, LATE_ITEM], now='2026-10-16T23:45:00-04:00')
        self.assertEqual([q for q in report['questions'] if q['kind'] == 'Gap'], [])

    def test_no_gap_on_the_first_run(self):
        ws = Workspace()
        report, _ = ws.sync([FINISHED_ITEM, LATE_ITEM])
        self.assertEqual([q for q in report['questions'] if q['kind'] == 'Gap'], [])


class ArchiveTests(unittest.TestCase):
    def test_archive_appends_by_guid(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            n1 = gs.archive_items(Path(d), [PAGE_ITEM, PCT_ITEM], '2026-10-16')
            n2 = gs.archive_items(Path(d), [PCT_ITEM, NOTE_ITEM], '2026-10-17')
            self.assertEqual((n1, n2), (2, 1))
            lines = [json.loads(l) for f in sorted(Path(d).glob('*.jsonl')) for l in f.read_text().splitlines()]
            self.assertEqual([l['guid'] for l in lines], ['UserStatus1', 'UserStatus2', 'UserStatus3'])
            self.assertEqual(sorted(p.name for p in Path(d).glob('*.jsonl')), ['2026-10-16.jsonl', '2026-10-17.jsonl'])
            self.assertEqual(lines[0]['description'], PAGE_ITEM['description'])


# ---------------------------------------------------------------- backfill --apply dedupe
class BackfillApplyTests(unittest.TestCase):
    def test_backfill_row_blocks_timeline_duplicate(self):
        import backfill
        ws = Workspace()
        b = ws.book('Lonesome Dove', 'Larry McMurtry')
        r = ws.read('Lonesome Dove · 2026 (reread)', b, started='2026-10-04')
        ws.log('Backfill:LonesomeDove:2026-10-14:p161', r, b, 'Progress', '2026-10-14', page=161)
        ev = {'kind': 'progress', 'title': 'Lonesome Dove', 'author': None, 'gr_book_id': '56346987', 'guid': 'Timeline7521001057:9', 'at': '2026-10-14',
              'raw': 'October 14, 2026 – page 161 16.7%', 'note': None, 'page': 161, 'total': None, 'percent': 16.7}
        ev2 = dict(ev, guid='Timeline7521001057:10', at='2026-10-15', page=180, raw='October 15, 2026 – page 180')
        plan = {'log_rows': [{'read': r, 'read_title': 'x', 'props': gs.log_props(ev, {'id': b, 'title': 'Lonesome Dove'}, {'id': r})},
                             {'read': r, 'read_title': 'x', 'props': gs.log_props(ev2, {'id': b, 'title': 'Lonesome Dove'}, {'id': r})}],
                'started_updates': []}
        n = backfill.apply_plan(plan, ws.n, LOG_DS, done={'rows': [], 'started': []}, dry_run=False)
        self.assertEqual(n, 1)
        self.assertEqual([_plain(p['Goodreads id']['rich_text']) for p in ws.n.creates(LOG_DS)], ['Timeline7521001057:10'])
        # a second apply of the same plan writes nothing: the new row is now known by its Goodreads id
        self.assertEqual(backfill.apply_plan(plan, ws.n, LOG_DS, done={'rows': [], 'started': []}, dry_run=False), 0)

    def test_backfill_percent_one_decimal(self):
        import backfill
        evs = backfill.parse_rows(['October 4, 2026 – page 45 4.67%', 'October 5, 2026 – 12.345%'])
        self.assertEqual([e['percent'] for e in evs], [4.7, 12.3])



# ---------------------------------------------------------------- offline replay of the live fixtures
class OfflineReplayTests(unittest.TestCase):
    @unittest.skipUnless((FIX / 'live_updates.xml').exists() and (FIX / 'live_shelf_currently-reading_1.xml').exists(), 'live fixtures not present')
    def test_live_fixtures_against_raw_pull_match_expected_plan(self):
        raw = HERE.parent / 'data' / 'raw'
        lib = gs.Library(None)
        lib.load_raw(raw)
        items = gs.rss_items((FIX / 'live_updates.xml').read_bytes())
        shelf = gs.rss_items((FIX / 'live_shelf_currently-reading_1.xml').read_bytes())
        read_shelf = gs.rss_items((FIX / 'live_shelf_read_1.xml').read_bytes()) if (FIX / 'live_shelf_read_1.xml').exists() else []
        dnf_shelf = gs.rss_items((FIX / 'live_shelf_did-not-finish_1.xml').read_bytes()) if (FIX / 'live_shelf_did-not-finish_1.xml').exists() else []
        shelves = {'currently-reading': shelf, 'read': read_shelf, 'did-not-finish': dnf_shelf}
        report = gs.run_sync(None, items, shelves, {'book_cache': {}, 'runs': []}, offline_lib=lib, now='2026-10-17T09:00:00-04:00')
        expected = json.loads((FIX / 'expected_live.json').read_text(encoding='utf-8'))
        self.assertEqual(report['plan'], expected['plan'])
        self.assertEqual([(q['kind'], q['key']) for q in report['questions']], [tuple(x) for x in expected['questions']])


# ---------------------------------------------------------------- the Sync queue (step 2)
class QueueSchemaTests(unittest.TestCase):
    def test_schema_has_the_agreed_properties(self):
        props = gs.queue_properties()
        for name in ('Question', 'Kind', 'Book', 'Read', 'Options', 'Proposed', 'Default applied', 'Answer', 'Confirm', 'Status', 'Asked', 'Resolved', 'Key', 'Event', 'Goodreads id'):
            self.assertIn(name, props)
        self.assertEqual(props['Book']['relation']['data_source_id'], BOOKS_DS)
        self.assertEqual(props['Read']['relation']['data_source_id'], READS_DS)
        kinds = {o['name'] for o in props['Kind']['select']['options']}
        self.assertTrue({'Edition', 'Pages read', 'Reread or reopen', 'Unmatched book', 'No open Read', 'Still reading', 'Finish date', 'Gap', 'Sync run'} <= kinds)
        self.assertEqual([o['name'] for o in props['Status']['select']['options']], ['Open', 'Answered', 'Dismissed', 'Done'])

    def test_init_queue_creates_the_database_and_reports_its_id(self):
        n = FakeNotion()
        ds = gs.init_queue(n, 'parent-page')
        self.assertEqual(n.databases[0]['parent'], {'type': 'page_id', 'page_id': 'parent-page'})
        self.assertEqual(n.databases[0]['title'], 'Sync queue')
        self.assertTrue(ds)


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.read = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')

    def test_unmatched_event_becomes_an_open_question(self):
        item = progress_item('UserStatus200', 'Mon, 12 Oct 2026 21:00:00 -0400', '999', 'A Title Notion Lacks', 10, 200)
        report, _ = self.ws.sync([item])
        rows = self.ws.queue_rows(kind='Unmatched book')
        self.assertEqual(len(rows), 1)
        q = rows[0]
        self.assertEqual((q['status'], q['guid'], q['default_applied']), ('Open', 'UserStatus200', False))
        self.assertEqual(q['event']['title'], 'A Title Notion Lacks')
        self.assertIn('A Title Notion Lacks', q['question'])
        self.assertEqual(q['asked'][:10], '2026-10-17')
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        self.assertEqual(len(report['open_questions']), 1)
        self.ws.sync([item])  # the same event again: one row, not two
        self.assertEqual(len(self.ws.queue_rows(kind='Unmatched book')), 1)

    def test_ambiguous_match_lists_the_candidates(self):
        self.ws.book('Stalin: Waiting for Hitler', 'Stephen Kotkin')
        self.ws.book('Stalin: Paradoxes of Power', 'Stephen Kotkin')
        item = progress_item('UserStatus201', 'Mon, 12 Oct 2026 21:00:00 -0400', '998', 'Stalin', 10, 900)
        self.ws.sync([item])
        q = self.ws.queue_rows(kind='Unmatched book')[0]
        self.assertIn('Stalin: Waiting for Hitler', q['options'])
        self.assertIn('Stalin: Paradoxes of Power', q['options'])

    def test_event_with_no_read_to_land_on_is_queued(self):
        # progress dated before the Book's only Read began: history that fits no Read (a reread is only >14 days after a close)
        b2 = self.ws.book('Middlemarch', 'George Eliot')
        self.ws.read('Middlemarch · 2024', b2, started='2024-01-01', ended='2024-02-01', outcome='Finished', pages_read=800)
        item = progress_item('UserStatus202', 'Wed, 20 Dec 2023 21:00:00 -0500', '19089', 'Middlemarch', 10, 900)
        self.ws.sync([item])
        q = self.ws.queue_rows(kind='No open Read')[0]
        self.assertEqual((q['status'], q['book']), ('Open', b2))
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        self.assertEqual(self.ws.n.creates(READS_DS), [])

    def test_pending_event_is_retried_and_lands_once_the_read_exists(self):
        ev = gs.parse_update(progress_item('UserStatus203', 'Mon, 12 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove', 10, 964))
        row = self.ws.question('No open Read', 'Progress on Lonesome Dove, but no open Read', 'event:UserStatus203', event=ev, guid='UserStatus203', book=self.book)
        self.ws.sync([])  # no feed items at all: the queue alone drives the write
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Answered')
        self.assertTrue(q['answer'].startswith('auto:'))
        self.assertEqual(q['resolved'], '2026-10-17')

    def test_answer_naming_the_book_is_applied(self):
        ev = gs.parse_update(progress_item('UserStatus204', 'Mon, 12 Oct 2026 21:00:00 -0400', '777', 'Lonesome Dove Unabridged Special', 20, 964))
        row = self.ws.question('Unmatched book', 'Which Book?', 'event:UserStatus204', event=ev, guid='UserStatus204', answer='Lonesome Dove')
        _, state = self.ws.sync([])
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Answered')
        self.assertEqual(state['book_cache'].get('777'), self.book)

    def test_answer_that_cannot_be_applied_stays_open(self):
        ev = gs.parse_update(progress_item('UserStatus205', 'Mon, 12 Oct 2026 21:00:00 -0400', '777', 'Nothing Like It', 20, 964))
        row = self.ws.question('Unmatched book', 'Which Book?', 'event:UserStatus205', event=ev, guid='UserStatus205', answer='Still Nothing')
        self.ws.sync([])
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Open')
        self.assertIn('could not apply', q['proposed'])

    def test_drop_answer_dismisses(self):
        ev = gs.parse_update(progress_item('UserStatus206', 'Mon, 12 Oct 2026 21:00:00 -0400', '777', 'Nothing Like It', 20, 964))
        row = self.ws.question('Unmatched book', 'Which Book?', 'event:UserStatus206', event=ev, guid='UserStatus206', answer='drop')
        self.ws.sync([])
        self.assertEqual(gs.queue_norm(self.ws.n.retrieve_page(row))['status'], 'Dismissed')
        self.assertEqual(self.ws.n.creates(LOG_DS), [])

    def test_confirm_marks_a_question_answered_with_the_default_kept(self):
        row = self.ws.question('Gap', 'Page updates between a and b may be missing', 'gap:a', confirm=True, default_applied=True, proposed='noted')
        self.ws.sync([])
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual((q['status'], q['resolved']), ('Answered', '2026-10-17'))

    def test_unanswered_question_stays_open(self):
        row = self.ws.question('Gap', 'Page updates between a and b may be missing', 'gap:b', default_applied=True)
        report, _ = self.ws.sync([])
        self.assertEqual(gs.queue_norm(self.ws.n.retrieve_page(row))['status'], 'Open')
        self.assertEqual([q['key'] for q in report['open_questions']], ['gap:b'])

    def test_sync_run_row_is_the_watermark(self):
        self.assertIsNone(gs.SyncQueue(gs.Store(self.ws.n)).last_run())
        self.ws.sync([LATE_ITEM], now='2026-10-16T23:45:00-04:00')
        self.ws.sync([LATE_ITEM], now='2026-10-17T23:45:00-04:00')
        runs = self.ws.queue_rows(kind='Sync run')
        self.assertEqual(len(runs), 2)
        last = gs.SyncQueue(gs.Store(self.ws.n)).last_run()
        self.assertEqual(last['asked'], '2026-10-17T23:45:00-04:00')
        self.assertEqual(last['status'], 'Done')
        self.assertEqual(last['event']['new'], 1)

    def test_dry_run_records_no_run_and_asks_nothing(self):
        item = progress_item('UserStatus207', 'Mon, 12 Oct 2026 21:00:00 -0400', '999', 'A Title Notion Lacks', 10, 200)
        report, _ = self.ws.sync([item], dry_run=True)
        self.assertEqual(self.ws.n.writes, [])
        self.assertEqual(len(report['questions']), 1)  # the question is in the plan, not in Notion

    def test_offline_run_reports_questions_without_a_queue(self):
        lib = small_library()
        item = progress_item('UserStatus208', 'Mon, 12 Oct 2026 21:00:00 -0400', '999', 'A Title Notion Lacks', 10, 200)
        report = gs.run_sync(None, [item], {}, {'book_cache': {}, 'runs': []}, offline_lib=lib, now='2026-10-17T09:00:00-04:00')
        self.assertEqual(report['questions'][0]['kind'], 'Unmatched book')
        self.assertEqual(report['open_questions'], [])


# ---------------------------------------------------------------- step 4: Reads are created, closed and reopened
def finished_item(guid, pub, gr_id, title_text, author='Larry McMurtry'):
    return rss_item(guid, pub, f"Dan finished reading '{title_text}'",
                    f'Dan finished reading <a class="bookTitle" href="/book/show/{gr_id}-x">{title_text}</a> <span class="by">by</span> '
                    f'<a class="authorName" href="/author/show/1.x">{author}</a>', link='https://www.goodreads.com/review/show/1')


def dnf_item(guid, pub, gr_id, title_text, author='Larry McMurtry'):
    return rss_item(guid, pub, f"Dan did not finish '{title_text}'",
                    f'Dan did not finish <a class="bookTitle" href="/book/show/{gr_id}-x">{title_text}</a> <span class="by">by</span> '
                    f'<a class="authorName" href="/author/show/1.x">{author}</a>', link='https://www.goodreads.com/review/show/1')


def notes_of(ws, read):
    return _plain(ws.n.prop(read, 'Notes')['rich_text'])


class CloseTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.fin = finished_item('ReadStatus300', 'Thu, 15 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')

    def test_finished_closes_the_open_read_and_asks_for_pages(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        report, _ = self.ws.sync([self.fin])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Ended']['date']['start'], p['Outcome']['select']['name'], p['Pages read']['number']), ('2026-10-15', 'Finished', None))
        self.assertIn('Closed from Goodreads 2026-10-17', notes_of(self.ws, r))
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)
        q = [q for q in report['questions'] if q['kind'] == 'Pages read'][0]
        self.assertEqual((q['read'], q['default_applied'], q['key']), (r, True, f'pages:{r}'))
        self.assertIn('Pages read blank', q['proposed'])
        self.assertIn('2026-10-15', q['question'])

    def test_dnf_closes_with_the_last_logged_page(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        self.ws.log('UserStatus1', r, self.book, 'Progress', '2026-10-08', page=75)
        self.ws.log('UserStatus2', r, self.book, 'Progress', '2026-10-12', page=125)
        self.ws.sync([dnf_item('ReadStatus301', 'Thu, 15 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Outcome']['select']['name'], p['Pages read']['number'], p['Ended']['date']['start']), ('DNF', 125, '2026-10-15'))
        self.assertIn('Closed from Goodreads', notes_of(self.ws, r))

    def test_read_with_dans_pages_read_is_closed_and_his_pages_kept(self):
        # runbook decision 2026-10-27: Dan's Pages read never blocks a Goodreads finish, and is never overwritten
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', pages_read=400)
        report, _ = self.ws.sync([self.fin])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Ended']['date']['start'], p['Outcome']['select']['name'], p['Pages read']['number']), ('2026-10-15', 'Finished', 400))
        self.assertIn('your Pages read 400 kept', notes_of(self.ws, r))
        self.assertEqual([q for q in report['questions'] if q['kind'] in ('Finish date', 'Pages read')], [])  # nothing left to ask
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)  # the event itself is logged

    def test_dnf_with_dans_pages_read_keeps_his_figure(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', pages_read=210)
        self.ws.log('UserStatus1', r, self.book, 'Progress', '2026-10-12', page=125)
        self.ws.sync([dnf_item('ReadStatus301', 'Thu, 15 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Outcome']['select']['name'], p['Pages read']['number']), ('DNF', 210))

    def test_feed_then_shelf_finish_with_dans_pages_closes_once_and_asks_nothing(self):
        # the Uncovering Dinosaur Behavior case: feed finish one night, the read-shelf copy of it on later nights
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', pages_read=400)
        self.ws.sync([self.fin])
        shelf = [shelf_item('Lonesome Dove', 'Larry McMurtry', added='Thu, 15 Oct 2026 18:00:00 -0700', read_at='Thu, 15 Oct 2026 00:00:00 +0000', book_id='56346987', review='9001')]
        n = len(self.ws.n.updates(r))
        for night in ('2026-10-18T23:45:00-04:00', '2026-10-20T23:45:00-04:00'):
            report, _ = self.ws.sync([], read_shelf=shelf, now=night)
            self.assertEqual([q for q in report['questions'] if q['kind'] == 'Finish date'], [])
        self.assertEqual(len(self.ws.n.updates(r)), n)  # the closed Read is not touched again
        self.assertEqual(self.ws.n.pages[r]['properties']['Pages read']['number'], 400)


    def test_dans_ended_date_is_kept(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', ended='2026-10-14')
        self.ws.sync([self.fin])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Ended']['date']['start'], p['Outcome']['select']['name']), ('2026-10-14', 'Finished'))

    def test_rerun_after_a_close_changes_nothing(self):
        self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        self.ws.sync([self.fin])
        n = len(self.ws.n.writes)
        self.ws.sync([self.fin])
        self.assertEqual(len(self.ws.n.writes), n + 1)  # only the second run's own Sync run row
        self.assertEqual(self.ws.n.writes[-1][2]['Kind']['select']['name'], 'Sync run')

    def test_stray_finished_followed_by_progress_is_skipped(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        fin = finished_item('ReadStatus302', 'Fri, 09 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')
        prog = progress_item('UserStatus303', 'Sun, 11 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove', 114, 964)
        report, _ = self.ws.sync([fin, prog])
        p = self.ws.n.pages[r]['properties']
        self.assertIsNone(p['Outcome']['select'])
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual([x['Kind']['select']['name'] for x in rows], ['Progress'])
        self.assertIn('Stray Finished from Goodreads 2026-10-09 skipped', notes_of(self.ws, r))
        self.assertEqual(report['questions'], [])
        self.ws.sync([fin, prog])  # the same feed again: no second note, no new rows
        self.assertEqual(notes_of(self.ws, r).count('Stray Finished'), 1)
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)


class SettledEventTests(unittest.TestCase):
    """A Goodreads event Dan has answered or dropped is never asked about again, under either of its ids (2026-10-27)."""

    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Release It!', 'Michael T. Nygard')
        sync_run_row(self.ws, '2026-10-14T23:45:00-04:00')
        self.now = '2026-10-16T23:45:00-04:00'
        self.shelf = [shelf_item('Release It!: Design and Deploy Production-Ready Software', 'Michael T. Nygard', added='Thu, 15 Oct 2026 05:29:00 -0700',
                                 read_at='Thu, 15 Oct 2026 00:00:00 +0000', book_id='38733031', review='8984202464')]

    def test_dropped_shelf_finish_is_not_asked_again(self):
        report, _ = self.ws.sync([], read_shelf=self.shelf, now=self.now)
        row = self.ws.queue_rows(kind='Finish date')[0]
        self.ws.n.update_page(row['id'], {'Status': {'select': {'name': 'Dismissed'}}})
        report, _ = self.ws.sync([], read_shelf=self.shelf, now='2026-10-17T23:45:00-04:00')
        self.assertEqual([q for q in report['questions'] if q['kind'] == 'Finish date'], [])
        self.assertEqual(len(self.ws.queue_rows(kind='Finish date')), 1)

    def test_same_finish_under_the_feed_id_counts_as_answered(self):
        ev = gs.parse_update(FINISHED_ITEM)
        self.ws.question('Finish date', 'old question', 'event:' + ev['guid'], status='Answered', event=dict(ev, at='2026-10-15T08:00:00-04:00'), book=self.book)
        report, _ = self.ws.sync([], read_shelf=self.shelf, now=self.now)
        self.assertEqual([q for q in report['questions'] if q['kind'] == 'Finish date'], [])



class ReopenTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.prog = progress_item('UserStatus310', 'Mon, 12 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove', 125, 964)

    def test_progress_within_14_days_of_a_sync_close_reopens(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', ended='2026-10-09', outcome='Finished', notes='Closed from Goodreads 2026-10-10')
        report, _ = self.ws.sync([self.prog])
        p = self.ws.n.pages[r]['properties']
        self.assertIsNone(p['Outcome']['select'])
        self.assertIsNone(p['Ended']['date'])
        self.assertIn('Reopened from Goodreads 2026-10-17: progress continued', notes_of(self.ws, r))
        self.assertEqual(self.ws.n.creates(LOG_DS)[0]['Read']['relation'][0]['id'], r)
        self.assertEqual(report['questions'], [])
        self.assertEqual(len(self.ws.n.creates(READS_DS)), 0)

    def test_reopening_a_sync_dnf_clears_its_pages_read(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', ended='2026-10-09', outcome='DNF', pages_read=85, notes='Closed from Goodreads 2026-10-10 (DNF at p.85)')
        self.ws.log('UserStatus1', r, self.book, 'Progress', '2026-10-09', page=85)
        self.ws.sync([self.prog])
        self.assertIsNone(self.ws.n.pages[r]['properties']['Pages read']['number'])

    def test_progress_after_a_dan_close_is_questioned(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-06-01', ended='2026-10-09', outcome='Finished', pages_read=858)
        report, _ = self.ws.sync([self.prog])
        self.assertEqual(self.ws.n.updates(r), [])
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['read'], q['default_applied']), ('Reread or reopen', r, False))
        self.assertIn('2026-10-09', q['question'])

    def test_answer_reopen(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-06-01', ended='2026-10-09', outcome='Finished', pages_read=858)
        ev = gs.parse_update(self.prog)
        row = self.ws.question('Reread or reopen', 'reread or reopen?', 'event:UserStatus310', event=ev, book=self.book, read=r, answer='reopen')
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertIsNone(p['Outcome']['select'])
        self.assertIn("Reopened by Dan's answer", notes_of(self.ws, r))
        self.assertEqual(self.ws.n.creates(LOG_DS)[0]['Read']['relation'][0]['id'], r)
        self.assertEqual(gs.queue_norm(self.ws.n.retrieve_page(row))['status'], 'Answered')

    def test_answer_reread(self):
        e1 = self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-06-01', ended='2026-10-09', outcome='Finished', pages_read=858, edition=e1)
        ev = gs.parse_update(self.prog)
        self.ws.question('Reread or reopen', 'reread or reopen?', 'event:UserStatus310', event=ev, book=self.book, read=r, answer='reread')
        report, _ = self.ws.sync([])
        self.assertEqual(self.ws.n.updates(r), [])
        new = self.ws.n.creates(READS_DS)
        self.assertEqual(len(new), 1)
        self.assertEqual(_plain(new[0]['Read']['title']), 'Lonesome Dove · 2026 (reread)')
        self.assertTrue(new[0]['Dates estimated']['checkbox'])
        self.assertEqual(new[0]['Edition']['relation'][0]['id'], e1)
        self.assertEqual([q['kind'] for q in report['questions']], ['Edition', 'Start page'])

    def test_more_than_14_days_is_a_reread(self):
        e1 = self.ws.edition('Lonesome Dove — S&S · Kindle', self.book, 'Kindle', 'Simon & Schuster')
        self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-06-01', ended='2026-06-30', outcome='Finished', pages_read=858, edition=e1)
        report, _ = self.ws.sync([self.prog])
        self.assertEqual(self.ws.n.updates(r), [])
        new = self.ws.n.creates(READS_DS)
        self.assertEqual(len(new), 1)
        self.assertEqual((new[0]['Started']['date']['start'], new[0]['Dates estimated']['checkbox']), ('2026-10-12', True))
        self.assertEqual((new[0]['Edition']['relation'][0]['id'], new[0]['Edition inferred']['checkbox']), (e1, True))  # the copy of the last Read
        self.assertIn('Created from Goodreads 2026-10-17', _plain(new[0]['Notes']['rich_text']))
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['default_applied']), ('Edition', True))
        self.assertIn('Kindle', q['proposed'])
        self.assertIn('Paper', q['options'])
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual([r['Kind']['select']['name'] for r in rows], ['Started', 'Progress'])  # the derived start, then the update


class CreateTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.start = started_item('ReadStatus320', 'Sun, 04 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')

    def test_started_creates_a_read_with_the_only_owned_copy(self):
        e1 = self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')
        self.ws.edition('Lonesome Dove — Old · Paper', self.book, 'Paper', 'Old', owned=False, disposed='2024-01-01')
        report, _ = self.ws.sync([self.start])
        new = self.ws.n.creates(READS_DS)
        self.assertEqual(len(new), 1)
        p = new[0]
        self.assertEqual(_plain(p['Read']['title']), 'Lonesome Dove · 2026')
        self.assertEqual((p['Started']['date']['start'], p['Dates estimated']['checkbox']), ('2026-10-04', False))
        self.assertEqual((p['Edition']['relation'][0]['id'], p['Edition inferred']['checkbox']), (e1, True))
        self.assertEqual(p['Book']['relation'][0]['id'], self.book)
        self.assertEqual(_plain(p['Notes']['rich_text']), 'Created from Goodreads 2026-10-17')
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['default_applied']), ('Edition', True))
        self.assertIn('Paper · Simon & Schuster', q['proposed'])
        self.assertIn('Which copy', q['question'])
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual((len(rows), rows[0]['Kind']['select']['name']), (1, 'Started'))

    def test_two_copies_and_no_history_leave_edition_blank(self):
        self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')
        self.ws.edition('Lonesome Dove — S&S · Kindle', self.book, 'Kindle', 'Simon & Schuster')
        report, _ = self.ws.sync([self.start])
        p = self.ws.n.creates(READS_DS)[0]
        self.assertEqual(p['Edition']['relation'], [])
        self.assertFalse(p['Edition inferred']['checkbox'])
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['default_applied']), ('Edition', False))
        self.assertIn('Kindle · Simon & Schuster', q['options'])
        self.assertIn('Paper · Simon & Schuster', q['options'])

    def test_two_copies_default_to_the_last_reads_copy(self):
        self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')
        e2 = self.ws.edition('Lonesome Dove — S&S · Kindle', self.book, 'Kindle', 'Simon & Schuster')
        self.ws.read('Lonesome Dove · 2025', self.book, started='2025-04-01', ended='2025-05-01', outcome='Finished', pages_read=858, edition=e2)
        self.ws.sync([self.start])
        p = self.ws.n.creates(READS_DS)[0]
        self.assertEqual(_plain(p['Read']['title']), 'Lonesome Dove · 2026')
        self.assertEqual(p['Edition']['relation'][0]['id'], e2)

    def test_no_copy_at_all_sets_format_read_from_the_last_read(self):
        self.ws.read('Lonesome Dove · 2025', self.book, started='2025-04-01', ended='2025-05-01', outcome='Finished', pages_read=858)
        self.ws.n.pages[list(self.ws.n.pages)[-1]]['properties']['Format read'] = {'select': {'name': 'Kindle'}}
        self.ws.sync([self.start])
        p = self.ws.n.creates(READS_DS)[0]
        self.assertEqual(p['Edition']['relation'], [])
        self.assertEqual(p['Format read']['select']['name'], 'Kindle')

    def test_shelf_start_creates_with_an_estimated_date(self):
        self.ws.sync([], shelf=[shelf_item('Lonesome Dove', 'Larry McMurtry', book_id='56346987')])
        p = self.ws.n.creates(READS_DS)[0]
        self.assertEqual((p['Started']['date']['start'], p['Dates estimated']['checkbox']), ('2026-10-09', True))
        self.assertIn('estimated', _plain(p['Notes']['rich_text']))

    def test_one_read_per_book_per_run_and_rerun(self):
        second = started_item('ReadStatus321', 'Sun, 04 Oct 2026 22:00:00 -0400', '56346987', 'Lonesome Dove')
        self.ws.sync([self.start, second])
        self.assertEqual(len(self.ws.n.creates(READS_DS)), 1)
        self.ws.sync([self.start, second])
        self.assertEqual(len(self.ws.n.creates(READS_DS)), 1)
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)  # same Read, Kind, date: one row

    def test_progress_with_no_read_at_all_creates_an_estimated_read(self):
        prog = progress_item('UserStatus322', 'Mon, 12 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove', 125, 964)
        self.ws.sync([prog])
        p = self.ws.n.creates(READS_DS)[0]
        self.assertEqual((p['Started']['date']['start'], p['Dates estimated']['checkbox']), ('2026-10-12', True))

    def test_finished_with_no_read_at_all_is_still_a_question(self):
        report, _ = self.ws.sync([finished_item('ReadStatus323', 'Thu, 15 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove')])
        self.assertEqual(self.ws.n.creates(READS_DS), [])
        self.assertEqual(report['questions'][0]['kind'], 'Finish date')

    def test_dry_run_plans_the_create_and_the_question(self):
        report, _ = self.ws.sync([self.start, progress_item('UserStatus324', 'Mon, 05 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove', 20, 964)], dry_run=True)
        self.assertEqual(self.ws.n.writes, [])
        self.assertEqual(report['errors'], [])  # the planned Read's placeholder id never reaches Notion
        self.assertEqual([(x['op'], x['ds']) for x in report['plan']], [('create', READS_DS), ('create', QUEUE_DS), ('create', LOG_DS), ('create', LOG_DS)])  # the Read, its question, its rows
        self.assertEqual(report['questions'][0]['kind'], 'Edition')


class StartPageTests(unittest.TestCase):
    """A Read opened by a page update has no Goodreads start: the sync logs one at page 1 and asks where Dan started (2026-12-09)."""

    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('The Lord of the Rings', 'J.R.R. Tolkien')
        self.ws.edition('The Lord of the Rings — HMH · Paper', self.book, 'Paper', 'HMH')
        self.ws.read('The Lord of the Rings · 2025', self.book, started='2025-01-07', ended='2025-02-19', outcome='Finished', pages_read=1500)
        self.prog = progress_item('UserStatus900', 'Mon, 07 Dec 2026 21:12:00 -0500', '33', 'The Lord of the Rings', 42, 1228)
        self.now = '2026-12-08T09:00:00-05:00'

    def started_rows(self):
        return [p for p in self.ws.n.pages.values() if p['ds'] == LOG_DS and (p['properties'].get('Kind') or {}).get('select', {}).get('name') == 'Started']

    def test_progress_on_a_reread_logs_a_start_at_page_1_and_asks(self):
        report, _ = self.ws.sync([self.prog], now=self.now)
        read = self.ws.n.creates(READS_DS)[0]
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual([r['Kind']['select']['name'] for r in rows], ['Started', 'Progress'])
        start = rows[0]
        self.assertEqual((start['Page']['number'], start['When']['date']['start']), (1, '2026-12-07'))
        self.assertEqual(_plain(start['Name']['title']), 'The Lord of the Rings · Started p.1 · 2026-12-07')
        self.assertTrue(_plain(start['Goodreads id']['rich_text']).startswith('Derived:'))
        self.assertEqual(read['Started']['date']['start'], '2026-12-07')
        q = [q for q in report['questions'] if q['kind'] == 'Start page'][0]
        self.assertTrue(q['default_applied'])
        self.assertIn('p. 42', q['question'])
        self.assertIn('front', q['options'])

    def test_a_rerun_adds_nothing(self):
        self.ws.sync([self.prog], now=self.now)
        self.ws.sync([self.prog], now=self.now)
        self.assertEqual(len(self.started_rows()), 1)
        self.assertEqual(len(self.ws.queue_rows(kind='Start page')), 1)

    def test_a_goodreads_start_needs_no_question(self):
        start = started_item('ReadStatus901', 'Mon, 07 Dec 2026 20:00:00 -0500', '33', 'The Lord of the Rings')
        report, _ = self.ws.sync([start, self.prog], now=self.now)
        self.assertNotIn('Start page', [q['kind'] for q in report['questions']])
        self.assertEqual(len(self.started_rows()), 1)

    def answer(self, text, confirm=False):
        self.ws.sync([self.prog], now=self.now)
        row = self.ws.queue_rows(kind='Start page')[0]
        self.ws.n.pages[row['id']]['properties']['Answer'] = {'rich_text': [{'text': {'content': text}, 'plain_text': text}]}
        self.ws.n.pages[row['id']]['properties']['Confirm'] = {'checkbox': confirm}
        self.ws.sync([], now='2026-12-09T09:00:00-05:00')
        return self.started_rows()[0]['properties'], gs.queue_norm(self.ws.n.retrieve_page(row['id']))

    def test_answer_front_matter_in_roman_numerals(self):
        props, row = self.answer('front xxiv')
        self.assertEqual((props['Page']['number'], props['Front matter']['number']), (1, 24))
        self.assertEqual((row['status'], row['proposed']), ('Answered', 'applied: started at p. 1 + 24 front-matter pages'))

    def test_answer_from_a_later_page(self):
        props, row = self.answer('from 120')
        self.assertEqual((props['Page']['number'], props['Front matter']['number']), (120, None))
        self.assertEqual(_plain(props['Name']['title']), 'The Lord of the Rings · Started p.120 · 2026-12-07')

    def test_confirm_keeps_page_1(self):
        props, row = self.answer('', confirm=True)
        self.assertEqual(props['Page']['number'], 1)
        self.assertEqual(row['status'], 'Answered')

    def test_a_bad_answer_is_noted_not_applied(self):
        props, row = self.answer('somewhere near the start')
        self.assertEqual(props['Page']['number'], 1)
        self.assertEqual(row['status'], 'Open')
        self.assertIn('could not apply', row['proposed'])

    def test_parse_start_answer(self):
        cases = {'1': (1, 0), '120': (120, 0), 'from p. 120': (120, 0), 'front 24': (1, 24), 'front matter xii': (1, 12),
                 'from 120, front 24': (120, 24), 'page 1 plus front xii': (1, 12), '0': None, 'hello': None}
        for a, want in cases.items():
            self.assertEqual(gs.parse_start_answer(a), want, a)


class EditionSignalTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.e1 = self.ws.edition('Lonesome Dove — S&S · Kindle', self.book, 'Kindle', 'Simon & Schuster')
        self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')

    def test_of_pages_change_on_an_open_read_is_a_question_only(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', edition=self.e1)
        self.ws.log('UserStatus1', r, self.book, 'Progress', '2026-10-08', page=75)
        self.ws.n.pages[list(self.ws.n.pages)[-1]]['properties']['Of pages'] = {'number': 964}
        prog = progress_item('UserStatus330', 'Mon, 12 Oct 2026 21:00:00 -0400', '99999999', 'Lonesome Dove', 130, 858)
        report, _ = self.ws.sync([prog])
        self.assertEqual(self.ws.n.updates(r), [])
        q = [q for q in report['questions'] if q['kind'] == 'Edition change'][0]
        self.assertEqual((q['read'], q['default_applied']), (r, True))
        self.assertIn('858', q['question'])
        self.assertIn('964', q['question'])
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)
        self.assertEqual(self.ws.n.creates(LOG_DS)[0]['Of pages']['number'], 858)

    def test_same_work_under_two_goodreads_ids_across_two_reads(self):
        r1 = self.ws.read('Lonesome Dove · 2025', self.book, started='2025-04-01', ended='2025-05-01', outcome='Finished', pages_read=858, edition=self.e1)
        self.ws.log('UserStatus1', r1, self.book, 'Progress', '2025-04-10', page=75)
        prog = progress_item('UserStatus331', 'Mon, 12 Oct 2026 21:00:00 -0400', '77777777', 'Lonesome Dove (Lonesome Dove, #1)', 130, 1000)
        report, _ = self.ws.sync([prog])
        self.assertEqual(self.ws.n.updates(r1), [])  # the old Read and its Edition are untouched
        new = self.ws.n.creates(READS_DS)
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]['Edition']['relation'][0]['id'], self.e1)
        self.assertEqual([q['kind'] for q in report['questions']], ['Edition', 'Start page'])
        self.assertEqual([r['Kind']['select']['name'] for r in self.ws.n.creates(LOG_DS)], ['Started', 'Progress'])

    def test_closed_reads_edition_is_never_written(self):
        r1 = self.ws.read('Lonesome Dove · 2025', self.book, started='2025-04-01', ended='2025-05-01', outcome='Finished', pages_read=858, edition=self.e1)
        row = self.ws.question('Edition change', 'change the copy?', f'edchange:{r1}:1000', book=self.book, read=r1, answer='Paper')
        self.ws.sync([])
        self.assertEqual(self.ws.n.updates(r1), [])
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Open')
        self.assertIn('could not apply', q['proposed'])


class AnswerTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.e1 = self.ws.edition('Lonesome Dove — S&S · Kindle', self.book, 'Kindle', 'Simon & Schuster')
        self.e2 = self.ws.edition('Lonesome Dove — S&S · Paper', self.book, 'Paper', 'Simon & Schuster')

    def test_edition_answer_sets_the_copy_and_clears_inferred(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', edition=self.e1, inferred=True, notes='Created from Goodreads 2026-10-16')
        row = self.ws.question('Edition', 'Which copy?', f'edition:{r}', book=self.book, read=r, answer='Paper', default_applied=True)
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Edition']['relation'][0]['id'], p['Edition inferred']['checkbox']), (self.e2, False))
        self.assertIn('Edition set to Paper · Simon & Schuster by Dan 2026-10-17', notes_of(self.ws, r))
        self.assertEqual(gs.queue_norm(self.ws.n.retrieve_page(row))['status'], 'Answered')

    def test_edition_confirm_clears_inferred_and_notes_it(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', edition=self.e1, inferred=True)
        self.ws.question('Edition', 'Which copy?', f'edition:{r}', book=self.book, read=r, confirm=True, default_applied=True)
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Edition']['relation'][0]['id'], p['Edition inferred']['checkbox']), (self.e1, False))
        self.assertIn('Confirmed by Dan 2026-10-17', notes_of(self.ws, r))

    def test_edition_answer_that_matches_nothing_stays_open(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', edition=self.e1, inferred=True)
        row = self.ws.question('Edition', 'Which copy?', f'edition:{r}', book=self.book, read=r, answer='Audible', default_applied=True)
        self.ws.sync([])
        self.assertEqual(self.ws.n.updates(r), [])
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Open')
        self.assertIn('could not apply', q['proposed'])

    def test_pages_read_answer(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', ended='2026-10-15', outcome='Finished', notes='Closed from Goodreads 2026-10-16')
        self.ws.question('Pages read', 'pages?', f'pages:{r}', book=self.book, read=r, answer='858', default_applied=True)
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual(p['Pages read']['number'], 858)
        self.assertIn('Pages read 858 by Dan 2026-10-17', notes_of(self.ws, r))

    def test_pages_read_answer_can_correct_the_date(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', ended='2026-10-15', outcome='Finished', notes='Closed from Goodreads 2026-10-16')
        self.ws.question('Pages read', 'pages?', f'pages:{r}', book=self.book, read=r, answer='ended 2026-10-14, 858', default_applied=True)
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Pages read']['number'], p['Ended']['date']['start']), (858, '2026-10-14'))

    def test_still_reading_answer_finished(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        self.ws.question('Still reading', 'still?', f'still:{r}', book=self.book, read=r, answer='finished 2026-10-15 pages 858', default_applied=True)
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Ended']['date']['start'], p['Outcome']['select']['name'], p['Pages read']['number']), ('2026-10-15', 'Finished', 858))
        self.assertIn("Closed by Dan's answer 2026-10-17", notes_of(self.ws, r))

    def test_still_reading_answer_still(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        row = self.ws.question('Still reading', 'still?', f'still:{r}', book=self.book, read=r, answer='still', default_applied=True)
        self.ws.sync([])
        self.assertEqual(self.ws.n.updates(r), [])
        self.assertEqual(gs.queue_norm(self.ws.n.retrieve_page(row))['status'], 'Answered')

    def test_finish_date_answer_close(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', pages_read=400)
        ev = gs.parse_update(finished_item('ReadStatus340', 'Thu, 15 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove'))
        self.ws.question('Finish date', 'close?', 'event:ReadStatus340', event=ev, book=self.book, read=r, answer='close')
        self.ws.sync([])
        p = self.ws.n.pages[r]['properties']
        self.assertEqual((p['Ended']['date']['start'], p['Outcome']['select']['name'], p['Pages read']['number']), ('2026-10-15', 'Finished', 400))


# ---------------------------------------------------------------- step 5: the wishlist
def wtr_item(guid, pub, gr_id, title_text, author):
    return rss_item(guid, pub, f"Dan wants to read '{title_text}'",
                    f'Dan wants to read <a class="bookTitle" href="/book/show/{gr_id}.x">{title_text}</a> <span class="by">by</span> '
                    f'<a class="authorName" href="/author/show/2.x">{author}</a>', link='https://www.goodreads.com/review/show/9028451238')


def to_read_item(t, author, added, book_id, review='9028451238', pages='624', published='2007', isbn='0375726136'):
    it = shelf_item(t, author, added=added, book_id=book_id, review=review, pages=pages)
    it.update({'book_published': published, 'isbn': isbn, 'user_shelves': 'to-read'})
    return it


ROME = 'Rome and Jerusalem: The Clash of Ancient Civilizations'


class WishlistTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.item = wtr_item('ReadStatus400', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646', ROME, 'Martin Goodman')

    def lists(self, book):
        return [o['name'] for o in self.ws.n.prop(book, 'Lists')['multi_select']]

    def test_existing_book_is_tagged_and_dated(self):
        b = self.ws.book(ROME, 'Martin Goodman', lists=['Steve 100'])
        report, _ = self.ws.sync([self.item])
        self.assertEqual(self.lists(b), ['Steve 100', 'Goodreads WTR'])
        self.assertEqual(self.ws.n.prop(b, 'Wishlisted')['date']['start'], '2026-10-15')
        self.assertEqual(report['questions'], [])
        self.assertEqual(self.ws.n.creates(BOOKS_DS), [])
        n = len(self.ws.n.writes)
        self.ws.sync([self.item])
        self.assertEqual(len(self.ws.n.writes), n + 1)  # only the Sync run row

    def test_tagged_book_is_left_alone(self):
        b = self.ws.book(ROME, 'Martin Goodman', lists=['Goodreads WTR'], wishlisted='2026-10-15')
        self.ws.sync([self.item])
        self.assertEqual(self.ws.n.updates(b), [])

    def test_tagged_but_undated_book_gets_the_date(self):
        b = self.ws.book(ROME, 'Martin Goodman', lists=['Goodreads WTR'])
        self.ws.sync([self.item])
        up = self.ws.n.updates(b)
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0]['Wishlisted']['date']['start'], '2026-10-15')
        self.assertNotIn('Lists', up[0])

    def test_missing_book_is_created_with_the_known_author(self):
        a = self.ws.author('Martin Goodman', 'Goodman, Martin')
        shelf = [to_read_item(ROME, 'Martin Goodman', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646')]
        report, _ = self.ws.sync([self.item], to_read=shelf)
        self.assertEqual(self.ws.n.creates(AUTHORS_DS), [])
        new = self.ws.n.creates(BOOKS_DS)
        self.assertEqual(len(new), 1)
        p = new[0]
        self.assertEqual(_plain(p['Title']['title']), ROME)
        self.assertEqual(p['Author']['relation'][0]['id'], a)
        self.assertEqual(p['Source']['select']['name'], 'Goodreads')
        self.assertEqual([o['name'] for o in p['Lists']['multi_select']], ['Goodreads WTR'])
        self.assertEqual(p['Wishlisted']['date']['start'], '2026-10-15')
        self.assertEqual((p['Original year']['number'], p['Pages']['number']), (2007, 624))
        self.assertIn('GR 358646', _plain(p['Notes']['rich_text']))
        self.assertIn('ISBN 0375726136', _plain(p['Notes']['rich_text']))
        q = report['questions'][0]
        self.assertEqual((q['kind'], q['default_applied']), ('Book created', True))
        self.assertIn(ROME, q['question'])
        self.assertNotIn('Author created', q['proposed'])

    def test_created_book_is_titled_as_the_work_not_the_listing(self):
        raw = 'Rashomon and Seventeen Other Stories (Penguin Classics Deluxe Edition) by Ryunosuke Akutagawa'
        item = wtr_item('ReadStatus401', 'Sat, 28 Nov 2026 12:31:13 -0700', '5009', raw, 'Ryūnosuke Akutagawa')
        report, _ = self.ws.sync([item])
        p = self.ws.n.creates(BOOKS_DS)[0]
        self.assertEqual(_plain(p['Title']['title']), 'Rashomon and Seventeen Other Stories')
        self.assertIn('Goodreads title: Rashomon and Seventeen Other Stories (Penguin Classics Deluxe Edition)', _plain(p['Notes']['rich_text']))
        self.assertIn('“Rashomon and Seventeen Other Stories”', report['questions'][0]['question'])
        # the next night the same listing finds the Book it created
        self.ws.sync([wtr_item('ReadStatus402', 'Sun, 29 Nov 2026 12:31:13 -0700', '5009', raw, 'Ryūnosuke Akutagawa')])
        self.assertEqual(len(self.ws.n.creates(BOOKS_DS)), 1)

    def test_work_title(self):
        wt = gs.work_title
        self.assertEqual(wt('On the Edge: The Clinton Presidency by Elizabeth Drew (1994-11-01)', 'Elizabeth Drew'), 'On the Edge: The Clinton Presidency')
        self.assertEqual(wt('Huey Long (Pulitzer Prize Winner)', 'T. Harry Williams'), 'Huey Long')
        self.assertEqual(wt('Balancing Coupling in Software Design: Universal Design Principles (Addison-Wesley Signature Series (Vernon))', 'Vlad Khononov'),
                         'Balancing Coupling in Software Design: Universal Design Principles')
        # kept: a 'by' that isn't the author, subtitles, series tags, parentheticals that are part of the title
        self.assertEqual(wt('The Little Princesses: The Story of the Queen’s Childhood by Her Nanny', 'Marion Crawford'),
                         'The Little Princesses: The Story of the Queen’s Childhood by Her Nanny')
        self.assertEqual(wt('Ordeal by Hunger: The Story of the Donner Party', 'George R. Stewart'), 'Ordeal by Hunger: The Story of the Donner Party')
        self.assertEqual(wt('Lonesome Dove (Lonesome Dove, #1)', 'Larry McMurtry'), 'Lonesome Dove (Lonesome Dove, #1)')
        self.assertEqual(wt('Apologia Pro Vita Sua (A Defense of One’s Life)', 'John Henry Newman'), 'Apologia Pro Vita Sua (A Defense of One’s Life)')
        self.assertEqual(wt('Violence in the Forum: Factional Struggles in Ancient Rome (133–78 BC)', 'Natale Barca'),
                         'Violence in the Forum: Factional Struggles in Ancient Rome (133–78 BC)')

    def test_missing_author_is_created_too(self):
        report, _ = self.ws.sync([self.item])
        a = self.ws.n.creates(AUTHORS_DS)
        self.assertEqual(len(a), 1)
        self.assertEqual((_plain(a[0]['Name']['title']), _plain(a[0]['Sort name']['rich_text'])), ('Martin Goodman', 'Goodman, Martin'))
        self.assertEqual([o['name'] for o in a[0]['Roles']['multi_select']], ['Author'])
        b = self.ws.n.creates(BOOKS_DS)[0]
        self.assertEqual(len(b['Author']['relation']), 1)
        self.assertNotIn('Original year', b)  # the feed item carries no year or pages
        self.assertIn('Author created', report['questions'][0]['proposed'])

    def test_author_is_found_by_sort_name(self):
        a = self.ws.author('M. Goodman', 'Goodman, Martin')
        self.ws.sync([self.item])
        self.assertEqual(self.ws.n.creates(AUTHORS_DS), [])
        self.assertEqual(self.ws.n.creates(BOOKS_DS)[0]['Author']['relation'][0]['id'], a)

    def test_second_event_for_the_new_book_in_the_same_run_matches_it(self):
        shelf = [to_read_item(ROME, 'Martin Goodman', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646')]
        self.ws.sync([self.item], to_read=shelf)
        self.assertEqual(len(self.ws.n.creates(BOOKS_DS)), 1)

    def test_ambiguous_title_is_a_question_not_a_book(self):
        self.ws.book('Stalin: Waiting for Hitler', 'Stephen Kotkin')
        self.ws.book('Stalin: Paradoxes of Power', 'Stephen Kotkin')
        report, _ = self.ws.sync([wtr_item('ReadStatus401', 'Thu, 15 Oct 2026 12:31:13 -0700', '1', 'Stalin', 'Stephen Kotkin')])
        self.assertEqual(self.ws.n.creates(BOOKS_DS), [])
        self.assertEqual(report['questions'][0]['kind'], 'Unmatched book')

    def test_to_read_shelf_items_inside_the_fence_are_tagged(self):
        b1 = self.ws.book(ROME, 'Martin Goodman')
        b2 = self.ws.book('Oroonoko', 'Aphra Behn')
        sync_run_row(self.ws, '2026-10-14T23:45:00-04:00')
        shelf = [to_read_item(ROME, 'Martin Goodman', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646'),
                 to_read_item('Oroonoko', 'Aphra Behn', 'Sat, 10 Jan 2026 12:00:00 -0500', '77', review='5')]
        self.ws.sync([], to_read=shelf, now='2026-10-16T23:45:00-04:00')
        self.assertEqual(self.lists(b1), ['Goodreads WTR'])
        self.assertEqual(self.ws.n.updates(b2), [])

    def test_removals_are_reported_only(self):
        gone = self.ws.book('A Book Dan Unshelved', 'Someone', lists=['Goodreads WTR'], wishlisted='2025-01-01', notes='GR 999')
        kept = self.ws.book(ROME, 'Martin Goodman', lists=['Goodreads WTR'], wishlisted='2026-10-15')
        by_id = self.ws.book('Renamed on Goodreads', 'Nobody', lists=['Goodreads WTR'], notes='GR 555')
        shelf = [to_read_item(ROME, 'Martin Goodman', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646'),
                 to_read_item('Some Other Title', 'Nobody', 'Thu, 01 Oct 2026 12:31:13 -0700', '555', review='6')]  # outside the fence: only the removal check sees it
        report, _ = self.ws.sync([], to_read=shelf)
        self.assertEqual([r['title'] for r in report['wishlist_removed']], ['A Book Dan Unshelved'])
        self.assertEqual(self.ws.n.updates(gone), [])
        self.assertEqual(self.ws.n.updates(kept), [])
        self.assertEqual(self.ws.n.updates(by_id), [])
        self.assertEqual([q['kind'] for q in report['questions']], [])

    def test_shelf_fills_year_and_pages_on_a_book_the_sync_created(self):
        b = self.ws.book(ROME, 'Martin Goodman', lists=['Goodreads WTR'], wishlisted='2026-10-17', source='Goodreads', notes='GR 358646; created from Goodreads 2026-10-17')
        shelf = [to_read_item(ROME, 'Martin Goodman', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646')]
        self.ws.sync([], to_read=shelf)
        up = self.ws.n.updates(b)
        self.assertEqual(len(up), 1)
        self.assertEqual((up[0]['Original year']['number'], up[0]['Pages']['number']), (2007, 624))
        self.assertNotIn('Lists', up[0])
        self.ws.sync([], to_read=shelf)  # once filled, nothing more
        self.assertEqual(len(self.ws.n.updates(b)), 1)

    def test_blanks_on_dans_own_books_are_left_alone(self):
        b = self.ws.book(ROME, 'Martin Goodman', lists=['Goodreads WTR'], wishlisted='2026-10-17', source='Manual')
        shelf = [to_read_item(ROME, 'Martin Goodman', 'Thu, 15 Oct 2026 12:31:13 -0700', '358646')]
        self.ws.sync([], to_read=shelf)
        self.assertEqual(self.ws.n.updates(b), [])

    def test_no_removal_report_without_the_shelf(self):
        self.ws.book('A Book Dan Unshelved', 'Someone', lists=['Goodreads WTR'])
        report, _ = self.ws.sync([])
        self.assertEqual(report['wishlist_removed'], [])

    def test_offline_plan_holds_the_tag(self):
        lib = gs.Library(None)
        lib.load_rows([{'id': 'b1', 'title': ROME, 'authors': ['Martin Goodman'], 'lists': [], 'wishlisted': None}])
        report = gs.run_sync(None, [self.item], {}, {'book_cache': {}, 'runs': []}, offline_lib=lib, now='2026-10-17T09:00:00-04:00')
        self.assertEqual(report['plan'][0]['op'], 'update')
        self.assertEqual(report['plan'][0]['page'], 'b1')
        self.assertEqual([o['name'] for o in report['plan'][0]['props']['Lists']['multi_select']], ['Goodreads WTR'])


# ---------------------------------------------------------------- step 6: hardening
class QueuedWishlistTests(unittest.TestCase):
    """2026-12-05: an Unmatched-book question about a wishlist event, answered with a Book's page id, crashed the run
    (KeyError 'read'), and the live API's dashed ids never matched the answer. Pages here get dashed ids, as from Notion."""

    def setUp(self):
        self.ws = Workspace()
        self.ev = gs.parse_update(wtr_item('ReadStatus950', 'Sat, 28 Nov 2026 12:00:00 -0500', '34449', 'The Makioka Sisters', "Jun'ichirō Tanizaki"))

    def dashed_book(self, t, lists=(), wishlisted=None):
        bare = f'{0x42d1b15c8b7781ff9d9ff6baee9f6b5f:032x}'
        dashed = f'{bare[:8]}-{bare[8:12]}-{bare[12:16]}-{bare[16:20]}-{bare[20:]}'
        self.ws.n.seed(BOOKS_DS, {'Title': title(t), 'Author': rel(None), 'Lists': {'multi_select': [{'name': x} for x in lists]},
                                  'Wishlisted': date(wishlisted), 'Notes': text(''), 'Source': select('Goodreads'),
                                  'Original year': {'number': 1948}, 'Pages': {'number': None}}, page_id=dashed)
        return dashed, bare

    def lists(self, book):
        return [o['name'] for o in self.ws.n.prop(book, 'Lists')['multi_select']]

    def test_answer_with_a_bare_page_id_lands_on_a_dashed_book(self):
        dashed, bare = self.dashed_book('The Makioka Sisters (Vintage)')  # title differs, so only the id can match it
        row = self.ws.question('Unmatched book', 'Which Book?', 'event:' + self.ev['guid'], event=self.ev, guid=self.ev['guid'], answer=bare)
        self.ws.sync([])
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Answered')
        self.assertIn('The Makioka Sisters (Vintage)', q['proposed'])
        self.assertEqual(self.lists(dashed), ['Goodreads WTR'])
        self.assertEqual(self.ws.n.prop(dashed, 'Wishlisted')['date']['start'], '2026-11-28')

    def test_pending_wishlist_event_settles_once_the_book_exists(self):
        dashed, _ = self.dashed_book('The Makioka Sisters', lists=['Goodreads WTR'], wishlisted='2026-11-28')
        row = self.ws.question('Unmatched book', 'Which Book?', 'event:' + self.ev['guid'], event=self.ev, guid=self.ev['guid'])
        self.ws.sync([])  # no answer: retry_pending re-matches by title and must not need a Read
        q = gs.queue_norm(self.ws.n.retrieve_page(row))
        self.assertEqual(q['status'], 'Answered')
        self.assertEqual(q['answer'], 'auto: logged to The Makioka Sisters')
        self.assertEqual(self.ws.n.updates(dashed), [])

    def test_answer_ids_match_dashed_or_bare(self):
        self.assertEqual(gs.bare_id('42D1B15C-8b77-81ff-9d9f-f6baee9f6b5f'), '42d1b15c8b7781ff9d9ff6baee9f6b5f')
        self.assertEqual(gs.landed_label({'status': 'already', 'book': {'title': 'X'}}), 'X')
        self.assertEqual(gs.landed_label({'status': 'logged', 'read': {'title': 'R'}, 'book': {'title': 'X'}}), 'R')


class FetchTests(unittest.TestCase):
    def test_fetch_retries_then_succeeds(self):
        calls = []

        def flaky(url, timeout=30):
            calls.append(url)
            if len(calls) < 3:
                raise OSError('timed out')
            return b'<rss><channel></channel></rss>'
        self.assertEqual(gs.fetch_with_retry('http://x', fetcher=flaky, sleep=lambda s: None), b'<rss><channel></channel></rss>')
        self.assertEqual(len(calls), 3)

    def test_fetch_gives_up_after_three_tries(self):
        calls = []

        def dead(url, timeout=30):
            calls.append(url)
            raise OSError('no route')
        with self.assertRaises(OSError):
            gs.fetch_with_retry('http://x', fetcher=dead, sleep=lambda s: None)
        self.assertEqual(len(calls), 3)

    def test_gather_reports_what_failed(self):
        def fetcher(url, timeout=30):
            if 'user_status/list' in url:
                raise OSError('down')
            m = re.search(r'shelf=([\w-]+)', url)
            return (FIX / f'widget_{m.group(1)}.js').read_bytes()
        os.environ['GOODREADS_USER_ID'] = '1'
        items, shelves, failed, cut = gs.gather(gs.source_urls(), {}, fetcher=fetcher, sleep=lambda s: None, now=NOW)
        self.assertIsNone(items)
        self.assertEqual(sorted(shelves), ['currently-reading', 'did-not-finish', 'read', 'to-read'])
        self.assertEqual(len(shelves['currently-reading']), 3)
        self.assertEqual((failed, cut), (['status'], None))

    def test_a_sign_in_redirect_is_a_failure_not_an_empty_shelf(self):
        def fetcher(url, timeout=30):
            if 'user_status/list' in url:
                return b'<html><title>Sign in</title></html>'
            return b'var widget_code = \'<div>sign in</div>\''.replace(b'widget_code', b'other')
        os.environ['GOODREADS_USER_ID'] = '1'
        items, shelves, failed, _ = gs.gather(gs.source_urls(), {}, fetcher=fetcher, sleep=lambda s: None, now=NOW)
        self.assertIsNone(items)
        self.assertEqual(shelves, {})
        self.assertEqual(failed, ['status', 'currently-reading', 'read', 'did-not-finish', 'to-read'])

    def test_status_pages_are_read_back_to_the_lookback(self):
        page = (FIX / 'status_list.html').read_text(encoding='utf-8')
        calls = []

        def fetcher(url, timeout=30):
            calls.append(url)
            n = int(url.rsplit('=', 1)[1])
            # thirty copies of one update per page, each page a week older than the last
            one = page.split('<div id="user_status_')[2].split('<div class="elementList">')[0]
            body = ''.join('<div id="user_status_' + one.replace('1362454748', f'{n}{i:03d}').replace('Nov 08, 2026', f'Nov 0{9 - n}, 2026' if n < 9 else 'Oct 01, 2026')
                           for i in range(30))
            return (page.split('<div id="user_status_')[0] + body).encode('utf-8')
        items, cut = gs.fetch_status('https://x/?page={page}', '2026-11-05T00:00:00-05:00', fetcher=fetcher, sleep=lambda s: None, now=NOW)
        self.assertEqual(len(calls), 5)  # page 5 holds Nov 04 Pacific, the first past the stop
        self.assertIsNone(cut)
        items, cut = gs.fetch_status('https://x/?page={page}', '2026-10-01T00:00:00-04:00', fetcher=fetcher, sleep=lambda s: None, now=NOW, max_pages=2)
        self.assertEqual(cut, '2026-11-07T20:44:00-08:00')  # history left unread: the oldest read is reported


class NotionRetryTests(unittest.TestCase):
    """Notion._call: what is retried, and that a page create is never sent twice after a lost answer."""

    def setUp(self):
        self._urlopen, self._sleep = gs.urllib.request.urlopen, gs.time.sleep
        gs.time.sleep = lambda s: None
        self.calls = []

    def tearDown(self):
        gs.urllib.request.urlopen, gs.time.sleep = self._urlopen, self._sleep

    def serve(self, *outcomes):
        """Each call takes the next outcome: an exception to raise, or a dict to answer with."""
        outcomes = list(outcomes)

        class Answer:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.body).encode('utf-8')

        def urlopen(req, timeout=60):
            self.calls.append((req.get_method(), req.full_url))
            o = outcomes.pop(0)
            if isinstance(o, BaseException):
                raise o
            return Answer(o)
        gs.urllib.request.urlopen = urlopen

    @staticmethod
    def http(code):
        return gs.urllib.error.HTTPError('https://api.notion.com/v1/x', code, 'err', {}, io.BytesIO(b'{}'))

    def test_a_dropped_connection_while_reading_is_retried(self):
        # urlopen raises RemoteDisconnected unwrapped; it used to escape guarded() and end the whole run
        self.serve(gs.http.client.RemoteDisconnected('closed'), ConnectionResetError('reset'), {'results': [], 'has_more': False})
        self.assertEqual(gs.Notion('t').query_all('ds'), [])
        self.assertEqual(len(self.calls), 3)

    def test_updates_retry_on_5xx(self):
        self.serve(self.http(502), {'id': 'p1'})
        self.assertEqual(gs.Notion('t').update_page('p1', {}), {'id': 'p1'})
        self.assertEqual(len(self.calls), 2)

    def test_a_create_retries_on_429_only(self):
        self.serve(self.http(429), {'id': 'new'})
        self.assertEqual(gs.Notion('t').create_page('ds', {}), {'id': 'new'})
        self.assertEqual(len(self.calls), 2)

    def test_a_create_with_a_lost_answer_is_not_sent_again(self):
        for failure in (TimeoutError('timed out'), gs.http.client.RemoteDisconnected('closed'), self.http(504)):
            self.calls = []
            self.serve(failure, {'id': 'duplicate'})
            with self.assertRaises(RuntimeError):
                gs.Notion('t').create_page('ds', {})
            self.assertEqual(len(self.calls), 1)


# ---------------------------------------------------------------- the pages that replaced RSS (2026-10-28)
NOW = '2026-11-10T07:30:00-05:00'


def status_it(sid, at, book_id, title_text, page, total, note=None):
    return {'guid': f'UserStatus{sid}', 'sid': str(sid), 'text': f'Dan is on page {page} of {total} of {title_text}', 'title': title_text,
            'book_id': str(book_id), 'note': note, 'when_text': '', 'at': at, 'source': 'status'}


def widget_it(t, author, review, book_id, shelf=''):
    it = dict.fromkeys(gs.RSS_FIELDS, '')
    link = f'https://www.goodreads.com/review/show/{review}'
    it.update({'title': t, 'author_name': author, 'book_id': str(book_id), 'link': link, 'guid': link, 'review_id': str(review), 'shelf': shelf, 'source': 'widget'})
    return it


def run_row(ws, asked, snapshot=None, newest=None):
    ev = {'at': asked, 'window': {'oldest': None, 'newest': newest, 'n': 0}}
    if snapshot is not None:
        ev['snapshot'] = snapshot
    return ws.question('Sync run', f'Sync run {asked}', 'run:' + asked, status='Done', asked=asked, event=ev)


class StatusListTests(unittest.TestCase):
    def test_parses_the_real_page(self):
        items, total = gs.status_items((FIX / 'status_list.html').read_bytes(), '2026-11-10T08:18:00-05:00')
        self.assertEqual((total, len(items)), (210, 6))
        first = items[0]
        self.assertEqual((first['guid'], first['book_id'], first['title'], first['when_text']), ('UserStatus1362767870', '5797', 'Vanity Fair', '15 hours, 59 min ago'))
        self.assertEqual(first['at'], '2026-11-09T16:19:00-05:00')  # counted back from the fetch
        self.assertEqual(items[1]['at'], '2026-11-08T20:44:00-08:00')  # absolute times are Pacific
        self.assertEqual(items[-1]['note'], 'Quite the bedtime story.')
        ev = gs.status_event(items[1])
        self.assertEqual((ev['kind'], ev['page'], ev['total'], ev['percent'], ev['title'], ev['gr_book_id']),
                         ('progress', 419, 964, 43.5, 'Lonesome Dove (Lonesome Dove, #1)', '56346987'))
        self.assertEqual(gs.local_date(ev['at']), '2026-11-08')

    def test_times(self):
        t = gs.status_time
        self.assertEqual(t('Sep 29, 2026 12:46PM', NOW), '2026-09-29T12:46:00-07:00')
        self.assertEqual(t('1 hour ago', NOW), '2026-11-10T06:30:00-05:00')
        self.assertEqual(t('about 2 hours, 5 min ago', NOW), '2026-11-10T05:25:00-05:00')
        self.assertEqual(t('less than a minute ago', NOW), '2026-11-10T07:30:00-05:00')
        self.assertIsNone(t('a while back', NOW))

    def test_percent_update(self):
        ev = gs.status_event(dict(status_it(1, NOW, 19089, 'Middlemarch', 1, 1), text='Dan is 35% done with Middlemarch'))
        self.assertEqual((ev['kind'], ev.get('page'), ev['percent'], ev['title']), ('progress', None, 35, 'Middlemarch'))

    def test_not_a_status_page_raises(self):
        with self.assertRaises(gs.PageError):
            gs.status_items(b'<html><title>Sign in | Goodreads</title></html>', NOW)


def shown_it(sid, shown, book_id, title_text, page, total):
    """A status item as a page shows it older than a day: a wall-clock time in the zone Goodreads picked for the request."""
    it = status_it(sid, None, book_id, title_text, page, total)
    when_text = datetime.fromisoformat(shown).strftime('%b %d, %Y %I:%M%p')
    it.update({'when_text': when_text, 'naive': gs.shown_time(when_text), 'at': gs.status_time(when_text, NOW)})
    return it


class StatusTimeZoneTests(unittest.TestCase):
    """Goodreads shows older updates in a zone it picks per request (Central European on one runner, 2026-11-10)."""

    def test_offset_from_a_known_update(self):
        # shown in Central European time: Vanity Fair p.230 was 22:45 UTC (RSS), shown 00:45 on Oct 22 (CEST, +2)
        known = {'UserStatus1353431483': '2026-10-21T22:45:00.000Z'}
        items = [shown_it(1353431483, '2026-10-22T00:45', 5797, 'Vanity Fair', 230, 867),
                 shown_it(1351886667, '2026-10-19T03:44', 5797, 'Vanity Fair', 5, 867),
                 shown_it(1300000000, '2026-02-14T03:30', 1, 'Earlier', 1, 9)]
        cal = gs.calibrate_status_times(items, known)
        self.assertEqual((cal['zone'], cal['offsets']), ('Europe/Amsterdam', [120]))
        self.assertEqual(items[1]['at'], '2026-10-19T03:44:00+02:00')
        self.assertEqual(gs.local_date(items[1]['at']), '2026-10-18')  # 21:44 Eastern, not the 19th
        self.assertEqual(items[2]['at'], '2026-02-14T03:30:00+01:00')  # winter time from an October reference
        self.assertEqual(gs.local_date(items[2]['at']), '2026-02-13')

    def test_pacific_pages_stay_pacific(self):
        known = {'UserStatus1353431483': '2026-10-21T22:45:00.000Z'}
        items = [shown_it(1353431483, '2026-10-21T15:45', 5797, 'Vanity Fair', 230, 867), shown_it(2, '2026-02-13T18:30', 1, 'Earlier', 1, 9)]
        self.assertEqual(gs.calibrate_status_times(items, known)['zone'], 'America/Los_Angeles')
        self.assertEqual(items[1]['at'], '2026-02-13T18:30:00-08:00')

    def test_nearest_reference_follows_a_clock_change(self):
        known = {'UserStatus1': '2026-10-24T12:00:00+00:00', 'UserStatus2': '2026-10-27T12:00:00+00:00'}
        items = [shown_it(1, '2026-10-24T14:00', 1, 'A', 1, 9), shown_it(2, '2026-10-27T13:00', 1, 'A', 2, 9),  # CEST, then CET
                 shown_it(3, '2026-10-24T20:00', 1, 'A', 3, 9), shown_it(4, '2026-10-28T20:00', 1, 'A', 4, 9)]
        cal = gs.calibrate_status_times(items, known)
        self.assertEqual((cal['zone'], cal['offsets']), ('Europe/Amsterdam', [60, 120]))
        self.assertEqual((items[2]['at'], items[3]['at']), ('2026-10-24T20:00:00+02:00', '2026-10-28T20:00:00+01:00'))

    def test_no_zone_fits_uses_the_nearest_reference(self):
        known = {'UserStatus1': '2026-10-24T12:00:00+00:00'}
        items = [shown_it(1, '2026-10-24T17:45', 1, 'A', 1, 9), shown_it(3, '2026-10-24T20:00', 1, 'A', 3, 9)]  # +5:45 (Nepal) is no candidate
        cal = gs.calibrate_status_times(items, known)
        self.assertEqual((cal['zone'], cal['offsets']), (None, [345]))
        self.assertEqual((items[1]['zone'], items[1]['at']), ('offset', '2026-10-24T14:15:00+00:00'))

    def test_no_reference_keeps_pacific_and_marks_the_row(self):
        items = [shown_it(9, '2026-11-08T20:44', 56346987, 'Lonesome Dove', 419, 964)]
        self.assertEqual(gs.calibrate_status_times(items, {})['zone'], None)
        self.assertEqual(items[0]['at'], '2026-11-08T20:44:00-08:00')
        ev = gs.status_event(items[0])
        self.assertIn(gs.UNVERIFIED, ev['raw'])

    def test_relative_times_need_no_reference(self):
        it = status_it(5, gs.status_time('3 hours ago', NOW), 5797, 'Vanity Fair', 610, 867)
        it['naive'] = None
        gs.calibrate_status_times([it], {})
        self.assertNotIn('zone', it)
        self.assertEqual(it['at'], '2026-11-10T04:30:00-05:00')

    def test_run_corrects_times_from_the_log(self):
        ws = Workspace()
        b = ws.book('Vanity Fair', 'William Makepeace Thackeray')
        r = ws.read('Vanity Fair · 2026', b, started='2026-10-18')
        ws.log('UserStatus1353431483', r, b, 'Progress', '2026-10-21T22:45:00.000Z', page=230)
        run_row(ws, '2026-10-20T07:00:00-04:00', snapshot={})
        ws.sync([shown_it(1353431483, '2026-10-22T00:45', 5797, 'Vanity Fair', 230, 867),
                 shown_it(1351886667, '2026-10-19T03:44', 5797, 'Vanity Fair', 5, 867)], now='2026-10-21T23:50:00-04:00')
        rows = ws.n.creates(LOG_DS)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['When']['date']['start'], _plain(rows[0]['Name']['title'])), ('2026-10-19T03:44:00+02:00', 'Vanity Fair · Progress p.5 · 2026-10-18'))
        self.assertNotIn(gs.UNVERIFIED, _plain(rows[0]['Raw']['rich_text']))

    def test_unverified_rows_are_never_references(self):
        ws = Workspace()
        b = ws.book('Vanity Fair', 'William Makepeace Thackeray')
        r = ws.read('Vanity Fair · 2026', b, started='2026-10-18')
        pid = ws.log('UserStatus1', r, b, 'Progress', '2026-10-21T22:45:00-07:00', page=230)
        ws.n.pages[pid]['properties']['Raw'] = text(f'x ({gs.UNVERIFIED})')
        ws.log('UserStatus2', r, b, 'Progress', '2026-10-22T22:45:00-07:00', page=240)
        store = gs.Store(ws.n, None)
        self.assertEqual(store.known_status_times('2026-10-01'), {'UserStatus2': '2026-10-22T22:45:00-07:00'})


class DeepHistoryTests(unittest.TestCase):
    """A --since rerun over old history: events land on the Read of their own date, and never create Reads."""

    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        self.june = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-06-20', ended='2026-06-30', outcome='Finished')
        self.reread = self.ws.read('Lonesome Dove · 2026 (reread)', self.book, started='2026-10-04')

    def test_an_update_from_an_earlier_read_lands_on_it(self):
        self.ws.log('Timeline1:3', self.june, self.book, 'Progress', '2026-06-24', page=230)
        report, _ = self.ws.sync([status_it(11, '2026-06-24T18:10:00-07:00', 56346987, 'Lonesome Dove', 230, 964),
                                  status_it(12, '2026-06-26T20:39:00-07:00', 56346987, 'Lonesome Dove', 435, 964)],
                                 now=NOW, since='2026-01-01')
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual([(r['Page']['number'], r['Read']['relation'][0]['id']) for r in rows], [(435, self.june)])
        self.assertEqual(report['already'], 1)

    def test_an_update_no_read_covers_is_a_question(self):
        report, _ = self.ws.sync([status_it(13, '2026-05-01T18:00:00-07:00', 56346987, 'Lonesome Dove', 50, 964)], now=NOW, since='2026-01-01')
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        self.assertEqual([q['kind'] for q in report['questions'] if q['kind'] != 'Gap'], ['No open Read'])

    def test_an_old_update_never_creates_a_read(self):
        quran = self.ws.book("The Qur'an", 'Anonymous')
        report, _ = self.ws.sync([status_it(14, '2026-06-03T12:27:00-07:00', 1, "The Qur'an", 116, 600)], now=NOW, since='2026-01-01')
        self.assertEqual(self.ws.n.creates(READS_DS), [])
        q = [q for q in report['questions'] if q['kind'] == 'No open Read']
        self.assertEqual((len(q), q[0]['book']), (1, quran))

    def test_a_recent_update_still_creates_a_read(self):
        b = self.ws.book('Middlemarch', 'George Eliot')
        self.ws.sync([status_it(15, '2026-11-08T18:00:00-08:00', 19089, 'Middlemarch', 40, 900)], now=NOW)
        self.assertEqual(len(self.ws.n.creates(READS_DS)), 1)


class WidgetTests(unittest.TestCase):
    def test_parses_the_real_widget(self):
        items = gs.widget_items((FIX / 'widget_currently-reading.js').read_bytes(), 'currently-reading')
        self.assertEqual([(i['title'], i['author_name'], i['book_id'], i['review_id']) for i in items], [
            ('Vanity Fair', 'William Makepeace Thackeray', '5797', '9036750414'),
            ('Fundamentals of Software Architecture: A Modern Engineering Approach', 'Mark Richards', '229076154', '8985213234'),
            ('Lonesome Dove', 'Larry McMurtry', '56346987', '7521001057')])
        self.assertEqual((items[0]['user_date_added'], items[0]['source']), ('', 'widget'))

    def test_entities_and_apostrophes(self):
        items = gs.widget_items((FIX / 'widget_did-not-finish.js').read_bytes(), 'did-not-finish')
        self.assertEqual(items[0]['title'], "A Student's Introduction to English Grammar")

    def test_a_widget_for_another_shelf_raises(self):
        with self.assertRaises(gs.PageError):
            gs.widget_items((FIX / 'widget_did-not-finish.js').read_bytes(), 'read')

    def test_a_rejected_widget_raises(self):
        with self.assertRaises(gs.PageError):
            gs.widget_items(b"var widget_code = 'This Goodreads widget is not correct'", 'read')


class StatusSyncTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Vanity Fair', 'William Makepeace Thackeray')
        self.read = self.ws.read('Vanity Fair · 2026', self.book, started='2026-10-18')
        run_row(self.ws, '2026-11-08T07:00:00-05:00')  # watermark 2026-11-06 07:00 Eastern

    def test_status_update_is_logged_with_its_goodreads_id(self):
        self.ws.sync([status_it(1361340897, '2026-11-06T15:06:00-08:00', 5797, 'Vanity Fair', 534, 867)], now=NOW)
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual(len(rows), 1)
        self.assertEqual((_plain(rows[0]['Goodreads id']['rich_text']), rows[0]['Page']['number'], rows[0]['When']['date']['start']),
                         ('UserStatus1361340897', 534, '2026-11-06T15:06:00-08:00'))
        self.assertIn('2026-11-06', _plain(rows[0]['Name']['title']))  # 18:06 Eastern

    def test_a_hand_typed_row_a_day_off_is_the_same_update(self):
        self.ws.log('Manual:x:2026-11-07:p534', self.read, self.book, 'Progress', '2026-11-07', page=534)
        report, _ = self.ws.sync([status_it(1361340897, '2026-11-06T15:06:00-08:00', 5797, 'Vanity Fair', 534, 867)], now=NOW)
        self.assertEqual(self.ws.n.creates(LOG_DS), [])
        self.assertEqual(report['already'], 1)

    def test_author_comes_from_the_shelf_for_matching(self):
        self.ws.book('Vanity Fair', 'Somebody Else')  # two Books with this title: only the author tells them apart
        self.ws.sync([status_it(1, '2026-11-06T15:06:00-08:00', 5797, 'Vanity Fair', 534, 867)],
                     shelf=[widget_it('Vanity Fair', 'William Makepeace Thackeray', 9036750414, 5797)], now=NOW)
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual(rows[0]['Read']['relation'][0]['id'], self.read)

    def test_unread_history_raises_a_gap(self):
        report, _ = self.ws.sync([], now=NOW, history_cut='2026-11-08T12:00:00-08:00')
        gaps = [q for q in report['questions'] if q['kind'] == 'Gap']
        self.assertEqual([q['key'] for q in gaps], ['statuscut:2026-11-06T07:00:00-05:00'])
        self.assertIn('since=2026-11-06', gaps[0]['proposed'])

    def test_no_gap_when_the_history_was_read_past_the_watermark(self):
        report, _ = self.ws.sync([], now=NOW, history_cut='2026-10-20T12:00:00-07:00')
        self.assertEqual([q for q in report['questions'] if q['kind'] == 'Gap'], [])


class WidgetShelfTests(unittest.TestCase):
    """Shelf changes from the widget: no dates, so starts and finishes are what changed since the last run."""

    def setUp(self):
        self.ws = Workspace()
        self.dino = self.ws.book('Uncovering Dinosaur Behavior: What They Did and How We Know', 'David Hone')
        self.release = self.ws.book('Release It!', 'Michael T. Nygard')

    def read_shelf(self):
        return [widget_it('Uncovering Dinosaur Behavior: What They Did and How We Know', 'David Hone', 9032584894, 208842400),
                widget_it('Release It!: Design and Deploy Production-Ready Software', 'Michael T. Nygard', 8984202464, 38733031)]

    def test_shelf_day_is_the_most_recent_evening(self):
        run = gs.Run(gs.Store(self.ws.n, None, today='2026-11-10'), gs.Library(None), None, {'book_cache': {}})
        run.store.now = '2026-11-10T07:30:00-05:00'
        self.assertEqual(run.shelf_day(), '2026-11-09')  # a morning run: last night
        run.store.now = '2026-11-10T23:50:00-05:00'
        self.assertEqual(run.shelf_day(), '2026-11-10')  # a run on schedule: this evening
        run.store.now, run.last_run_at = '2026-11-10T07:30:00-05:00', '2026-11-10T01:00:00-05:00'
        self.assertEqual(run.shelf_day(), '2026-11-10')  # never before the last run

    def test_first_run_closes_an_open_read_on_the_read_shelf_with_an_estimated_date(self):
        r = self.ws.read('Uncovering Dinosaur Behavior · 2026', self.dino, started='2026-10-17')
        self.ws.log('UserStatus1351221912', r, self.dino, 'Progress', '2026-10-17T12:17:00-07:00', page=73)
        run_row(self.ws, '2026-10-27T07:00:00-04:00')  # an RSS-era run: no snapshot yet
        report, _ = self.ws.sync([], read_shelf=self.read_shelf(), now=NOW)
        up = self.ws.n.updates(r)[0]
        self.assertEqual((up['Outcome']['select']['name'], up['Ended']['date']['start']), ('Finished', '2026-11-09'))
        self.assertIn('estimated', _plain(up['Notes']['rich_text']))
        q = [q for q in report['questions'] if q['kind'] == 'Pages read'][0]
        self.assertIn('(estimated)', q['proposed'])
        self.assertIn('around 2026-11-09', q['question'])
        self.assertEqual(self.ws.n.updates(self.release), [])  # no open Read, no snapshot: old history is left alone

    def test_with_a_snapshot_an_old_item_never_closes_an_open_read(self):
        r = self.ws.read('Release It! · 2026 (reread)', self.release, started='2026-11-01')  # a reread Goodreads was not told about
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={'read': ['9032584894', '8984202464'], 'to_read_hwm': 9083075546})
        self.ws.sync([], read_shelf=self.read_shelf(), now=NOW)
        self.assertEqual(self.ws.n.updates(r), [])
        self.assertEqual(self.ws.n.creates(LOG_DS), [])

    def test_a_new_finish_with_no_read_is_questioned(self):
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={'read': ['8984202464'], 'to_read_hwm': 9083075546})
        report, _ = self.ws.sync([], read_shelf=self.read_shelf(), now=NOW)
        q = [q for q in report['questions'] if q['book'] == self.dino]
        self.assertEqual(q[0]['kind'], 'Finish date')
        self.assertEqual(q[0]['event']['guid'], 'Shelf9032584894:finished:2026-11-09')

    def test_a_new_finish_dan_already_closed_attaches_to_his_date(self):
        r = self.ws.read('Uncovering Dinosaur Behavior · 2026', self.dino, started='2026-10-17', ended='2026-11-07', outcome='Finished', pages_read=240)
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={'read': ['8984202464'], 'to_read_hwm': 9083075546})
        report, _ = self.ws.sync([], read_shelf=self.read_shelf(), now=NOW)
        self.assertEqual(report['questions'], [])
        rows = self.ws.n.creates(LOG_DS)
        self.assertEqual((rows[0]['Kind']['select']['name'], rows[0]['When']['date']['start'], rows[0]['Read']['relation'][0]['id']), ('Finished', '2026-11-07', r))
        self.assertEqual(self.ws.n.updates(r), [])

    def test_finish_is_never_dated_before_the_last_page_update(self):
        r = self.ws.read('Uncovering Dinosaur Behavior · 2026', self.dino, started='2026-10-17')
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={'read': ['8984202464'], 'to_read_hwm': 9083075546})
        self.ws.sync([status_it(7, '2026-11-09T21:30:00-08:00', 208842400, 'Uncovering Dinosaur Behavior', 240, 248)], read_shelf=self.read_shelf(), now=NOW)
        self.assertEqual(self.ws.n.updates(r)[-1]['Ended']['date']['start'], '2026-11-10')  # 00:30 Eastern on the 10th

    def test_currently_reading_only_starts_books_with_no_open_read(self):
        lonesome = self.ws.book('Lonesome Dove', 'Larry McMurtry')
        vf = self.ws.book('Vanity Fair', 'William Makepeace Thackeray')
        self.ws.read('Vanity Fair · 2026', vf, started='2026-10-18')
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={})
        self.ws.sync([], shelf=[widget_it('Vanity Fair', 'William Makepeace Thackeray', 9036750414, 5797),
                                widget_it('Lonesome Dove', 'Larry McMurtry', 7521001057, 56346987)], now=NOW)
        new = self.ws.n.creates(READS_DS)
        self.assertEqual(len(new), 1)
        self.assertEqual((_plain(new[0]['Read']['title']), new[0]['Started']['date']['start'], new[0]['Dates estimated']['checkbox']),
                         ('Lonesome Dove · 2026', '2026-11-09', True))
        self.assertEqual([_plain(r['Goodreads id']['rich_text']) for r in self.ws.n.creates(LOG_DS)], ['Shelf7521001057:started:2026-11-09'])

    def test_to_read_takes_only_review_ids_above_the_mark(self):
        self.ws.book('Code: The Hidden Language of Computer Hardware and Software', 'Charles Petzold', lists=['Goodreads WTR'], wishlisted='2026-11-01')
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={'to_read_hwm': 9077439507})
        report, _ = self.ws.sync([], to_read=[widget_it('Potato: A History of the Propitious Esculent', 'John Reader', 9083075546, 6334219),
                                              widget_it('Code: The Hidden Language of Computer Hardware and Software', 'Charles Petzold', 9077439507, 44882),
                                              widget_it('Middlemarch', 'George Eliot', 100, 19089)], now=NOW)
        created = [_plain(p['Title']['title']) for p in self.ws.n.creates(BOOKS_DS)]
        self.assertEqual(created, ['Potato: A History of the Propitious Esculent'])
        self.assertEqual(self.ws.n.creates(BOOKS_DS)[0]['Wishlisted']['date']['start'], '2026-11-09')
        run = [r for r in self.ws.queue_rows(kind='Sync run') if r['asked'] == NOW][0]
        self.assertEqual(run['event']['snapshot']['to_read_hwm'], 9083075546)

    def test_to_read_before_any_widget_run_uses_the_bootstrap_mark(self):
        run_row(self.ws, '2026-10-27T07:00:00-04:00')
        self.ws.sync([], to_read=[widget_it('Potato: A History of the Propitious Esculent', 'John Reader', 9083075546, 6334219),
                                  widget_it('Older Book', 'Some One', gs.TO_READ_BOOTSTRAP_REVIEW, 1)], now=NOW)
        self.assertEqual([_plain(p['Title']['title']) for p in self.ws.n.creates(BOOKS_DS)], ['Potato: A History of the Propitious Esculent'])

    def test_a_full_widget_does_not_report_removals(self):
        self.ws.book('Middlemarch', 'George Eliot', lists=['Goodreads WTR'])
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={'to_read_hwm': 9999999999})
        full = [widget_it(f'Book {i}', 'A. Writer', 5000 + i, i) for i in range(gs.WIDGET_CAP)]
        report, _ = self.ws.sync([], to_read=full, now=NOW)
        self.assertEqual(report['wishlist_removed'], [])
        report, _ = self.ws.sync([], to_read=full[:3], now=NOW)
        self.assertEqual([r['title'] for r in report['wishlist_removed']], ['Middlemarch'])  # a short list is the whole shelf

    def test_the_run_row_keeps_a_long_snapshot_whole(self):
        run_row(self.ws, '2026-11-09T07:00:00-05:00', snapshot={})
        many = [widget_it(f'Book {i}', 'A. Writer', 8000000000 + i, i) for i in range(60)]
        self.ws.sync([], read_shelf=many, dnf_shelf=many[:40], now=NOW)
        run = [r for r in self.ws.queue_rows(kind='Sync run') if r['asked'] == NOW][0]
        self.assertEqual((len(run['event']['snapshot']['read']), len(run['event']['snapshot']['did-not-finish'])), (gs.READ_SNAPSHOT, gs.DNF_SNAPSHOT))

    def test_long_rich_text_is_split_not_cut(self):
        v = gs.rt_long('x' * 4500)
        self.assertEqual([len(t['text']['content']) for t in v['rich_text']], [2000, 2000, 500])
        self.assertEqual(len(gs.prop_text(v)), 4500)


class PartialRunTests(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace()
        self.book = self.ws.book('Lonesome Dove', 'Larry McMurtry')

    def test_updates_feed_down_still_applies_answers_and_shelves_but_keeps_the_watermark(self):
        r = self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04', ended='2026-10-15', outcome='Finished', notes='Closed from Goodreads 2026-10-16')
        self.ws.question('Pages read', 'pages?', f'pages:{r}', book=self.book, read=r, answer='858', default_applied=True)
        report, _ = self.ws.sync([], shelf=[], partial=True)
        self.assertEqual(self.ws.n.pages[r]['properties']['Pages read']['number'], 858)
        self.assertEqual(self.ws.queue_rows(kind='Sync run'), [])  # no watermark advance on a partial run
        self.assertTrue(report['partial'])

    def test_a_notion_error_on_one_event_does_not_stop_the_others(self):
        self.ws.read('Lonesome Dove · 2026', self.book, started='2026-10-04')
        b2 = self.ws.book('Middlemarch', 'George Eliot')
        self.ws.read('Middlemarch · 2026', b2, started='2026-10-01')
        bad = progress_item('UserStatus600', 'Mon, 12 Oct 2026 21:00:00 -0400', '56346987', 'Lonesome Dove', 125, 964)
        good = progress_item('UserStatus601', 'Mon, 12 Oct 2026 22:00:00 -0400', '19089', 'Middlemarch', 10, 900)
        real_create = self.ws.n.create_page

        def create(ds, props):
            if ds == LOG_DS and _plain(props['Goodreads id']['rich_text']) == 'UserStatus600':
                raise RuntimeError('Notion POST /pages -> 502')
            return real_create(ds, props)
        self.ws.n.create_page = create
        report, _ = self.ws.sync([bad, good])
        self.assertEqual(len(self.ws.n.creates(LOG_DS)), 1)
        self.assertEqual(len(report['errors']), 1)
        self.assertIn('UserStatus600', report['errors'][0])
        self.assertEqual(self.ws.queue_rows(kind='Sync run'), [])  # the watermark stays, so the failed event is retried next run

    def test_stale_last_run_is_flagged(self):
        sync_run_row(self.ws, '2026-10-10T23:45:00-04:00')
        report, _ = self.ws.sync([], now='2026-10-17T23:45:00-04:00')
        gaps = [q for q in report['questions'] if q['kind'] == 'Gap']
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['key'], 'norun:2026-10-10T23:45:00-04:00')
        self.assertIn('2026-10-10', gaps[0]['question'])

    def test_recent_last_run_is_not_flagged(self):
        sync_run_row(self.ws, '2026-10-16T23:45:00-04:00')
        report, _ = self.ws.sync([], now='2026-10-17T23:45:00-04:00')
        self.assertEqual([q for q in report['questions'] if q['kind'] == 'Gap'], [])


class ExitCodeTests(unittest.TestCase):
    def test_exit_code(self):
        self.assertEqual(gs.exit_code({'partial': False, 'errors': [], 'nothing_fetched': False}), 0)
        self.assertEqual(gs.exit_code({'partial': True, 'errors': [], 'nothing_fetched': False}), 0)   # something was done
        self.assertEqual(gs.exit_code({'partial': True, 'errors': [], 'nothing_fetched': True}), 2)    # nothing could be done
        self.assertEqual(gs.exit_code({'partial': False, 'errors': ['x'], 'nothing_fetched': False}), 1)  # a write failed


# ---------------------------------------------------------------- step 9: the sync_queue dataset
class ExportQueueTests(unittest.TestCase):
    def test_export_lists_open_questions_with_titles(self):
        ws = Workspace()
        b = ws.book('Lonesome Dove', 'Larry McMurtry')
        r = ws.read('Lonesome Dove · 2026', b, started='2026-10-04')
        ws.question('Edition', 'Which copy are you reading “Lonesome Dove” in? [default: Kindle · S&S]', f'edition:{r}', book=b, read=r, proposed='Kindle · S&S (the only owned copy)',
                    default_applied=True, asked='2026-10-16T23:45:00-04:00')
        ws.question('Gap', 'gap', 'gap:x', asked='2026-10-15T23:45:00-04:00', default_applied=True, proposed='noted')
        ws.question('Pages read', 'answered one', 'pages:old', status='Answered', asked='2026-10-10T23:45:00-04:00')
        sync_run_row(ws, '2026-10-16T23:45:00-04:00')
        lib = gs.Library(ws.n)
        lib.load()
        rows = gs.export_queue(gs.Store(ws.n, lib), lib)
        self.assertEqual([x['kind'] for x in rows], ['Edition', 'Gap'])  # open only, newest first, no Sync run rows
        self.assertEqual((rows[0]['book'], rows[0]['read'], rows[0]['asked'], rows[0]['default_applied']), ('Lonesome Dove', 'Lonesome Dove · 2026', '2026-10-16', True))
        self.assertEqual(rows[0]['proposed'], 'Kindle · S&S (the only owned copy)')
        self.assertTrue(rows[0]['question'].startswith('Which copy'))


if __name__ == '__main__':
    unittest.main()
