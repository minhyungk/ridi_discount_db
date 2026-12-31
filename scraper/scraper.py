from curl_cffi import requests as http
import re
import json
import time
import sys
import psycopg2
from datetime import datetime
import os
import traceback
from html.parser import HTMLParser
from email.utils import parsedate_to_datetime
from datetime import timezone
from dotenv import load_dotenv

sys.stdout.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)

load_dotenv()

def _date_key(d):
    """date/datetime/str/None → 'YYYY-MM-DD' or None. DB와 API 사이 타입 차이 흡수."""
    if d is None:
        return None
    if hasattr(d, 'strftime'):
        return d.strftime("%Y-%m-%d")
    return str(d)[:10]


# ── 시리즈 정규화 ──────────────────────────────────────────────
# 세트 권수가 늘어나면 Ridi가 새 book_id를 발급하므로, 권수/세트종류를
# 제거한 "시리즈명 + 출판사"를 키로 같은 시리즈를 이어붙인다.
_SET_TYPE_RE = re.compile(r'(특별|완결|합본|단독|전권)\s*세트')
# 권수/세트/완결 등 메타정보만 담긴 괄호는 통째로 제거 — 예: (총 5권/완결), [전 8권]
_BRACKET_META_RE = re.compile(r'[\(\[\{【][^\)\]\}】]*?(?:권|세트|완결|합본|특별)[^\)\]\}】]*?[\)\]\}】]')
_VOL_RES = [
    re.compile(r'\d+\s*[-~〜–]\s*\d+\s*권'),   # 1-14권, 1~14권
    re.compile(r'(?:총|전)\s*\d+\s*권'),        # 총 14권, 전14권
    re.compile(r'\d+\s*권'),                    # 남은 14권
]


def extract_set_type(title):
    """제목에서 세트 종류 수식어 추출 ('특별 세트', '완결 세트', ...). 일반 세트는 None."""
    m = _SET_TYPE_RE.search(title or '')
    return f"{m.group(1)} 세트" if m else None


