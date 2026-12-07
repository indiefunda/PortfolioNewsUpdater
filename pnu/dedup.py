"""Text helpers, title normalization, junk-domain gate, and story deduplication."""

from datetime import datetime, timedelta
import html
import re
import sqlite3
import urllib.parse

from pnu import state
from pnu.config import (
    CJK_RE,
    DUP_PURGE_SIMILARITY,
    EASTERN,
    EVENT_REPEAT_WINDOW_DAYS,
    STORY_CONTAINMENT_MIN,
    STORY_JACCARD_MIN,
)

# ---------------------------------------------------------------------------
# Text helpers
# ---------------------------------------------------------------------------
def is_chinese(text):
    return bool(text and CJK_RE.search(text))


# A 2-character CJK company name is only a REAL mention when it sits at a
# boundary. Otherwise it is a coincidental substring of an unrelated word:
#   "1.47亿元保偏光纤"   -> 元保 = 元(from 亿元) + 保(from 保偏)  -> junk
#   "80美元保护套"        -> 元保 = 元(from 美元) + 保(from 保护套) -> junk
#   "智元保持断层式领先"  -> 元保 = 元 + 保(from 保持)            -> junk
# A mention counts when the character BEFORE is not CJK (start / punctuation /
# space), or is a common connector (与元保合作), or the character AFTER is not
# CJK, or is a legitimate name continuation (元保科技 / 元保保险 / 元保集团).
# A DIGIT before it is always part of a number phrase ("600元保险" = 600-yuan
# insurance), so that never counts.
NAME_PREFIXES = set("与和及由为被向从在据是对给跟同了将已拟欲再又称说报"
                    "，。、；：）」】)(")
# A company name that is also the prefix of an UNRELATED organisation. Only
# clearly-measured collisions belong here: the general rule below accepts a match
# on EITHER side, and tightening it to "both sides must be clear" was measured
# to reject 18 of 112 real headlines (陆控第三季营收, 元保披露高管减持,
# 元保联合清华), so this list stays narrow and evidence-based.
#   乐信圣文  - a mobile-game studio that is not LexinFintech (stored as LX news
#               on every run until 2026-11-01).
NAME_PREFIX_COLLISIONS = {
    "乐信": ("圣文",),
}
# Only the FIRST character of each legitimate continuation word belongs here:
# 保(保险) 科(科技) 集(集团) 控(控股) 信(信息) 服(服务) 网(网络) 数(数据)
# 金(金服/金融) 有(有限) 公(公司) 银(银行) 经(经纪) 平(平台) 商(商城) 贷
# 支(支付) 理(理财) 国(国际) 香(香港) 中(中国) 证(证券) 投(投资) 资(资产)
# 管(管理) 融(金融). Including later characters (息, 务, 络...) would accept a
# coincidental match: "音乐信息" would look like 乐信 + 息.
NAME_CONTINUATIONS = set("保科集控信服网数金有公银经平商贷支理国香中证投资管融")
# News words that legitimately FOLLOW a company name in a headline
# ("美股乐信财报超预期" = 乐信 + 财报, "元保股价上涨" = 元保 + 股价). Without these
# the boundary rule dropped real coverage, because both neighbours are CJK.
NEWS_CONTINUATIONS = set("财股业发涨跌被获宣公将价报季盈净")
# Currency / measure characters that turn a leading 元 into a money phrase
# ("美<元保>证金" = USD deposit, "亿<元保>偏光纤" = billion-yuan PM fiber).
UNIT_PREFIXES = set("美欧港日加澳亿万")


def _term_in_text(term, text):
    """
    Does 'term' appear in 'text' as a REAL mention (not a coincidental
    substring)? Long (>=3 char) CJK terms use substring matching; Latin/English
    terms match case-insensitively with alphanumeric word boundaries (so 'Qfin'
    matches 'QFIN Holdings...' without matching inside unrelated words);
    2-character CJK terms use the boundary rule above.
    """
    if not term or not text:
        return False
    term = str(term)
    text = str(text)
    if not is_chinese(term):
        low_t = term.lower()
        low_h = text.lower()
        if re.fullmatch(r"[a-z0-9 .\-&]+", low_t):
            return bool(re.search(
                r"(?<![a-z0-9])" + re.escape(low_t) + r"(?![a-z0-9])", low_h))
        return low_t in low_h
    n = len(term)
    if n >= 3:
        return term in text
    idx = text.find(term)
    while idx >= 0:
        before = text[idx - 1] if idx > 0 else ""
        after = text[idx + n:idx + n + 1]
        # Part of a number/money phrase, not a company name.
        if before.isdigit() or (term[:1] in "元角分" and before in UNIT_PREFIXES):
            idx = text.find(term, idx + 1)
            continue
        # A name that is also the prefix of an UNRELATED organisation. Only the
        # clearly-measured cases go here: the general boundary rule below must
        # stay permissive (accepting on either side), because tightening it to
        # "both sides must be clear" rejected real coverage - 陆控第三季营收,
        # 元保披露高管减持, 元保联合清华 - 18 of 112 real headlines in the
        # 2026-11-01 benchmark, including 9/10-rated ones.
        if text.startswith(NAME_PREFIX_COLLISIONS.get(term, ()), idx + n):
            idx = text.find(term, idx + 1)
            continue
        if (not before) or (not is_chinese(before)) or (before in NAME_PREFIXES) \
                or (not after) or (not is_chinese(after)) \
                or (after in NAME_CONTINUATIONS) or (after in NEWS_CONTINUATIONS):
            return True
        idx = text.find(term, idx + 1)
    return False


