"""Read public Nitter pages where available and validate their visible records."""
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE = 'https://nitter.gq'
STATUS = re.compile(r'^/([A-Za-z0-9_]+)/status/(\d+)')


def public_get(session, url, deadline=None):
    """Retry transient public transport failures a bounded number of times."""
    time.sleep(1)
    for attempt in range(3):
        if deadline and time.monotonic() >= deadline:
            raise ValueError('public collection time budget exhausted')
        try:
            response = session.get(url, timeout=20)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            if attempt == 2 or (status is not None and status not in {502, 503, 504}):
                raise
            time.sleep(2 ** attempt)


def verify_profile_id(username, expected_id, *, base=BASE):
    """Require the public profile banner's permanent X ID to match storage."""
    if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', username) or not str(expected_id).isdigit():
        raise ValueError('invalid profile identity')
    with requests.Session() as session:
        response = public_get(session, f'{base}/{username}')
    if urlparse(response.url).netloc != urlparse(base).netloc:
        raise ValueError('unexpected profile redirect')
    soup = BeautifulSoup(response.content, 'html.parser')
    card = soup.select_one('.profile-card')
    banner = soup.select_one('img[alt$=" header"]')
    src = urlparse(banner.get('src', '')) if banner else None
    match = re.fullmatch(r'/profile_banners/(\d+)/[^/]+/[^/]+', src.path) if src else None
    if not card:
        raise ValueError('public profile missing')
    if not banner:
        raise ValueError('public profile has no verifiable permanent ID')
    if not match or src.hostname != 'pbs.twimg.com':
        raise ValueError('public profile does not expose a verifiable permanent ID')
    if match[1] != str(expected_id) or f'(@{username})'.casefold() not in banner.get('alt', '').casefold():
        raise ValueError('public profile permanent ID does not match')
    return True


def parse_stats(item):
    """Read only visible counts. Missing counts remain unknown."""
    fields = {'comment': 'reply_count', 'retweet': 'retweet_count',
              'quote': 'quote_count', 'heart': 'like_count', 'views': 'view_count'}
    result = dict.fromkeys(fields.values())
    for stat in item.select('.tweet-stats .tweet-stat'):
        icon = stat.select_one('span[class^="icon-"]')
        if not icon:
            continue
        field = fields.get(icon.get('class', [''])[0].removeprefix('icon-'))
        value = stat.get_text(strip=True).replace(',', '').replace(' ', '')
        match = re.fullmatch(r'(\d+(?:\.\d+)?)([KMB])?', value, re.I)
        if field and match:
            result[field] = int(float(match[1]) * {'K': 1000, 'M': 1000000, 'B': 1000000000}.get((match[2] or '').upper(), 1))
    return result


def article_text(session, base, path, username, ident, deadline=None):
    """Read a linked public X article, checking its identity before using it."""
    if not re.fullmatch(rf'/{re.escape(username)}/article/{ident}', path, re.I):
        raise ValueError('article identity mismatch')
    response = public_get(session, urljoin(base, path), deadline)
    if urlparse(response.url).netloc != urlparse(base).netloc or urlparse(response.url).path.casefold() != path.casefold():
        raise ValueError('unexpected article redirect')
    soup = BeautifulSoup(response.content, 'html.parser')
    article = soup.select_one('article')
    author = article.select_one('.author .fullname') if article else None
    title = article.select_one('h1') if article else None
    if not author or (author.get('href') or '').casefold() != f'/{username}'.casefold() or not title:
        raise ValueError('article author or title missing')
    # Exclude author metadata and navigation. Preserve paragraph order.
    parts = [n.get_text(' ', strip=True) for n in article.find_all(['h1', 'h2', 'h3', 'p', 'li'])]
    body = '\n'.join(part for part in parts if part)
    if len(body) <= len(title.get_text(strip=True)):
        raise ValueError('article body unavailable')
    return body


def lookup_status(username, ident, *, base=BASE):
    """Recover a known authored status from its public detail page."""
    if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', username) or not str(ident).isdigit():
        raise ValueError('invalid status identity')
    path = f'/{username}/status/{ident}'
    with requests.Session() as session:
        response = public_get(session, urljoin(base, path))
        if urlparse(response.url).netloc != urlparse(base).netloc:
            raise ValueError('unexpected status redirect')
        soup = BeautifulSoup(response.content, 'html.parser')
        main = soup.select_one('.main-tweet')
        if not main:
            raise ValueError('status detail unavailable')
        rows, _ = parse_page(str(main), username)
        row = next((r for r in rows if r['tweet_id'] == str(ident)), None)
        if not row:
            raise ValueError('status detail author or ID mismatch')
        article = row.pop('_article_path', None)
        if article:
            row['text'] = article_text(session, base, article, username, ident)
        row.pop('_pinned', None)
        return row


