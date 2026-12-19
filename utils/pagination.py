"""Bounded list pagination and query-string parsing shared by list pages (M4-S4).

- `?page=` that is missing, not an integer or below 1 becomes page 1. A page past
  the end is allowed: it renders an empty page whose navigation points back to
  the last real page (see components/pagination.html).
- `per_page` is always clamped to 1..PER_PAGE_MAX, whatever the caller asks for.
- `search_arg()` reads `?q=`, trimmed and capped, and `like_pattern()` turns it
  into a literal (wildcard-escaped) `%term%` pattern for `ilike(..., escape='\\')`.
"""
import math
from datetime import date

from flask import request

PER_PAGE_MAX = 100
SEARCH_MAX = 120
# SQLite caps integer binds; a page this large is "past the end" for any real list.
PAGE_MAX = 1_000_000


def page_arg(name='page'):
    """The requested page number: an int >= 1 (invalid or missing -> 1)."""
    raw = (request.args.get(name) or '').strip()
    try:
        page = int(raw)
    except ValueError:
        return 1
    return min(max(page, 1), PAGE_MAX)


def clamp_per_page(per_page):
    """Bound a page size to 1..PER_PAGE_MAX."""
    try:
        per_page = int(per_page)
    except (TypeError, ValueError):
        per_page = PER_PAGE_MAX
    return min(max(per_page, 1), PER_PAGE_MAX)


def search_arg(name='q', max_length=SEARCH_MAX):
    """The trimmed `?q=` search text, at most `max_length` characters ('' when absent)."""
    return (request.args.get(name) or '').strip()[:max_length]


def like_pattern(text):
    """`%text%` with LIKE wildcards escaped, for `column.ilike(pattern, escape='\\\\')`."""
    escaped = text.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return f'%{escaped}%'


def date_arg(name):
    """(raw, parsed) for an ISO date query arg; parsed is None when empty or invalid."""
    raw = (request.args.get(name) or '').strip()[:10]
    if not raw:
        return '', None
    try:
        return raw, date.fromisoformat(raw)
    except ValueError:
        return raw, None


class ListPagination:
    """The subset of Flask-SQLAlchemy's Pagination API the templates use, over a list.

    Use for rows that are built in Python (e.g. rows with computed percentages).
    """

    def __init__(self, items, page, per_page):
        self.per_page = clamp_per_page(per_page)
        self.page = max(int(page or 1), 1)
        self.total = len(items)
        start = (self.page - 1) * self.per_page
        self.items = items[start:start + self.per_page]

    @property
    def pages(self):
        return math.ceil(self.total / self.per_page) if self.total else 0

    @property
    def has_prev(self):
        return self.page > 1

    @property
    def has_next(self):
        return self.page < self.pages

    @property
    def prev_num(self):
        return self.page - 1 if self.has_prev else None

    @property
    def next_num(self):
        return self.page + 1 if self.has_next else None

    @property
    def first(self):
        """1-based index of the first item on this page (0 when the page is empty)."""
        return (self.page - 1) * self.per_page + 1 if self.items else 0

    @property
    def last(self):
        return self.first + len(self.items) - 1 if self.items else 0


def paginate(query, per_page, page=None):
    """Paginate a SQLAlchemy select/query with bounded per_page; never 404s on a far page."""
    return query.paginate(page=page or page_arg(), per_page=clamp_per_page(per_page),
                          error_out=False, max_per_page=PER_PAGE_MAX)


def paginate_list(items, per_page, page=None):
    """ListPagination over an in-memory list."""
    return ListPagination(list(items), page or page_arg(), per_page)