def strip_tags(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


# Wire items are formatted "SUBJECT：detail" - "美联储卡什卡利：不清楚利率需要提高
# 到什么水平". The same subject filing three entries in one run is ONE story for
# a reader, so only the first per subject is kept (the caller tracks the set).
WIRE_SUBJECT_RE = re.compile(r"^\s*([^：:，。；！？\s]{2,14})[：:]")


def wire_subject_key(text):
    """Speaker/subject prefix of a wire item ('' when there is none)."""
    m = WIRE_SUBJECT_RE.match(text or "")
    return m.group(1).strip() if m else ""



# ---------------------------------------------------------------------------
# Relevance + duplicate detection (the "why is this in my digest?" layer)
# ---------------------------------------------------------------------------
# Titles carry a lot of machine noise that must not count as "content" when
# comparing two headlines: Google News appends " - Publisher", most items end
# with the outlet name after a dash/pipe, and HUIZ's own name keeps appearing
# inside story titles.
_TITLE_NOISE_RE = re.compile(
    r"(?i)\b(h1|q[1-4]|fy\s?\d{2}|20\d{2})\b|谷歌新闻|新浪财经|网易订阅|"
    r"东方财富|腾讯新闻|搜狐|百度|今日头条|\s+[-–—]\s+[^-–—]{2,28}$|\s+\|\s+[^|]{2,28}$")
_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with",
    "at", "by", "as", "is", "are", "its", "it", "after", "before", "from",
    "news", "stock", "stocks", "shares", "says", "said", "new", "will",
    "co", "ltd", "inc", "corp", "company", "companies", "q2", "q1", "q3",
    "q4", "results", "report", "reports", "announces", "announced",
}


def _clean_title(title):
    """Lowercased title with publisher/noise suffixes stripped."""
    t = strip_tags(str(title or "")).lower()
    t = re.sub(r"\s+", " ", t)
    t = _TITLE_NOISE_RE.sub(" ", t)
    return t.strip(" -|·—–:：,，。.")


_SHORT_STORY_TOKENS = frozenset({"up", "sp", "s&p"})


def story_tokens(title):
    """
    Comparable token set for a headline: latin words + CJK bigrams.

    CJK is split into overlapping bigrams because there is no word
    segmentation here - it makes 保险行业景气度 and 保险行业景气 comparable while
    keeping unrelated sentences apart. Returns a set (empty when the title is
    too short to compare safely).
    """
    t = _clean_title(title)
    if not t:
        return set()
    tokens = set()
    for w in re.findall(r"s&p|[a-z0-9][a-z0-9.%]*", t):
        w = w.rstrip(".")
        if (len(w) >= 3 or w in _SHORT_STORY_TOKENS) and w not in _STOPWORDS:
            tokens.add(w)
    for run in re.findall(r"[\u4e00-\u9fff]+", t):
        if len(run) == 1:
            continue
        for i in range(len(run) - 1):
            tokens.add(run[i:i + 2])
    return tokens


def strip_outlet_tail(title):
    """
    Drop a trailing ' - Publisher' suffix ("... - Moomoo", "... - 文学城").

    This matters for RELEVANCE, not just for dedup: Google News appends the
    publisher to every title, and the publisher can itself be a portfolio brand.
    Measured 2026-11-01: a 住友电工 earnings item was stored as TIGR news purely
    because it was published by Moomoo (TIGR's own app), and a Tiger Safari
    travel piece matched "Tiger Brokers". The suffix is not part of the story.
    """
    t = str(title or "").strip()
    parts = re.split(r"\s+[-–—|]\s+", t)
    if len(parts) > 1:
        tail = parts[-1]
        if len(tail) <= 20 and not re.search(r"\d", tail):
            return " - ".join(parts[:-1])
    return t


def normalize_title(title):
    """
    Comparable form of a headline: drop a trailing ' - publisher' suffix, then
    all punctuation and whitespace, lowercased. The SAME story syndicated to two
    outlets ("… - 新浪财经" / "… - East Money") collapses to one key, which the
    per-source seen hash (source + url + title) cannot do because the URL and
    often the title differ slightly.

    The publisher tail is only removed when it really looks like an outlet name:
    SHORT and free of digits. Chinese portals and company pages also use the form
    "<company> - <the actual story>" ("奇富科技 - 宣布3亿美元回购计划"); cutting at
    the first separator reduced every such headline to the company name alone, so
    a buyback looked like a duplicate of the earnings release and was dropped
    before it was even stored.
    """
    t = strip_outlet_tail(title)
    return re.sub(r"[\s\W_]+", "", t, flags=re.UNICODE).lower()[:80]


# How far back the same-title guard looks. A story re-published under a new URL
# within this window is not stored again (the digest gates are separate).
SAME_TITLE_WINDOW_HOURS = 72