def parse_page(html, username, *, cutoff=None):
    soup = BeautifulSoup(html, 'html.parser')
    rows = {}
    previous = None
    for item in soup.select('.timeline-item'):
        # Only adjacent authored items in the same visible group qualify.
        # Any skipped item (including a collapsed-replies marker) breaks the run.
        prior, previous = previous, None
        # A retweet may link to the tracked user's own earlier post. It is not
        # a new authored post and must not be counted as one.
        if item.select_one('.retweet-header'):
            continue
        link = item.select_one('a.tweet-link')
        content = item.select_one('.tweet-content')
        author = item.select_one('.tweet-header .username')
        if link and author:
            status = STATUS.match(link.get('href') or '')
            if (status and status[1].casefold() == username.casefold()
                    and author.get_text(strip=True).lstrip('@').casefold() == username.casefold()
                    and not content and not (cutoff and not item.select_one('.pinned') and
                        datetime.fromtimestamp(((int(status[2]) >> 22) + 1288834974657) / 1000, timezone.utc) < cutoff)):
                raise ValueError('authored status missing body; timeline may be incomplete')
        if not (link and author):
            continue
        match = STATUS.match(link.get('href') or '')
        if not match or match[1].casefold() != username.casefold() or author.get_text(strip=True).lstrip('@').casefold() != username.casefold():
            continue
        ident = match[2]
        conversation_id = None
        if 'thread-line' in item.parent.get('class', []):
            previous = (item.parent, ident)
            if prior and prior[0] is item.parent:
                first = rows[prior[1]]
                conversation_id = first.get('conversation_id') or prior[1]
                first['conversation_id'] = conversation_id
        created = datetime.fromtimestamp(((int(ident) >> 22) + 1288834974657) / 1000, timezone.utc)
        if cutoff and created < cutoff and not item.select_one('.pinned'):
            # Keep a boundary marker without interpreting old article/media bodies.
            rows[ident] = {'tweet_id': ident, 'created_at': created.strftime('%a %b %d %H:%M:%S %z %Y'),
                           '_pinned': False, '_boundary_only': True, 'conversation_id': conversation_id}
            continue
        parent = next((a for a in item.select('.replying-to a') if not a.find_parent(class_='quote')), None)
        parent_name = parent.get_text(strip=True).lstrip('@') if parent else None
        parent_id = None
        if not parent_name and any(c in item.get('class', []) for c in ('thread-last', 'thread-middle')):
            sibling = item.find_previous_sibling(class_='timeline-item')
            while sibling:
                previous_link = sibling.select_one('a.tweet-link')
                previous_match = STATUS.match(previous_link.get('href') or '') if previous_link else None
                if previous_match:
                    # Thread layout shows adjacent context, which is not proof
                    # of the direct parent ID. Preserve only the observed author.
                    parent_name = previous_match[1]
                    break
                sibling = sibling.find_previous_sibling(class_='timeline-item')
        if not content:
            raise ValueError('authored status missing body; timeline may be incomplete')
        for br in content.select('br'):
            br.replace_with('\n')
        text = content.get_text('', strip=False).strip()
        article_link = item.select_one('.card a.card-container[href*="/article/"]') if not text else None
        article_path = article_link.get('href') if article_link else None
        # Only the author's own attachments count, never a nested quoted post.
        body = content.parent
        attachments = body.find_all(class_='attachments', recursive=False) if body else []
        media = [a.get('href') for group in attachments for a in group.select('.attachment a.still-image')
                 if a.get('href')]
        for group in attachments:
            media.extend(a.get('href') for a in group.select('video source[src], video[src], a[href*=".mp4"]')
                         if a.get('href') or a.get('src'))
        block = body.find(class_='quote', recursive=False)
        quote = block.find(class_='quote-link', recursive=False) if block else None
        quoted = STATUS.match(quote.get('href') or '') if quote else None
        if not text and not article_path and not media and not quoted:
            raise ValueError(f'authored status {ident} has empty body; media-only or incomplete rendering')
        kind = 'post' if not parent_name else ('self_thread' if parent_name.casefold() == username.casefold() else 'reply')
        stats = parse_stats(item)
        rows[ident] = {'tweet_id': ident, 'kind': kind, 'url': f'https://x.com/{username}/status/{ident}',
                       'created_at': created.strftime('%a %b %d %H:%M:%S %z %Y'), 'text': text,
                       'author_username': username, 'is_reply': bool(parent_name),
                       'in_reply_to_username': parent_name, 'in_reply_to_id': parent_id,
                       'lang': None, **stats, 'bookmark_count': None,
                       'conversation_id': conversation_id, 'is_retweet': False, 'is_quote': bool(item.select_one('.quote')),
                       'quoted_tweet_id': quoted[2] if quoted else None, 'retweeted_tweet_id': None, 'entities': None,
                       'cashtags': list(dict.fromkeys(tag.upper() for tag in re.findall(r'(?<![A-Za-z0-9_])\$([A-Za-z][A-Za-z0-9.-]{0,14})', text)))}
        if block:
            author_row = block.find(class_='tweet-name-row', recursive=False)
            handle = author_row.select_one('.username') if author_row else None
            quote_text = block.find(class_='quote-text', recursive=False)
            if handle and handle.get_text(strip=True):
                rows[ident]['quoted_author'] = handle.get_text(strip=True).lstrip('@')
            if quote_text:
                for nested in quote_text.select('.quote'):
                    nested.decompose()
                for br in quote_text.select('br'):
                    br.replace_with('\n')
                excerpt = quote_text.get_text().strip()[:2000]
                if excerpt:
                    rows[ident]['quoted_text'] = excerpt
        rows[ident]['_pinned'] = bool(item.select_one('.pinned'))
        if media:
            rows[ident]['media_urls'] = media
        if article_path:
            rows[ident]['_article_path'] = article_path
    more = soup.select_one('.show-more a[href*="cursor="]')
    # Some final pages link back to the profile rather than to another cursor.
    next_url = more.get('href') if more and 'cursor=' in (more.get('href') or '') else None
    return list(rows.values()), next_url


