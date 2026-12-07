"""Select the original author's words for Radar ranking and qualification."""
import re


_REQUEST = re.compile(
    r"\b(?:i (?:want|need|can't|cannot)|we (?:want|need|can't|cannot)|"
    r"(?:i'm|i am|we're|we are) (?:trying|looking|struggling)|how (?:can|do|would|should) (?:i|we)|"
    r"how (?:do|are) (?:you|designers|people)|(?:can|could) (?:i|we|anyone|someone)|"
    r"has anyone|what (?:are|do) (?:you|people)|what(?:'s| is) the (?:best|simplest|easiest)|"
    r"which .{0,55}(?:builder|recommend|worth)|any (?:cheap|good|advice|recommendations?)|"
    r"is (?:a|an) .{0,35}builder (?:overkill|worth))\b", re.I)
_BUILD = re.compile(
    r"\b(?:app builders?|website builders?|site builders?|landing pages?|client portals?|"
    r"internal (?:tools?|apps?)|booking (?:forms?|pages?|apps?)|waitlists?|"
    r"(?:build|builds|building|create|creating|launch|publish|make|turn)\b.{0,70}?"
    r"\b(?:app|apps|website|websites|web app|site|portal|dashboard|spreadsheet|prototype|mvp)|"
    r"(?:inventory|appointments?|bookings?)\b.{0,65}\b(?:spreadsheet|sheet|app|form))\b", re.I)


def author_passages(post):
    """Return contiguous author passages. Exclude Markdown quotes and fenced samples."""
    body = post.get('body') or ''
    title = ' '.join(post.get('title', '').split())
    # The provider synthesizes titles from the start of X and HN bodies, including
    # quoted material. That string cannot supply independent evidence.
    spans = [title] if title and title not in ' '.join(body.split()) and not title.startswith(('>','&gt;')) else []
    lines = []
    fence = ''
    for line in body.splitlines():
        stripped = line.lstrip()
        mark = re.match(r'^(`{3,}|~{3,})', stripped)
        if fence and mark and mark[1].startswith(fence):
            fence = ''
            continue
        if not fence and mark:
            fence = mark[1]
        if fence or stripped.startswith(('>', '&gt;')):
            if lines:
                spans.append(' '.join(' '.join(lines).split()))
                lines = []
            continue
        if stripped:
            lines.append(stripped)
    if lines:
        spans.append(' '.join(' '.join(lines).split()))
    return spans


def request_priority(passages):
    """Prefer a concrete build request in the same sentence; all other records remain eligible."""
    has_request = has_build = False
    for passage in passages:
        text = passage.replace('’', "'")
        for sentence in re.split(r'(?<=[.?!])\s+', text):
            request = _REQUEST.search(sentence)
            build = _BUILD.search(sentence)
            if request and build and abs(request.start() - build.start()) <= 240:
                return 2
            has_request |= bool(request)
            has_build |= bool(build)
    return int(has_request and has_build)


def fit_excerpts(passages, limit=2200):
    """Bound one model input while retaining the ending where people often state constraints."""
    if sum(map(len, passages)) <= limit:
        return passages
    def take(parts, available):
        selected = []
        for part in parts:
            if available <= 0:
                break
            selected.append(part[:available])
            available -= len(part)
        return selected
    half = limit // 2
    head = take(passages, half)
    tail = take((part[::-1] for part in reversed(passages)), limit-half)
    return head + [part[::-1] for part in reversed(tail)]