def recent_stored_titles(conn, ticker, hours=SAME_TITLE_WINDOW_HOURS):
    """Normalized titles (raw AND translated) already stored for this ticker."""
    if conn is None:
        return set()
    cutoff = (datetime.now(EASTERN) - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    try:
        rows = conn.execute(
            "SELECT title_raw, title_en FROM news WHERE ticker=? AND first_seen >= ?",
            (ticker, cutoff)).fetchall()
    except sqlite3.Error:
        return set()
    out = set()
    for raw, en in rows:
        for value in (raw, en):
            key = normalize_title(value)
            if key:
                out.add(key)
    return out


def _jaccard(a, b):
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if not inter:
        return 0.0
    return inter / float(len(a | b))


def _containment(a, b):
    """How much of the SMALLER token set appears in the larger one."""
    if not a or not b:
        return 0.0
    return len(a & b) / float(min(len(a), len(b)))


def _same_story(a, b):
    """
    Are two token sets the same story (a re-report, a syndicated copy, a
    different outlet's headline for one event)? Containment catches the
    "same headline, one with extra words" case that Jaccard alone misses.

    TINY sets must be IDENTICAL. The previous rule used containment >= 0.999
    whenever either side had fewer than three tokens, and containment divides by
    the SMALLER set - so a one-token headline matched anything containing that
    token. After _TITLE_NOISE_RE and the stopword list strip "results"/"report"/
    "announces"/years, real headlines shrink to a single token, and a replay of
    167 stored LX headlines collapsed 40 of them, including a Citi downgrade, an
    insider RSU exercise and a 6-K - none of which is a duplicate of the others.
    """
    if not a or not b:
        return False
    if min(len(a), len(b)) < 3:
        return a == b
    if _containment(a, b) >= STORY_CONTAINMENT_MIN:
        return True
    return _jaccard(a, b) >= STORY_JACCARD_MIN


# Event-level guard: a corporate EVENT (an earnings release for a given fiscal
# period, a shareholder vote, a convertible-note extension, an SEC ownership
# filing) is news ONCE. Every later article about it - a different outlet, a
# translated headline, an analyst write-up, an Investing.com stub - is coverage,
# not news, and is what made the digest feel like it was repeating itself.
#
# The period is taken from the title when stated (explicitly or as a period-end
# date), never guessed from the clock, so last quarter's report cannot block
# this quarter's.
_CN_NUM = {"一": "1", "二": "2", "三": "3", "四": "4"}
_ORD_Q = {"first": "1", "second": "2", "third": "3", "fourth": "4"}


def _norm_cn_num(s):
    """'二' -> '2' so Chinese and English phrasings of a quarter agree."""
    return _CN_NUM.get(str(s), str(s))


_EVENT_PERIOD_PATTERNS = [
    # Q2 2026 / 2Q26 / 2Q 2026 / 2026 Q2 / 2026年(第)二季度 / 第二季度
    (r"\b(?:Q|q)([1-4])\s*(?:FY)?\s*(20\d{2})\b",
     lambda m: f"{m.group(2)}Q{m.group(1)}"),
    (r"\b([1-4])(?:Q|q)\s*(?:FY)?\s*(?:20)?(\d{2})\b",
     lambda m: f"20{m.group(2)}Q{m.group(1)}"),
    (r"\b(20\d{2})\s*(?:FY)?\s*(?:Q|q)([1-4])\b",
     lambda m: f"{m.group(1)}Q{m.group(2)}"),
    (r"(20\d{2})\s*年\s*第?\s*([一二三四1-4])\s*季度",
     lambda m: f"{m.group(1)}Q{_norm_cn_num(m.group(2))}"),
    (r"第\s*([一二三四1-4])\s*季度",
     lambda m: f"Q{_norm_cn_num(m.group(1))}"),
    # English ordinals: 'Second Quarter 2026' / 'Second-Quarter 2026'
    (r"\b(second|third|fourth|first)[\s-]*quarter\b.{0,24}?(20\d{2})",
     lambda m: f"{m.group(2)}Q{_ORD_Q[m.group(1).lower()]}"),
    (r"\b(20\d{2})\b.{0,24}?\b(second|third|fourth|first)[\s-]*quarter\b",
     lambda m: f"{m.group(1)}Q{_ORD_Q[m.group(2).lower()]}"),
    # H1 2026 / 上半年 / 2026年上半年
    (r"\bH([12])\s*(20\d{2})\b", lambda m: f"{m.group(2)}H{m.group(1)}"),
    (r"(20\d{2})\s*年\s*上半年", lambda m: f"{m.group(1)}H1"),
    (r"上半年", lambda m: "H1"),
    # FY2026 / 全年 / 年度
    (r"\bFY\s*(20\d{2})\b", lambda m: f"{m.group(1)}FY"),
    (r"(20\d{2})\s*年\s*全年度?", lambda m: f"{m.group(1)}FY"),
    (r"全年度|全年业绩|年度业绩", lambda m: "FY"),
    # A period END date is an explicit, unambiguous fiscal marker
    # (2026-06-30 == Q2 2026 for a calendar-year filer). Both the numeric and
    # the month-name form are handled - "for the quarter ended June 30, 2026"
    # is the single most common earnings-release phrasing there is.
    (r"20(\d{2})[-/年]\s*0?6[-/月]\s*30", lambda m: f"20{m.group(1)}Q2"),
    (r"20(\d{2})[-/年]\s*0?3[-/月]\s*31", lambda m: f"20{m.group(1)}Q1"),
    (r"20(\d{2})[-/年]\s*0?9[-/月]\s*30", lambda m: f"20{m.group(1)}Q3"),
    (r"20(\d{2})[-/年]\s*12[-/月]\s*31", lambda m: f"20{m.group(1)}Q4"),
    (r"\b(june|jun)\s*30,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q2"),
    (r"\b(march|mar)\s*31,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q1"),
    (r"\b(september|sept|sep)\s*30,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q3"),
    (r"\b(december|dec)\s*31,?\s*(20\d{2})",
     lambda m: f"{m.group(2)}Q4"),
]
# ORDER MATTERS: the first matching pattern names the event, so a specific
# event must come before a general one ("...EGM to Extend Convertible Notes"
# is a convertible-note event, not a generic EGM).
_EVENT_NAME_PATTERNS = [
    # NOTE: `\bresults\b` and the Chinese interim/annual-report words matter.
    # Without them the commonest real phrasings produced NO event key at all -
    # "Qifu Technology Q3 2026 Results", "…2Q26 Results", 乐信中报, 上半年业绩 -
    # so the same quarter could be pushed again and again from different outlets
    # whenever the token-similarity fallback also missed (verified 2026-10-07).
    (r"earnings call|earnings results|financial results|quarter(?:ly)? ended|"
     r"results for the (?:quarter|year|period)|full[- ]year results|"
     r"\bresults\b|"
     r"季度业绩|业绩电话会议|业绩发布|财报|年度业绩|业绩公告|业绩说明会|"
     r"中期业绩|业绩报告|中报|半年报|半年度业绩|上半年业绩|全年业绩|年报|"
     r"年度报告|业绩快报|业绩预告|净利润",
     "earnings"),
    (r"converts?ible (?:notes?|bond)|可转换(?:债券|票据)", "connote"),
    (r"share (?:issuance|placement)|配股|增发|供股", "shareissue"),
    (r"dividend|分红|派息", "dividend"),
    (r"share repurchase|buyback|回购", "buyback"),
    (r"extraordinary general meeting|\bEGM\b|临时股东大会|股东特别大会", "egm"),
    # SEC ownership / insider sale filings (often echoed by Investing.com,
    # Minichart, etc. days after EDGAR). Periodless so a filing date on
    # 12-31/06-30 never splits across different period tags.
    (r"\bform\s+144\b|144表格", "form144"),
    (r"\bform\s+4\b", "form4"),
    (r"\b(?:sc|schedule)\s*13g\b", "sc13g"),
    (r"\b(?:sc|schedule)\s*13d\b", "sc13d"),
]
_PERIODLESS_EVENTS = frozenset({"form144", "form4", "sc13g", "sc13d"})


def _event_period(title):
    """('2026Q2' | 'H1' | 'FY' | None) - the fiscal period stated in a title."""
    # Chinese sources mix full-width （）／， with ASCII (a Chinese headline can
    # carry "（Lufax Holding Ltd. 2026 Q2 Results）"). Fold the full-width forms
    # to ASCII first, or the period patterns silently miss.
    title = (title or "").translate(str.maketrans("（）［］，／：", "()[],/:"))
    for pat, fmt in _EVENT_PERIOD_PATTERNS:
        m = re.search(pat, title, re.IGNORECASE)
        if m:
            return fmt(m)
    return None


def event_key(item):
    """
    A stable key for the corporate EVENT behind an item, or None.

    Combines the category (earnings / egm / dividend / form144 ...) with the
    fiscal period when the title states one (except periodless SEC filing keys).
    None means "this item is not a recurring corporate event", so the event
    guard steps aside and only the per-story repeat gate applies.
    """
    hay = " ".join(str(item.get(k) or "") for k in ("title", "title_en"))
    for pat, name in _EVENT_NAME_PATTERNS:
        if re.search(pat, hay, re.IGNORECASE):
            if name in _PERIODLESS_EVENTS:
                return name
            period = _event_period(hay)
            return f"{name}:{period}" if period else name
    return None


# Which source wins when several outlets carry the same story. The order
# encodes SIGNAL, not volume: a Chinese-language report, a filing or the
# company's own site beats a syndication aggregator.
STORY_SOURCE_RANK = {
    "SEC": 0, "HKEX": 0, "RSS": 1, "GoogleNewsSite": 2, "DeepSeekHK": 2,
    "DeepSeekCorp": 2, "GoogleNewsZH": 3, "Guba": 3, "Eastmoney": 4,
    "DeepSeekPress": 4, "DeepSeekSearch": 5, "Eastmoney724": 5, "Sina724": 6,
    "YahooFinance": 6, "SeekingAlpha": 6, "Tavily": 7, "GoogleNews": 8,
    "Exa": 9, "Baidu": 10,
}

# Zero-detail boilerplate stubs (e.g. "Form 144 Yuanbao Inc. for 5 December By
# Investing.com") should always lose to an official SEC filing or a richer
# headline that names the seller/share count.
_BOILERPLATE_STUB_RE = re.compile(
    r"^\s*form\s+(?:3|4|144)\b.+\bby\s+investing\.com\s*$",
    re.IGNORECASE,
)


def _is_stub_title(title, source=""):
    if (source or "") in ("SEC", "HKEX"):
        return False
    return bool(_BOILERPLATE_STUB_RE.search(str(title or "")))


def _story_rank(item):
    """Lower is better: non-stub, source signal, then Chinese, then dated, then snippet."""
    src = item.get("source", "")
    return (
        1 if _is_stub_title(item.get("title") or item.get("title_en") or "", src) else 0,
        STORY_SOURCE_RANK.get(src, 50),
        0 if item.get("lang") == "zh" else 1,
        0 if (item.get("published_at") or item.get("date")) else 1,
        0 if item.get("snippet") else 1,
    )


# ---------------------------------------------------------------------------
# Duplicate purge - cleaning same-story copies out of the STORED news
# ---------------------------------------------------------------------------
# Antonym pairs that must never be collapsed, however similar the wording.
# "Fed to hike" and "Fed to cut" share nearly every token but are opposite
# stories, and deleting one would destroy real news. Only applied when each
# headline picks ONE side: a headline mentioning both ("hike in September, cut
# by 2027") has no single polarity, so it does not trigger the guard - which is
# exactly the Citi case above.
ANTONYM_PAIRS = (
    ("hike", "cut"), ("hike", "cuts"), ("hikes", "cut"), ("hikes", "cuts"),
    ("raise", "cut"), ("raise", "cuts"), ("raises", "cut"), ("raises", "cuts"),
    ("raise", "lower"), ("raises", "lowers"),
    ("rise", "fall"), ("rises", "falls"),
    ("up", "down"),
    ("beat", "miss"), ("beat", "misses"), ("beats", "miss"), ("beats", "misses"),
    ("profit", "loss"), ("profits", "losses"),
    ("surge", "plunge"), ("surges", "plunges"),
    ("gain", "loss"), ("gains", "losses"),
    ("upgrade", "downgrade"), ("upgrades", "downgrades"),
    ("buy", "sell"), ("buys", "sells"),
    ("加息", "降息"), ("上调", "下调"), ("增长", "下降"),
    ("盈利", "亏损"), ("买入", "卖出"), ("涨停", "跌停"),
)
# Plural forms are listed explicitly rather than stemmed. A trailing-s strip
# looks harmless until it turns "loss" into "los" and "misses" into "misse",
# silently disabling the very guard that is supposed to protect real news.


def _opposite_polarity(a, b):
    """True when two token sets state opposite directions of the same thing."""
    for x, y in ANTONYM_PAIRS:
        ax, ay = x in a, y in a
        bx, by = x in b, y in b
        if (ax + ay == 1) and (bx + by == 1) and (ax != bx):
            return True
    return False


def _duplicate_similarity(a, b):
    """max(containment, jaccard): containment catches "same headline, extra
    words", which is the usual reworded-syndication case."""
    return max(_containment(a, b), _jaccard(a, b))


# Ticker-like symbols: HUIZ, MAAS, CRD.A, NASDAQ. Used to stop template pages
# merging. A dry run over the live DB showed why this is essential: the titles
#     "Torrid Holdings Inc. (CURV) Stock Price, News, Quote & History"
#     "Maase Inc. (MAAS) Stock Price, News, Quote & History"
# score 0.667 - well over any sane threshold - because the generic Yahoo
# template supplies nearly every token and the company name is the only thing
# that varies. Deleting one would destroy a different company's news.
_SYMBOL_RE = re.compile(r"\b[A-Z]{2,6}(?:\.[A-Z])?\b")


def _symbols(title):
    return set(_SYMBOL_RE.findall(title or ""))


def _conflicting_symbols(title_a, title_b):
    """True when both titles name a symbol and they are DIFFERENT symbols."""
    sa, sb = _symbols(title_a), _symbols(title_b)
    return bool(sa and sb and not (sa & sb))


# Institutions that ACT in a headline. Two titles naming different actors are
# different news even when they share the subject and the analyst vocabulary:
#     "Citi Downgrades Qifu Technology (QFIN) to Sell, Cuts Target Price to $8"
#     "BofA cuts Qifu Technology stock price target to $11 on earnings outlook"
# score 0.6+ on the shared subject alone, and merging them would delete a real
# story. A false block here is harmless (a duplicate is merely kept), so the
# list is deliberately generous and matched on exact tokens.
ACTOR_TOKENS = frozenset({
    "citi", "citigroup", "jpmorgan", "bofa", "goldman", "morgan", "stanley",
    "ubs", "hsbc", "deutsche", "barclays", "nomura", "jefferies", "wedbush",
    "piper", "rbc", "mizuho", "macquarie", "bernstein", "cowen", "oppenheimer",
    "keybanc", "baird", "stifel", "truist", "wells", "fargo", "scotiabank",
    "fed", "pboc", "ecb", "boj", "csrc", "sec", "imf", "moody", "fitch",
    "sp", "s&p",
})


def _conflicting_actors(a, b):
    """True when both token sets name an actor and none in common."""
    aa, ab = ACTOR_TOKENS & a, ACTOR_TOKENS & b
    return bool(aa and ab and not (aa & ab))


def _within_event_window(first_seen_a, first_seen_b, window_days=EVENT_REPEAT_WINDOW_DAYS):
    """True when two YYYY-MM-DD[ HH:MM:SS] strings fall within window_days."""
    try:
        da = datetime.strptime(str(first_seen_a or "")[:19], "%Y-%m-%d %H:%M:%S")
        db = datetime.strptime(str(first_seen_b or "")[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        try:
            da = datetime.strptime(str(first_seen_a or "")[:10], "%Y-%m-%d")
            db = datetime.strptime(str(first_seen_b or "")[:10], "%Y-%m-%d")
        except ValueError:
            return True
    return abs((da - db).total_seconds()) <= window_days * 86400


def _dup_pair_matches(row_a, row_b, allow_pushed_victim=False):
    """Do these two STORED rows describe the same story?

    Every guard is checked against the pair directly - never through a chain of
    intermediate rows. The first dry run clustered transitively via a seed, so
    A~B and B~C pulled in A and C even when they were unrelated companies.

    `allow_pushed_victim` is for the archive clean-up: when several DELIVERED
    rows are the same event (the 8-outlets-one-announcement case), the event is
    still represented by the kept row, so the extra delivered copies may go.
    """
    title_a, title_b = row_a[4] or "", row_b[4] or ""
    if _conflicting_symbols(title_a, title_b):
        return False
    ta, tb = story_tokens(title_a), story_tokens(title_b)
    if not ta or not tb:
        return False
    if _opposite_polarity(ta, tb):
        return False
    if _conflicting_actors(ta, tb):
        return False
    ev_a = event_key({"title": title_a, "title_en": title_a})
    ev_b = event_key({"title": title_b, "title_en": title_b})
    if ev_a and ev_a == ev_b:
        if ":" in ev_a or (ev_a in _PERIODLESS_EVENTS and _within_event_window(row_a[7], row_b[7])):
            return True
    if min(len(ta), len(tb)) < 3:
        return ta == tb
    return _duplicate_similarity(ta, tb) >= DUP_PURGE_SIMILARITY


# Column order of the rows find_duplicate_groups() works with.
_DUP_COLS = ("id, ticker, source, lang, "
             "COALESCE(NULLIF(title_en, ''), title_raw, ''), "
             "importance, pushed, first_seen, url")


def _dup_keep_rank(row):
    """Lower is better. A PUSHED row is real delivery history and always wins;
    then non-stub headlines; then importance; then source-signal order."""
    _id, _ticker, source, lang, _title, importance, pushed, first_seen, _url = row
    return (
        0 if pushed else 1,
        1 if _is_stub_title(_title, source) else 0,
        -(importance if isinstance(importance, int) else 0),
        STORY_SOURCE_RANK.get(source or "", 50),
        0 if lang == "zh" else 1,
        first_seen or "",
    )


def find_duplicate_groups(conn, ticker=None, allow_pushed_victims=False):
    """Cluster stored rows into same-story groups.

    Returns a list of {"keeper": row, "victims": [rows]}. A row that was PUSHED
    is normally never a victim: it records something actually delivered, and
    deleting it would make the browse view disagree with what was sent. If a
    cluster holds several pushed rows, all are kept and only the unpushed extras
    go - unless `allow_pushed_victims`, where the extra DELIVERED copies of one
    event are removed as well (the kept row still represents that event, so
    nothing about the delivery record is lost).
    """
    from typing import Any
    sql = f"SELECT {_DUP_COLS} FROM news"
    params: tuple[Any, ...] = ()
    if ticker:
        sql += " WHERE ticker=?"
        params = (ticker,)
    rows = conn.execute(sql, params).fetchall()

    by_ticker: dict[str, list[Any]] = {}
    for r in rows:
        by_ticker.setdefault(r[1], []).append(r)

    groups = []
    for _tk, items in by_ticker.items():
        clusters: list[dict[str, Any]] = []
        for r in items:
            placed = False
            for cl in clusters:
                if _dup_pair_matches(r, cl["seed"]):
                    cl["rows"].append(r)
                    placed = True
                    break
            if not placed:
                clusters.append({"seed": r, "rows": [r]})
        for cl in clusters:
            if len(cl["rows"]) < 2:
                continue
            keeper = min(cl["rows"], key=_dup_keep_rank)
            # Re-check every candidate against the KEEPER, not against whatever
            # seed happened to start the cluster: the greedy pass can chain
            # unrelated rows together, and it is the keeper that survives.
            victims = [r for r in cl["rows"]
                       if r is not keeper
                       and (allow_pushed_victims or not r[6])
                       and _dup_pair_matches(keeper, r)]
            if victims:
                groups.append({"keeper": keeper, "victims": victims,
                               "cluster_size": len(cl["rows"])})
    return groups


def purge_duplicates(conn, ticker=None, dry_run=False, allow_pushed_victims=False):
    """Delete stored same-story duplicates, keeping the best copy of each.

    Returns (removed_count, groups). With dry_run the connection is only read.
    """
    groups = find_duplicate_groups(conn, ticker=ticker,
                                   allow_pushed_victims=allow_pushed_victims)
    victims = [r for g in groups for r in g["victims"]]
    if victims and not dry_run:
        conn.executemany("DELETE FROM news WHERE id=?", [(r[0],) for r in victims])
        conn.commit()
    return len(victims), groups


def _readonly_db():
    """The REAL database, opened read-only.

    Needed because _db() returns an empty :memory: database under --no-write,
    so a "dry run" through it would cheerfully report nothing to do no matter
    what the real database holds.
    """
    return sqlite3.connect(f"file:{state.DB_FILE}?mode=ro", uri=True, timeout=30)


def _print_duplicate_groups(groups, removed, dry_run):
    """Human-readable report of what was (or would be) removed."""
    if not groups:
        print("  [purge-dups] no same-story duplicates found.")
        return
    verb = "would remove" if dry_run else "removed"
    print(f"  [purge-dups] {len(groups)} duplicate group(s); "
          f"{verb} {removed} row(s).")
    for g in groups[:20]:
        k = g["keeper"]
        print(f"    keep [{k[1]}/{k[2]}] {(k[4] or '')[:78]}")
        for v in g["victims"]:
            print(f"    drop [{v[1]}/{v[2]}] {(v[4] or '')[:78]}")
    if len(groups) > 20:
        print(f"    ... and {len(groups) - 20} more group(s)")
    # Stable machine-readable line for the panel, which sizes the job with a
    # dry run and then asks the user before deleting anything. Parsing the
    # prose above would break the moment the wording changed.
    print(f"  [purge-dups] GROUPS={len(groups)} ROWS={removed}")

def dedupe_same_story(items):
    """
    Collapse the SAME story or SEC filing event arriving from several sources
    into one primary item (the per-source hash cannot see across sources, and
    the AI folding runs too late to stop the digest filling with multiple
    copies of one Form 144 or syndicated release). Keeps the best-sourced copy
    per story, marks the rest `_superseded` - they can never occupy a digest
    seat. Returns (kept, collapsed_count).
    """
    clusters: list[dict] = []  # {"tokens", "title", "ticker", "event_key", "members"}
    for it in items:
        raw_title = it.get("title", "") or ""
        tok = story_tokens(raw_title)
        raw_ev = event_key(it)
        ev = raw_ev if raw_ev in _PERIODLESS_EVENTS else None
        it["_story_tokens"] = tok
        placed = False
        if tok or ev:
            for cl in clusters:
                # Only compare within a ticker: the same sector headline under
                # two tickers is a relevance problem, not a duplicate one.
                if cl["ticker"] != it.get("ticker"):
                    continue
                if _conflicting_symbols(raw_title, cl["title"]):
                    continue
                if (_opposite_polarity(tok, cl["tokens"])
                        or _conflicting_actors(tok, cl["tokens"])):
                    continue
                if (ev and cl["event_key"] and ev == cl["event_key"]) \
                        or _same_story(tok, cl["tokens"]):
                    cl["members"].append(it)
                    if ev and not cl["event_key"]:
                        cl["event_key"] = ev
                    placed = True
                    break
        if not placed:
            clusters.append({"tokens": tok, "title": raw_title,
                             "ticker": it.get("ticker"), "event_key": ev,
                             "members": [it]})
    kept, collapsed = [], 0
    for cl in clusters:
        primary = min(cl["members"], key=_story_rank)
        kept.append(primary)
        sup_sids = list(primary.get("_superseded_staging_ids") or [])
        for it in cl["members"]:
            if it is not primary:
                it["_superseded"] = True
                if it.get("_staging_id"):
                    sup_sids.append(it["_staging_id"])
                collapsed += 1
        if sup_sids:
            primary["_superseded_staging_ids"] = sup_sids
    return kept, collapsed

# ---------------------------------------------------------------------------
# Domain quality gate - junk / content-farm hostnames
# ---------------------------------------------------------------------------
# EXA and Tavily both return SEO content farms: a page that scrapes one real
# financial story, stuffs every company name it can find into the body, and
# publishes it on a disposable domain. The relevance gate CANNOT catch them,
# because the keyword genuinely is present - that is the entire trick. The
# result is the same article arriving tagged for five different tickers, and
# "news" that reads as noise.
#
# Real examples pulled from the live DB (145 of 1214 rows - 12% - were these,
# and several had already been pushed to Telegram):
#     constanta.fmufjl.cyou            jingmen.visualstudio-cn.top
#     tangier.qepzdeoelpuaftzo.top     oakville.1ejcv.icu
#     novara.whatswebap.com            durban.pc-kakaotalk.com.cn
#     meizhou.qrlwh.com                www.fuhuikjjt.cn
# The signature is a machine-generated label (almost no vowels, or a long
# consonant run) on a cheap TLD, frequently prefixed with a random city name.
#
# This is deliberately conservative, because a false positive SILENTLY DELETES
# a real story. Two mechanisms:
#   1. JUNK_TLDS  - free/abused TLDs that legitimate financial outlets do not
#      use. Dropped outright, which also covers domains that do not exist yet.
#      .top/.xyz are in here rather than the suspect tier below: they are
#      spam-dedicated in practice, so requiring a machine-looking label would
#      let a word-label farm like "spam.top" straight through.
#   2. JUNK_TLDS_SUSPECT - TLDs that are spam-heavy but still carry some real
#      sites (.info, .biz, .site). These need corroboration from a
#      machine-generated label before they are dropped.
# .com/.cn/.net junk is handled by JUNK_HOSTS (curated), because a generic
# label heuristic there would misfire on real outlets - `fx168news.com` has a
# 1-in-6 vowel ratio and `stocktitan.net` has a 7-consonant run; both are real.
JUNK_TLDS = frozenset({
    "cyou", "icu", "buzz", "click", "rest", "monster", "sbs", "cfd", "lol",
    "quest", "makeup", "beauty", "gq", "tk", "ml", "cf", "ga", "loan",
    "download", "men", "bid", "date", "review", "stream", "gdn", "racing",
    "party", "accountant", "cricket", "faith", "zip", "mov", "cam", "surf",
    "mom", "dad", "kim", "country", "work", "top", "xyz",
})
JUNK_TLDS_SUSPECT = frozenset({
    "info", "biz", "site", "online", "website", "space", "fun",
    "host", "store", "live", "life", "world", "today", "press", "digital",
    "agency", "solutions", "services", "support", "center", "tools", "zone",
    "club", "vip", "pw", "ws", "su", "name", "mobi", "asia", "bar", "wiki",
})
# Curated second-level domains observed in the wild. Matched as a SUFFIX, so
# every subdomain of a junk SLD is covered.
JUNK_HOSTS = (
    # .top farms kept as explicit evidence as well as a second line of defence
    # (the .top TLD rule already covers them): their labels look like words, so
    # the machine-label heuristic alone would miss them.
    "visualstudio-cn.top", "qepzdeoelpuaftzo.top", "aljmpzskihrj.top",
    "kmwrnzzvcmuyepx.top", "illgiwnysvcv.top", "notepad-im.top",
    "notepadd.top", "dy-qishui.top",
    # .com / .cn / .net junk (the heuristic deliberately does not run on these)
    "whatswebap.com", "baixi.net", "pc-kakaotalk.com.cn", "world-cn.cn",
    "mtsoln.com", "qrlwh.com", "fuhuikjjt.cn", "caifudd.cn", "4ke.cn",
    # Static screener/directory sites and forex-broker SEO mirror farms
    # observed in live P2/P3 archives (Nov 2026).
    "getstockcheck.com", "stockvane.com",
    "maotaikeji.cn", "jinrongkj.cn", "gelikejijt.cn", "zsyhkj.cn",
    "xiamengkeji.cn", "jinfukecj.cn", "wuchihe.cn",
)
# Narrow static-page / price-bot URL paths on otherwise legitimate financial
# hosts. Official Stockstar announcements (/AN20...) are untouched; only the
# daily close-price bot (/RB20...) and static quote/profile tabs are matched.
_JUNK_URL_PATH_RE = re.compile(
    r"(?:finance\.yahoo\.com/quote/[^/]+/(?:profile|holders|key-statistics|financials)(?:/|$|[?#]))|"
    r"(?:futunn\.com/stock/[^/]+/earnings(?:/|$|[?#]))|"
    r"(?:(?:invest|www)\.cnyes\.com/usstock/detail/[^/]+/news(?:/|$|[?#]))|"
    r"(?:smartkarma\.com/entities/[^/]+/announcements(?:/|$|[?#]))|"
    r"(?:stockstar\.com/RB20\d{10,}\.shtml)",
    re.IGNORECASE,
)


def _host_of(url):
    """Bare lowercase hostname of a URL, without a leading 'www.'.

    Uses urllib.parse (imported as a module at the top of this file - a bare
    `urlparse` is NOT in scope, and a bare try/except around it would have
    turned a NameError into "every URL looks clean", silently disabling this
    whole gate).

    A scheme-less string is handled explicitly: urlparse("example.com") parses
    it as a PATH, so .hostname is None. Without the fallback below every
    scheme-less URL - including a bare host passed in by a caller - looked
    clean, which made the purge command find nothing to delete.
    """
    text = (url or "").strip()
    try:
        host = urllib.parse.urlparse(text).hostname or ""
    except ValueError:
        host = ""
    if not host and "://" not in text:
        authority = re.split(r"[/?#]", text, maxsplit=1)[0]
        authority = authority.rsplit("@", 1)[-1]          # drop user:pass@
        if authority.startswith("["):                      # IPv6 literal
            host = authority.split("]", 1)[0] + "]"
        else:
            host = authority.split(":", 1)[0]              # drop :port
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _machine_label(label):
    """True when a hostname label looks generated rather than written.

    Loose on purpose - callers only apply it to TLDs that real financial
    outlets do not publish on, where the cost of a false positive is small.
    """
    core = re.sub(r"[^a-z0-9]", "", (label or "").lower())
    if len(core) < 5:
        return False
    letters = [c for c in core if c.isalpha()]
    digits = sum(1 for c in core if c.isdigit())
    if len(letters) < 3:
        return digits >= 3
    vowels = sum(1 for c in letters if c in "aeiou")
    if vowels / len(letters) < 0.3:
        return True
    run = best = 0
    for c in letters:
        if c in "aeiou":
            run = 0
        else:
            run += 1
            best = max(best, run)
    if best >= 4:
        return True
    return digits >= 2


def is_junk_host(url):
    """True when a URL points at a content farm / disposable spam domain."""
    host = _host_of(url)
    if not host or "." not in host:
        return False
    for bad in JUNK_HOSTS:
        if host == bad or host.endswith("." + bad):
            return True
    labels = host.split(".")
    tld = labels[-1]
    if tld in JUNK_TLDS:
        return True
    if tld in JUNK_TLDS_SUSPECT:
        return any(_machine_label(l) for l in labels[:-1])
    return False


def is_junk_url_path(url):
    """True when a URL on a legitimate host is a static quote/profile/screener
    tab or automated close-price bot page rather than a news article."""
    return bool(url and _JUNK_URL_PATH_RE.search(str(url)))


def is_junk_url(url):
    """True when either the domain is a junk host OR the URL path is a static
    quote/screener/price-bot template."""
    return is_junk_host(url) or is_junk_url_path(url)

def _event_terms_hit(hay, terms):
    """
    Does the text contain one of the event words?

    ASCII terms need word boundaries: a bare `ads` must not match "loads", while
    Chinese terms are plain substrings.
    """
    text = str(hay or "").lower()
    for term in terms or []:
        word = str(term).strip().lower()
        if not word:
            continue
        if re.fullmatch(r"[a-z0-9 .\-]+", word):
            if re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])",
                         text):
                return True
        elif word in text:
            return True
    return False