def collect(username, *, base=BASE, cutoff=None, max_pages=10, receipts=None, max_seconds=600):
    if not re.fullmatch(r'[A-Za-z0-9_]{1,15}', username):
        raise ValueError('invalid username')
    if cutoff is not None and cutoff.tzinfo is None:
        raise ValueError('cutoff must include timezone')
    if max_pages < 1:
        raise ValueError('page budget must be positive')
    deadline = time.monotonic() + max_seconds
    articles = {}
    rows = {}
    boundaries = {}
    tab_ids = {}
    with requests.Session() as session:
        for tab in ('', '/with_replies'):
            url = f'{base}/{username}{tab}'
            visited = set()
            tab_ids[tab] = set()
            for _ in range(max_pages):
                if url in visited:
                    raise ValueError('pagination loop')
                visited.add(url)
                response = public_get(session, url, deadline)
                if receipts is not None:
                    receipts.append({'tab': tab or 'posts', 'page': len(visited),
                                     'http': response.status_code, 'age_seconds': response.headers.get('Age'),
                                     'response_date': response.headers.get('Date')})
                if urlparse(response.url).netloc != urlparse(base).netloc:
                    raise ValueError('unexpected redirect')
                page, next_url = parse_page(response.content, username, cutoff=cutoff)
                if not page and not next_url:
                    soup = BeautifulSoup(response.content, 'html.parser')
                    if visited and len(visited) > 1 and soup.select_one('.timeline-none'):
                        boundaries[tab or 'posts'] = 'unverified_end'
                        break
                    raise ValueError(f'no attributable timeline records for @{username}{tab}, page {len(visited)}')
                for row in page:
                    if not row.get('_pinned'):
                        tab_ids[tab].add(row['tweet_id'])
                    if row.get('_boundary_only'):
                        continue
                    path = row.pop('_article_path', None)
                    if path:
                        if path not in articles:
                            articles[path] = article_text(session, base, path, username, row['tweet_id'], deadline)
                        row['text'] = articles[path]
                        row['cashtags'] = list(dict.fromkeys(tag.upper() for tag in re.findall(
                            r'(?<![A-Za-z0-9_])\$([A-Za-z][A-Za-z0-9.-]{0,14})', row['text'])))
                for row in page:
                    earlier = rows.get(row['tweet_id'])
                    if earlier and earlier.get('conversation_id'):
                        row['conversation_id'] = earlier['conversation_id']
                    rows[row['tweet_id']] = row
                dates = [datetime.strptime(r['created_at'], '%a %b %d %H:%M:%S %z %Y')
                         for r in page if not r.get('_pinned')]
                if dates and cutoff and max(dates) < cutoff:
                    boundaries[tab or 'posts'] = 'cutoff'
                    break
                if not next_url:
                    # Public mirrors can cap timelines without exposing another
                    # cursor. A terminal page alone cannot prove the time window.
                    boundaries[tab or 'posts'] = (
                        'unverified_end' if cutoff and (not dates or min(dates) >= cutoff) else 'end'
                    )
                    break
                url = urljoin(base, next_url)
                if urlparse(url).netloc != urlparse(base).netloc:
                    raise ValueError('unexpected pagination host')
            else:
                raise ValueError('page budget exhausted')
    # The replies timeline includes original posts as well. It can supply
    # boundary evidence for a capped posts tab when all observed posts agree.
    if (boundaries.get('posts') == 'unverified_end'
            and boundaries.get('/with_replies') == 'cutoff'
            and tab_ids[''].issubset(tab_ids['/with_replies'])):
        boundaries['posts'] = 'cutoff'
    if cutoff:
        rows = {ident: row for ident, row in rows.items()
                if datetime.strptime(row['created_at'], '%a %b %d %H:%M:%S %z %Y') >= cutoff}
    for row in rows.values():
        row.pop('_pinned', None)
    return list(rows.values()), boundaries
