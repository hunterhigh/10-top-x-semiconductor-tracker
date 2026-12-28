"""Verify a renamed handle against the stored permanent X user ID."""
import re
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import urlopen, Request


def resolve_user_id(user_id: str) -> str:
    """Resolve the public numeric profile URL, failing closed on unexpected redirects."""
    if not re.fullmatch(r'[0-9]+', str(user_id)):
        raise ValueError('invalid permanent user ID')
    request = Request(f'https://x.com/i/user/{user_id}', headers={'User-Agent': 'Mozilla/5.0'})
    try:
        with urlopen(request, timeout=20) as response:
            url = urlparse(response.geturl())
    except HTTPError as exc:
        if exc.code == 404:
            raise ValueError('account does not exist or has been renamed') from exc
        raise
    if url.scheme != 'https' or url.hostname not in {'x.com', 'www.x.com'}:
        raise ValueError('unexpected identity redirect')
    match = re.fullmatch(r'/([A-Za-z0-9_]{1,15})/?', url.path)
    if not match or match[1].casefold() in {'login', 'home', 'i', 'intent'}:
        raise ValueError('permanent ID did not resolve to a public profile')
    return match[1]


def verify_handle(profile, username, resolver=None):
    ident = str(profile.get('id') or '')
    if not ident.isdigit():
        raise ValueError('missing permanent user ID')
    if str(profile.get('user_name') or '').casefold() == username.casefold():
        return False
    resolved = (resolver or resolve_user_id)(ident)
    if resolved.casefold() != username.casefold():
        raise ValueError('new handle does not match the stored permanent user ID')
    return True