def series_display_name(title):
    """권수·세트종류·괄호를 제거한 순수 시리즈명. 실패 시 원제목 반환."""
    t = title or ''
    t = _BRACKET_META_RE.sub(' ', t)
    for rx in _VOL_RES:
        t = rx.sub(' ', t)
    t = _SET_TYPE_RE.sub(' ', t)
    t = re.sub(r'세트|완결', ' ', t)
    t = re.sub(r'[\[\]\(\)\{\}【】]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip(' -–—·,+&/').strip()
    return t or (title or '').strip()


_RANGE_START_RE = re.compile(r'(\d+)\s*[-~〜–]\s*\d+\s*권')


def _vol_start(title):
    """권수 범위의 시작 번호. '21~40권'이면 '21' — 분할 세트(1부/2부)를 서로 다른
    시리즈로 구분하기 위함. 범위가 없으면(예: '총 12권') 전체 세트로 보고 '1'."""
    m = _RANGE_START_RE.search(title or '')
    return m.group(1) if m else '1'


def series_norm_key(title, publisher):
    return f"{series_display_name(title).lower()}|{_vol_start(title)}|{(publisher or '').strip().lower()}"

db_config = {
    'dbname': os.getenv('DB_NAME'),
    'user': os.getenv('DB_USER'),
    'password': os.getenv('DB_PASSWORD'),
    'host': os.getenv('DB_HOST'),
    'port': os.getenv('DB_PORT'),
    'sslmode': os.getenv('DB_SSLMODE', 'disable'),  # Neon: require, local docker: disable
}

class ScrapeBlocked(RuntimeError):
    pass


class NextDataParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and dict(attrs).get('id') == '__NEXT_DATA__':
            self.active = True

    def handle_data(self, data):
        if self.active:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'script':
            self.active = False


class PriceHTMLParser(HTMLParser):
    """Collect server-rendered price rows without depending on CSS classes."""
    def __init__(self):
        super().__init__()
        self.stack = []
        self.purchase = None
        self.period = None

    def handle_starttag(self, tag, attrs):
        if tag == 'div':
            self.stack.append([dict(attrs), []])

    def handle_data(self, text):
        for _, parts in self.stack:
            parts.append(text)

    def handle_endtag(self, tag):
        if tag != 'div' or not self.stack:
            return
        attrs, parts = self.stack.pop()
        text = ' '.join(' '.join(parts).split())
        if self.purchase is None and text.startswith('소장 ') and '판매가' in text:
            self.purchase = text
        if attrs.get('data-behavior') == 'price-period':
            self.period = (attrs, text)

    def price(self):
        text = self.purchase
        if not text:
            raise ValueError('purchase price table missing from HTML')
        rows = []
        for label in ('전자책 단권 정가', '전자책 세트 정가', '전자책 정가', '판매가'):
            match = re.search(re.escape(label) + r'\s*(?:(\d+)%[↓]?\s*)?([\d,]+)원', text)
            if match:
                rows.append({'priceType': label, 'price': int(match[2].replace(',', '')),
                             'discountRate': int(match[1] or 0)})
        if not any(row['priceType'] == '판매가' for row in rows):
            raise ValueError('sale price missing from purchase table')
        period = {}
        if self.period:
            attrs, label = self.period
            end = datetime.strptime(attrs['data-behavior-price-period-end'], '%Y-%m-%d %H:%M:%S')
            period['endDate'] = end.isoformat() + '+09:00'
            start = re.search(r'혜택 기간\s*:\s*(?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})\([^)]*\)\s*(\d{1,2}):(\d{2})\s*~', label)
            if not start:
                raise ValueError('unrecognized discount period start')
            year = int(start[1]) if start[1] else end.year
            beginning = datetime(year, int(start[2]), int(start[3]), int(start[4]), int(start[5]))
            if not start[1] and beginning > end:
                beginning = beginning.replace(year=year - 1)
            period['startDate'] = beginning.isoformat() + '+09:00'
        return {'normal': {'purchase': rows}, 'discountEventPeriod': period}


class RidiScraper:
    PAGE_SIZE = 200  # Ridibooks API 최대
    DETAIL_SLEEP = 2.5  # 상세 페이지 요청 간격 (CF 레이트리밋 회피)
    MIN_SAVE_RATIO = 0.5  # 리스트 대비 저장 비율이 이보다 낮으면 런 실패 처리
    # 특가 세트 섹션 — 리스트 순서 = 처리 순서 = list_order 순서
    SECTIONS = [
        (748, "만화"),      # /comics/ebook "만화를 특가 세트로!"
        (15286, "라노벨"),  # /comics/light-novel "라노벨을 특가 세트로!"
    ]

    def __init__(self, db_config):
        self.list_api_base = "https://api.ridibooks.com/v2/selections/?section_id="
        self.detail_base_url = "https://ridibooks.com/books/"
        self.db_config = db_config
        self.parse_failures = 0
        # curl_cffi 세션 — Chrome TLS 지문 + 쿠키 유지 (__cf_bm 재사용)
        self.session = http.Session(impersonate="chrome")

    def get_db_connection(self):
        return psycopg2.connect(
            **self.db_config, connect_timeout=15,
            options='-c statement_timeout=120000 -c lock_timeout=15000',
            application_name='ridi-scraper',
        )

    def init_db(self, cur):
        """테이블 구조를 Next.js/Prisma와 동일하게 맞춤"""
        cur.execute("""
            CREATE TABLE IF NOT EXISTS books (
                book_id VARCHAR(20) PRIMARY KEY,
                title TEXT NOT NULL,
                full_price INTEGER,
                set_price INTEGER,
                discount_pct INTEGER,
                all_time_low INTEGER,
                list_order INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # 기존 테이블용 마이그레이션 (신규 컬럼 추가)
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS list_order INTEGER")
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS comic BOOLEAN")
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS publisher TEXT")
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS publication_date DATE")
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS set_total INTEGER")
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS introduction TEXT")
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS set_type TEXT")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS series (
                series_id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                norm_key TEXT UNIQUE NOT NULL
            )
        """)
        cur.execute("ALTER TABLE books ADD COLUMN IF NOT EXISTS series_id INTEGER REFERENCES series(series_id)")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id SERIAL PRIMARY KEY,
                book_id VARCHAR(20) REFERENCES books(book_id),
                set_price INTEGER,
                start_date TIMESTAMP,
                end_date TIMESTAMP,
                scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        # 세일 당시 정가/할인율 — 세트 권수 변화로 정가가 바뀌어도 과거를 복원 가능하게
        cur.execute("ALTER TABLE price_history ADD COLUMN IF NOT EXISTS full_price INTEGER")
        cur.execute("ALTER TABLE price_history ADD COLUMN IF NOT EXISTS discount_pct INTEGER")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                category_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                genre TEXT,
                parent_id INTEGER
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS book_categories (
                book_id VARCHAR(20) REFERENCES books(book_id) ON DELETE CASCADE,
                category_id INTEGER REFERENCES categories(category_id),
                PRIMARY KEY (book_id, category_id)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS authors (
                author_id SERIAL PRIMARY KEY,
                name TEXT UNIQUE NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS book_authors (
                book_id VARCHAR(20) REFERENCES books(book_id) ON DELETE CASCADE,
                author_id INTEGER REFERENCES authors(author_id),
                role TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (book_id, author_id, role)
            )
        """)
        # pg_trgm: 제목/카테고리명 퍼지 검색용
        cur.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        cur.execute("CREATE INDEX IF NOT EXISTS books_title_trgm ON books USING GIN (title gin_trgm_ops)")
        cur.execute("CREATE INDEX IF NOT EXISTS categories_name_trgm ON categories USING GIN (name gin_trgm_ops)")
        cur.execute("CREATE INDEX IF NOT EXISTS books_active_order_idx ON books (list_order, discount_pct DESC) WHERE list_order IS NOT NULL")
        cur.execute("CREATE INDEX IF NOT EXISTS price_history_book_scraped_idx ON price_history (book_id, scraped_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS price_history_end_date_idx ON price_history (end_date)")
        cur.execute("CREATE INDEX IF NOT EXISTS book_categories_category_idx ON book_categories (category_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS books_series_idx ON books (series_id)")

    def _ensure_series(self, cur, title, publisher):
        """norm_key 기준 series upsert 후 series_id 반환. 표시명은 최신 제목 기준으로 갱신."""
        key = series_norm_key(title, publisher)
        name = series_display_name(title)
        cur.execute("""
            INSERT INTO series (name, norm_key) VALUES (%s, %s)
            ON CONFLICT (norm_key) DO UPDATE SET name = EXCLUDED.name
            RETURNING series_id
        """, (name, key))
        return cur.fetchone()[0]

    def backfill_series(self, cur):
        """series_id 없는 기존 책들(과거 세일 종료분 포함)에 시리즈 연결. 매 런 무해하게 재실행됨."""
        cur.execute("SELECT book_id, title, publisher FROM books WHERE series_id IS NULL")
        rows = cur.fetchall()
        for book_id, title, publisher in rows:
            sid = self._ensure_series(cur, title, publisher)
            cur.execute(
                "UPDATE books SET series_id = %s, set_type = COALESCE(set_type, %s) WHERE book_id = %s",
                (sid, extract_set_type(title), book_id),
            )
        if rows:
            print(f"[series] backfilled {len(rows)} books")

    def fetch_detail_html(self, book_id, max_retries=3):
        """Retry transient failures; stop the run when access remains limited."""
        url = f"{self.detail_base_url}{book_id}"
        for attempt in range(max_retries):
            wait = 10 * 2 ** attempt
            try:
                r = self.session.get(url, timeout=20)
            except Exception as exc:
                if attempt == max_retries - 1:
                    print(f"  [FAIL] {book_id} request failed: {exc}")
                    return None
            else:
                if r.status_code == 200:
                    if 'cf-chl-' in r.text or '<title>Just a moment...</title>' in r.text:
                        raise ScrapeBlocked(f"{book_id}: challenge page returned; stopping run")
                    return r.text
                if r.status_code == 403:
                    raise ScrapeBlocked(f"{book_id}: HTTP 403; stopping run")
                if r.status_code not in (429, 500, 502, 503, 504):
                    print(f"  [SKIP] {book_id} HTTP {r.status_code}")
                    return None
                if attempt == max_retries - 1:
                    if r.status_code == 429:
                        raise ScrapeBlocked(f"{book_id}: repeated HTTP 429; resume later")
                    print(f"  [FAIL] {book_id} HTTP {r.status_code}, exhausted attempts")
                    return None
                retry_after = r.headers.get('Retry-After')
                if retry_after:
                    try:
                        wait = max(wait, float(retry_after))
                    except ValueError:
                        try:
                            wait = max(wait, (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds())
                        except (ValueError, TypeError, OverflowError):
                            pass
                if wait > 300:
                    raise ScrapeBlocked(f"{book_id}: server requests {wait:.0f}s cooldown; resume later")
                print(f"  [WARN] {book_id} HTTP {r.status_code}, retry in {wait:.0f}s")
            time.sleep(wait)
        return None

    def _find_header_price(self, html):
        parser = NextDataParser()
        parser.feed(html)
        if not parser.parts:
            rendered = PriceHTMLParser()
            rendered.feed(html)
            return rendered.price()
        data = json.loads(''.join(parser.parts))
        # Find the known header type irrespective of its nesting path.
        pending = [data]
        while pending:
            node = pending.pop()
            if isinstance(node, dict):
                header = node.get('cell__BookDetailHomeHeader')
                if isinstance(header, dict) and isinstance(header.get('price'), dict):
                    return header['price']
                pending.extend(node.values())
            elif isinstance(node, list):
                pending.extend(node)
        raise ValueError('book header price missing from __NEXT_DATA__ (schema changed or unavailable)')

    def extract_detail(self, book_id):
        html = self.fetch_detail_html(book_id)
        if html is None:
            return None
        try:
            price = self._find_header_price(html)
            if price is None:
                print(f"  [SKIP] {book_id} header price not found in __NEXT_DATA__")
                return None

            purchase = (price.get('normal') or {}).get('purchase') or []
            rows = {p.get('priceType'): p for p in purchase}
            period = price.get('discountEventPeriod') or {}

            set_price = int((rows.get('판매가') or {}).get('price') or 0)
            if set_price <= 0:
                print(f"  [SKIP] {book_id} set_price=0 (not for sale / unavailable)")
                return None

            # 세트 정가 행이 없는 세트는 전자책 정가 행의 할인율을 사용
            list_row = rows.get('전자책 세트 정가') or rows.get('전자책 정가') or {}
            discount_pct = int(list_row.get('discountRate') or 0)

            if not 0 <= discount_pct < 100:
                raise ValueError("invalid discount rate")
            full_price = (
                round(set_price / (1 - discount_pct / 100))
                if discount_pct > 0
                else set_price
            )

            original_row = rows.get("전자책 단권 정가")
            if original_row:
                full_price = int(original_row["price"])
            if full_price < set_price:
                raise ValueError("original price below sale price")
            self.parse_failures = 0
            return {
                "start_date": period.get('startDate'),
                "end_date": period.get('endDate'),
                "full_price": full_price,
                "set_price": set_price,
                "discount_pct": discount_pct,
            }
        except Exception as e:
            print(f"  [ERR] Detail parse failed for {book_id}: {e}")
            self.parse_failures += 1
            if self.parse_failures >= 5:
                raise ScrapeBlocked("five consecutive detail parse failures; inspect response schema") from e
            return None

    def extract_metadata(self, book_data):
        """리스트 API의 book dict에서 메타데이터 추출 (상세 페이지 불필요)."""
        authors = []
        for a in (book_data.get('authors') or []):
            if isinstance(a, dict) and a.get('name'):
                authors.append({'name': a['name'], 'role': a.get('role') or ''})
            elif isinstance(a, str) and a:
                authors.append({'name': a, 'role': ''})

        categories = []
        for c in (book_data.get('categories') or []):
            if isinstance(c, dict) and c.get('category_id') and c.get('name'):
                categories.append({
                    'category_id': int(c['category_id']),
                    'name': c['name'],
                    'genre': c.get('genre'),
                    'parent_id': c.get('parent_id'),
                })

        pub = book_data.get('publisher')
        publisher = pub.get('name') if isinstance(pub, dict) else (pub if isinstance(pub, str) else None)

        set_obj = book_data.get('set')
        set_total = set_obj.get('total') if isinstance(set_obj, dict) else None

        # comic은 file.comic 위치에 있음
        file_obj = book_data.get('file') or {}
        comic = file_obj.get('comic')
        if not isinstance(comic, bool):
            comic = None

        publication_date = book_data.get('publication_date')  # ISO 문자열 (e.g., "2022-10-28T00:00:00+09:00")

        intro_obj = book_data.get('introduction')
        introduction = intro_obj.get('description') if isinstance(intro_obj, dict) else None
        if isinstance(introduction, str):
            introduction = introduction.strip() or None
        else:
            introduction = None

        return {
            "authors": authors,
            "categories": categories,
            "publisher": publisher,
            "set_total": set_total,
            "comic": comic,
            "publication_date": publication_date,
            "introduction": introduction,
        }

    def _upsert(self, cur, book_id, title, details, list_order):
        set_price = int(details.get('set_price', 0))
        discount_pct = int(details.get('discount_pct', 0))
        full_price = details.get('full_price', 0)
        series_id = self._ensure_series(cur, title, details.get('publisher'))
        set_type = extract_set_type(title)

        # Upsert into books (메타데이터 컬럼 포함)
        cur.execute("""
            INSERT INTO books (
                book_id, title, full_price, set_price, all_time_low, discount_pct, list_order,
                comic, publisher, publication_date, set_total, introduction, series_id, set_type
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (book_id) DO UPDATE SET
                title = EXCLUDED.title,
                full_price = EXCLUDED.full_price,
                set_price = EXCLUDED.set_price,
                discount_pct = EXCLUDED.discount_pct,
                list_order = EXCLUDED.list_order,
                comic = EXCLUDED.comic,
                publisher = EXCLUDED.publisher,
                publication_date = EXCLUDED.publication_date,
                set_total = EXCLUDED.set_total,
                introduction = COALESCE(EXCLUDED.introduction, books.introduction),
                series_id = EXCLUDED.series_id,
                set_type = EXCLUDED.set_type,
                all_time_low = CASE
                    WHEN books.all_time_low IS NULL OR books.all_time_low = 0 THEN EXCLUDED.set_price
                    ELSE LEAST(books.all_time_low, EXCLUDED.set_price)
                END,
                updated_at = CURRENT_TIMESTAMP;
        """, (
            book_id, title,
            full_price,
            set_price, set_price,
            discount_pct,
            list_order,
            details.get('comic'),
            details.get('publisher'),
            details.get('publication_date'),
            details.get('set_total'),
            details.get('introduction'),
            series_id,
            set_type,
        ))

        # categories: 신규/변경 시 upsert
        for cat in (details.get('categories') or []):
            cur.execute("""
                INSERT INTO categories (category_id, name, genre, parent_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (category_id) DO UPDATE SET
                    name = EXCLUDED.name,
                    genre = EXCLUDED.genre,
                    parent_id = EXCLUDED.parent_id
            """, (cat['category_id'], cat['name'], cat.get('genre'), cat.get('parent_id')))

        # book_categories: 책 단위로 전체 삭제 후 재삽입 (delete-then-insert)
        cur.execute("DELETE FROM book_categories WHERE book_id = %s", (book_id,))
        cat_rows = list({(book_id, c['category_id']) for c in (details.get('categories') or [])})
        if cat_rows:
            cur.executemany(
                "INSERT INTO book_categories (book_id, category_id) VALUES (%s, %s)",
                cat_rows
            )

        # authors: 이름 기준 upsert + book_authors 재삽입
        cur.execute("DELETE FROM book_authors WHERE book_id = %s", (book_id,))
        seen = set()
        for author in (details.get('authors') or []):
            name = author['name']
            role = author.get('role') or ''
            if (name, role) in seen:
                continue
            seen.add((name, role))
            cur.execute("""
                INSERT INTO authors (name) VALUES (%s)
                ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
                RETURNING author_id
            """, (name,))
            author_id = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO book_authors (book_id, author_id, role)
                VALUES (%s, %s, %s)
                ON CONFLICT DO NOTHING
            """, (book_id, author_id, role))

        # 가격 or 세일 시작일이 바뀌었을 때만 새 row 삽입.
        # 같은 가격이라도 start_date가 다르면 재세일 이벤트이므로 별개 row로 보존.
        cur.execute("""
            SELECT id, set_price, start_date, end_date FROM price_history
            WHERE book_id = %s
            ORDER BY scraped_at DESC LIMIT 1
        """, (book_id,))
        last = cur.fetchone()

        new_start = details.get('start_date')
        new_end = details.get('end_date')
        changed = (
            not last
            or last[1] != set_price
            or _date_key(last[2]) != _date_key(new_start)
        )

        if changed:
            cur.execute("""
                INSERT INTO price_history (book_id, set_price, start_date, end_date, full_price, discount_pct)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (book_id, set_price, new_start, new_end, full_price, discount_pct))
            status = "NEW"
        elif _date_key(last[3]) != _date_key(new_end):
            # 같은 세일인데 종료일만 바뀜 = 연장/단축 → 기존 row 갱신 (새 이벤트 아님)
            cur.execute("""
                UPDATE price_history
                SET end_date = %s,
                    full_price = COALESCE(full_price, %s),
                    discount_pct = COALESCE(discount_pct, %s)
                WHERE id = %s
            """, (new_end, full_price, discount_pct, last[0]))
            status = "extended"
        else:
            # 변화 없음 — 과거 기록의 빈 정가/할인율만 소급 채움 (기존 데이터 보존, NULL만)
            cur.execute("""
                UPDATE price_history
                SET full_price = COALESCE(full_price, %s),
                    discount_pct = COALESCE(discount_pct, %s)
                WHERE id = %s AND (full_price IS NULL OR discount_pct IS NULL)
            """, (full_price, discount_pct, last[0]))
            status = "same"

        display_title = (title[:25] + '..') if len(title) > 25 else title
        print(f"  {display_title:<30} | {set_price:>7,d}원 | -{discount_pct:>2d}% | {status}")

    def fetch_all_items(self):
        """SECTIONS 순서대로(만화 → 라노벨) 리스트를 모아 book_id 기준 중복 제거.
        두 섹션에 같은 책이 있으면 먼저 나온 섹션의 순서를 유지."""
        items = []
        seen = set()
        for section_id, label in self.SECTIONS:
            print(f"  [list] section {section_id} ({label})")
            section_items = self.fetch_section_items(section_id)
            added = 0
            for item in section_items:
                b_id = item['book']['book_id']
                if b_id in seen:
                    continue
                seen.add(b_id)
                items.append(item)
                added += 1
            dup = len(section_items) - added
            print(f"  [list] section {section_id} ({label}): {added} added" + (f", {dup} duplicates skipped" if dup else ""))
        return items

    def fetch_section_items(self, section_id):
        """offset 페이지네이션으로 한 섹션의 전체 세일 세트북 리스트 수집.
        List API도 Cloudflare 보호 안으로 들어와서 curl_cffi(Chrome 지문) 세션 사용."""
        items = []
        offset = 0
        while True:
            url = f"{self.list_api_base}{section_id}&limit={self.PAGE_SIZE}&offset={offset}"
            r = self.session.get(url, timeout=20)
            if r.status_code != 200:
                print(f"  [list] offset={offset} HTTP {r.status_code}, aborting")
                raise RuntimeError(f"incomplete section {section_id}: HTTP {r.status_code}")
            try:
                batch = r.json()['data']['items']
                if not isinstance(batch, list):
                    raise ValueError('items is not a list')
            except Exception:
                snippet = (r.text or '')[:200].replace('\n', ' ')
                print(f"  [list] offset={offset} non-JSON response: {snippet}")
                raise RuntimeError(f"incomplete section {section_id}: invalid response")
            if not batch:
                break
            items.extend(batch)
            print(f"  [list] offset={offset} fetched {len(batch)}")
            if len(batch) < self.PAGE_SIZE:
                break
            offset += self.PAGE_SIZE
            time.sleep(0.5)
        return items

    def invalidate_site_cache(self):
        url = os.getenv('CACHE_REVALIDATE_URL')
        secret = os.getenv('REVALIDATE_SECRET')
        if not url or not secret:
            raise RuntimeError('DB saved, but CACHE_REVALIDATE_URL / REVALIDATE_SECRET missing')
        if not url.startswith('https://'):
            raise RuntimeError('CACHE_REVALIDATE_URL must use HTTPS')
        for attempt in range(3):
            try:
                response = self.session.post(
                    url, headers={'Authorization': f'Bearer {secret}'},
                    timeout=20, allow_redirects=False,
                )
                if response.status_code == 200 and response.json().get('revalidated') is True:
                    print('[cache] Site cache invalidated')
                    return
                if response.status_code in (401, 403):
                    break
            except Exception:
                pass  # Never log request headers or credentials.
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
        raise RuntimeError('DB saved, but site cache invalidation failed; retry invalidation only')

    def run(self):
        conn = self.get_db_connection()
        cur = conn.cursor()
        try:
            self.init_db(cur)
            conn.commit()

            self.backfill_series(cur)
            conn.commit()

            items = self.fetch_all_items()
            print(f"\n[RidiDB] {len(items)} books found\n")

            saved_ids = []
            for i, item in enumerate(items, 1):
                book_data = item['book']
                b_id = book_data['book_id']
                title = book_data['title']

                print(f"  [{datetime.now().isoformat(timespec='seconds')}] [{i}/{len(items)}] FETCH {b_id}")
                price_details = self.extract_detail(b_id)
                if price_details:
                    metadata = self.extract_metadata(book_data)
                    details = {**price_details, **metadata}
                    print(f"  [{i}/{len(items)}] SAVE {b_id}")
                    self._upsert(cur, b_id, title, details, i - 1)
                    saved_ids.append(b_id)

                if i % 50 == 0:
                    print(f"  [DB] committing through item {i}")
                    conn.commit()
                    print(f"  [DB] commit complete ({len(saved_ids)} saved)")

                time.sleep(self.DETAIL_SLEEP)

            conn.commit()

            # 저장 건수가 비정상이면 기존 list_order를 유지하고 런을 실패 처리 —
            # 파싱이 깨져도 사이트가 비지 않고, Actions에서 실패가 드러남
            if not saved_ids or len(saved_ids) < len(items) * self.MIN_SAVE_RATIO:
                raise RuntimeError(f"only {len(saved_ids)}/{len(items)} books saved")

            # 완전히 수집한 목록에 없는 책만 NULL로 내림 (상세 실패 책은 유지) —
            # 검색 시 인기순 뒤쪽에 나오지만 히스토리 조회는 정상 작동
            cur.execute(
                "UPDATE books SET list_order = NULL WHERE list_order IS NOT NULL AND NOT (book_id = ANY(%s))",
                ([item["book"]["book_id"] for item in items],),
            )
            conn.commit()
            self.invalidate_site_cache()
            print(f"\n[RidiDB] Done — {len(saved_ids)}/{len(items)} books saved")
        except Exception as e:
            conn.rollback()
            print(f"\n[ERR] Scraper failed: {e}")
            traceback.print_exc()
            sys.exit(1)
        finally:
            cur.close()
            conn.close()

if __name__ == "__main__":
    scraper = RidiScraper(db_config)
    scraper.run()
