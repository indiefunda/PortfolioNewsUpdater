"""Chinese financial sources: Eastmoney search, Guba, Baidu news, and 7x24 wires."""

from __future__ import annotations

from datetime import datetime
import html
import json
import re
import sys
import time

import requests
from typing import Any

from pnu.config import (
    BAIDU_NEWS_URL,
    DEEPSEEK_CORP_TERMS,
    EASTERN,
    EASTMONEY_SEARCH_API,
    HEADERS,
    WIRE_HEADERS,
)
from pnu.dates import (
    _date_from_url,
    _parse_pub,
    _pub_before_since,
    _zh_date_to_et,
)
from pnu.dedup import (
    _event_terms_hit,
    _term_in_text,
    is_chinese,
    strip_tags,
)

# ---------------------------------------------------------------------------
# Eastmoney (东方财富) - Chinese financial news search API (no key needed)
# ---------------------------------------------------------------------------
def fetch_eastmoney_search(query: str, since_dt: datetime | None = None, limit: int = 10, terms: list[str] | None = None) -> list[dict[str, Any]] | None:
    """
    Search Chinese financial news on Eastmoney by keyword (e.g. 分期乐).
    Public JSONP API; returns a list of items, or None on a hard failure.

    'terms' (the Chinese search terms for this ticker) is used as a precision
    filter: results whose title contains none of the terms are dropped, so
    broad keyword matches (e.g. "乐信" inside an unrelated article) never
    reach the AI or the DB.
    """
    if terms is None:
        terms = [query]
    param = {
        "uid": "",
        "keyword": query,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                # "title", NOT "default": full-text scope returns articles that
                # merely mention the keyword anywhere in the body, so with the
                # fetcher's own title filter in place the source was effectively
                # dead. Measured 2026-10-06, per ticker: 陆金所 default 10 raw ->
                # 0 usable vs title 10 -> 10; 奇富科技 10 -> 3 vs 10 -> 10;
                # 慧择 10 -> 0 vs 5 -> 4; 分期乐 10 -> 0 vs 1 -> 1.
                "searchScope": "title",
                "sort": "time",          # newest first
                "pageIndex": 1,
                "pageSize": limit,
                "preTag": "",
                "postTag": "",
            }
        },
    }
    try:
        resp = requests.get(
            EASTMONEY_SEARCH_API,
            params={"cb": "cb", "param": json.dumps(param, ensure_ascii=False)},
            headers=HEADERS, timeout=20,
        )
        resp.raise_for_status()
        text = resp.text.strip()
        m = re.match(r"^[^(]*\((.*)\)\s*;?\s*$", text, re.DOTALL)
        try:
            if m:
                data = json.loads(m.group(1))
            else:
                # Some deployments return plain JSON without the JSONP wrapper.
                data = json.loads(text)
        except Exception as exc:
            # A 200 response we can't parse is a fetch failure, NOT "no news":
            # return None so the delta does not advance past this window.
            print(f"  [warn] Eastmoney search '{query}': unparseable body ({exc}).",
                  file=sys.stderr)
            return None
        res_obj = data.get("result") if isinstance(data, dict) else None
        arts = (res_obj.get("cmsArticleWebOld") if isinstance(res_obj, dict) else None) or []
        items = []
        for a in arts:
            title = strip_tags(a.get("title", ""))
            if not title:
                continue
            # Precision filter: the title must really mention one of the
            # ticker's Chinese names/subsidiaries (not a coincidental
            # substring like 元保 inside 元保险 / 美元保证金).
            if not any(_term_in_text(t, title) for t in terms):
                continue
            url = a.get("url", "") or ""
            content = strip_tags(a.get("content", ""))
            # Eastmoney dates are Beijing wall-clock - normalize to ET.
            date = _zh_date_to_et(a.get("date", ""))
            pub_dt = _parse_pub(date)
            if since_dt is not None and pub_dt and pub_dt < since_dt:
                continue
            items.append({
                "source": "Eastmoney",
                "ticker": "",  # filled by caller
                "id": url or title,
                "title": title,
                "url": url,
                "date": date,
                "lang": "zh" if is_chinese(title) else "en",
                "snippet": content[:300],
            })
        return items
    except Exception as exc:
        print(f"  [error] Eastmoney search '{query}': {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Eastmoney 股吧 (guba) - the per-stock Chinese message board
# ---------------------------------------------------------------------------
# This is where Chinese retail investors actually talk about a name, and it is
# also where the Chinese write-ups of a filing land hours before any English
# article exists. Measured 2026-11-01 on the US boards: usLU carried
# "陆控三季度总营收61.8亿，消金业务新贷同比增长25.2%" and "陆控三季报发布：
# 结构更优，底盘更稳" - the Q3 numbers the English feed only had as a bare 6-K.
#
# The US board (usLU, usQFIN, ...) is server-rendered and embeds a
# `var article_list={"re":[...]}` blob, so no API key and no JS engine is
# needed. The HK boards (06623, 03660) are JavaScript shells, so they are not
# used: for the ADRs the US board is the same discussion anyway (the usLU page
# reports stockbar_code "hk06623" - Eastmoney merges them).
GUBA_BASE = "https://guba.eastmoney.com"
# Board posts are mostly chatter ("最高点的1%？真么可怕吗"). Only two classes may
# enter the pipeline: posts from a news/announcement account (user_nickname like
# "陆控资讯", post_type 1), and posts whose title carries a corporate event word.
# Everything else is opinion noise with no verifiable content.
GUBA_NEWS_ACCOUNT_MARKS = ("资讯", "公告", "研报", "新闻")


def _guba_article_list(html):
    """Extract the `var article_list={...}` records from a guba board page.

    Returns a list of posts (possibly empty on a quiet board), or None when the
    expected `var article_list=` JSON blob is absent or unparseable (layout change).
    """
    at = html.find("var article_list=")
    if at < 0:
        return None
    brace = html.find("{", at)
    if brace < 0:
        return None
    try:
        obj, _end = json.JSONDecoder().raw_decode(html[brace:])
    except Exception:
        return None
    if not isinstance(obj, dict) or "re" not in obj:
        return None
    posts = obj.get("re")
    return posts if isinstance(posts, list) else []


def fetch_guba(ticker: str, since_dt: datetime | None = None, terms: list[str] | None = None, limit: int = 80) -> list[dict[str, Any]] | None:
    """
    One Eastmoney 股吧 board for one ticker. Returns items, or None on a hard
    fetch failure (so the delta is not advanced past a window we never read).

    Precision: the board is ticker-scoped, but a post is only kept when it comes
    from a news/announcement account or its title carries a corporate event word,
    and (for the event-word class) it must name one of the ticker's Chinese
    terms. That is what separates "陆控三季度总营收61.8亿" from "明天会涨吗".
    """
    board = f"us{str(ticker or '').strip().upper()}"
    if not re.match(r"^us[A-Z.]{1,8}$", board):
        return []
    url = f"{GUBA_BASE}/list,{board}.html"
    try:
        resp = requests.get(url, headers={**HEADERS, "Referer": GUBA_BASE + "/"},
                            timeout=25)
        resp.raise_for_status()
    except Exception as exc:
        print(f"  [error] Guba '{board}': {exc}", file=sys.stderr)
        return None
    posts = _guba_article_list(resp.text)
    if posts is None:
        # A 200 with no parseable blob is a page change, not "no news": return
        # None so the window is retried instead of being silently skipped.
        print(f"  [warn] Guba '{board}': no article_list in the page "
              f"({len(resp.text)} bytes) - layout changed?", file=sys.stderr)
        return None
    if not posts:
        return []

    floor = datetime.min.replace(tzinfo=EASTERN)
    match_terms = list(terms or [])
    if match_terms:
        seen_t = {str(t).lower() for t in match_terms}
        for p in posts[:10]:
            sb = re.sub(r"[-－][A-Za-z]+$", "", str(p.get("stockbar_name") or "")).strip()
            if sb and len(sb) >= 2 and is_chinese(sb) and sb.lower() not in seen_t:
                match_terms.append(sb)
                seen_t.add(sb.lower())
    out = []
    for p in posts[:limit]:
        title = strip_tags(str(p.get("post_title") or "")).strip()
        if not title:
            continue
        nick = str(p.get("user_nickname") or "")
        is_news = (int(p.get("post_type") or 0) == 1
                   or any(m in nick for m in GUBA_NEWS_ACCOUNT_MARKS))
        # A news/announcement account still posts index roundups ("纳斯达克中国
        # 金龙指数收涨0.59%") and mirrors of every SEC form ("[Amend] Statement
        # of changes in beneficial ownership"), so the COMPANY NAME is required
        # for every post - news account or not. Measured 2026-11-01 that removes
        # ~60% of the board volume and every one of those was symbol noise.
        if match_terms and not any(_term_in_text(t, title) for t in match_terms):
            continue
        if not is_news and not _event_terms_hit(title, DEEPSEEK_CORP_TERMS):
            continue
        date = _zh_date_to_et(str(p.get("post_publish_time") or ""))
        pub_dt = _parse_pub(date)
        if _pub_before_since(date, pub_dt, since_dt):
            continue
        pid = str(p.get("post_id") or "")
        if not pid:
            continue
        clicks = p.get("post_click_count") or 0
        comments = p.get("post_comment_count") or 0
        snippet = f"{nick} · 阅读 {clicks} · 评论 {comments}".strip()
        abstract = strip_tags(str(p.get("post_abstract") or "")).strip()
        if abstract:
            snippet = f"{snippet} · {abstract[:200]}"
        out.append({
            "source": "Guba",
            "ticker": "",
            "id": f"guba:{board}:{pid}",
            "title": title,
            "url": f"{GUBA_BASE}/news,{board},{pid}.html",
            "date": date,
            "lang": "zh" if is_chinese(title) else "en",
            "snippet": snippet[:300],
        })
    out.sort(key=lambda it: _parse_pub(it.get("date", "")) or floor, reverse=True)
    return out


# ---------------------------------------------------------------------------
# Baidu news (best-effort; degrades gracefully)
# ---------------------------------------------------------------------------
def fetch_baidu_news(query: str, since_dt: datetime | None = None, limit: int = 10, terms: list[str] | None = None) -> list[dict[str, Any]] | None:
    """
    Baidu news search page (tn=news). HTML is parsed with a regex on the
    news-title blocks. Best-effort source: an unparseable page returns []
    (we still advance the delta), a network failure returns None (we don't).
    Note: Baidu often redirects automated requests to a CAPTCHA page
    (wappass.baidu.com), so expect few or no items from server IPs.
    """
    headers = dict(HEADERS)
    headers["Accept-Language"] = "zh-CN,zh;q=0.9"
    try:
        resp = requests.get(
            BAIDU_NEWS_URL,
            params={"tn": "news", "word": query, "rtt": 1, "bsst": 1, "cl": 2},
            headers=headers, timeout=20,
        )
        resp.raise_for_status()
        items = []
        pattern = re.compile(
            r'<h3[^>]*class="[^"]*news-title[^"]*"[^>]*>.*?'
            r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL)
        for m in pattern.finditer(resp.text):
            url = html.unescape(m.group(1)).strip()
            raw_title = strip_tags(m.group(2))
            if not raw_title:
                continue
            if terms and not any(_term_in_text(t, raw_title) for t in terms):
                continue
            # Extract date from card snippet (e.g. 2026年10月30日 / YYYY-MM-DD) or URL.
            tail = resp.text[m.end():m.end() + 600]
            date_str = ""
            dm = re.search(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})", tail)
            if dm:
                date_str = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
            if not date_str:
                date_str = _date_from_url(url)
            items.append({
                "source": "Baidu",
                "ticker": "",
                "id": url or raw_title,
                "title": raw_title,
                "url": url,
                "date": date_str,
                "lang": "zh" if is_chinese(raw_title) else "en",
                "snippet": "",
            })
            if len(items) >= limit:
                break
        return items
    except Exception as exc:
        print(f"  [error] Baidu news '{query}': {exc}", file=sys.stderr)
        return None

# ---------------------------------------------------------------------------
# Chinese fast-news wires (the real-time "tape" - where alpha breaks first)
# ---------------------------------------------------------------------------
# 东财 7x24 快讯 (Eastmoney) and 新浪 7x24 (Sina): global breaking-news feeds
# in Chinese. Fetched ONCE per run and filtered per ticker by Chinese
# name/subsidiary terms inside the loop (no per-ticker queries, so just one
# request per wire per run). cls.cn now requires signed requests and
# 格隆汇's API is unstable - not worth the fragility.
EASTMONEY_724_API = "https://np-listapi.eastmoney.com/comm/web/getFastNewsList"
SINA_724_API = "https://zhibo.sina.com.cn/api/zhibo/feed"
# How many pages of each wire to walk per run. Measured 2026-10-06: Eastmoney
# pageSize=200 covers ~14 h and Sina page_size=100 covers ~2.5 h, while runs are
# 8-16 h apart - one page each silently discarded most of the tape.
EASTMONEY_WIRE_PAGES = 2
# Sina's page holds ~2.5 h, so covering the 16 h overnight gap needs ~7 pages.
SINA_WIRE_PAGES = 10

def fetch_eastmoney_724(limit: int = 200, pages: int = EASTMONEY_WIRE_PAGES) -> list[dict[str, Any]] | None:
    """
    Eastmoney 7x24 breaking-news wire (kuaixun), paginated.

    Returns a list of raw items (ticker/source filled by the caller), or None on
    failure (so no delta is advanced for that wire).

    ONE page was never enough: measured 2026-10-06, pageSize=50 spans 4 h 17 m
    and pageSize=200 spans 14 h 17 m, while the runs are 8-16 h apart - so the
    majority of every window was never even requested, and because the delta
    then advanced, those items could never be recovered. The API paginates
    backwards with the `sortEnd` cursor it returns in `data`.
    """
    items: list[dict] = []
    seen_ids: set[str] = set()
    sort_end = ""
    for _ in range(max(1, pages)):
        try:
            resp = requests.get(
                EASTMONEY_724_API,
                params={"client": "web", "biz": "web_724", "fastColumn": "102",
                        "sortEnd": sort_end, "pageSize": str(limit),
                        "req_trace": str(int(time.time() * 1000))},
                headers={**WIRE_HEADERS, "Referer": "https://kuaixun.eastmoney.com/"},
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json().get("data") or {}
            page = data.get("fastNewsList") or []
        except Exception as exc:
            print(f"  [error] Eastmoney 7x24 wire: {exc}", file=sys.stderr)
            return items if items else None
        if not page:
            break
        for it in page:
            title = strip_tags(it.get("title") or "") or strip_tags(it.get("summary") or "")
            if not title:
                continue
            ident = str(it.get("code") or title)
            if ident in seen_ids:
                continue
            seen_ids.add(ident)
            items.append({
                "source": "",
                "ticker": "",
                "id": ident,
                "title": title,
                # The wire API carries no link, but the item code is the article
                # id on finance.eastmoney.com (verified: HTTP 200), so the digest
                # can link to the source instead of nothing.
                "url": (f"https://finance.eastmoney.com/a/{ident}.html"
                        if ident.isdigit() else (it.get("url") or "")),
                # showTime is Beijing wall-clock - normalize to ET.
                "date": _zh_date_to_et(it.get("showTime") or ""),
                "lang": "zh",
                "snippet": strip_tags(it.get("summary") or "")[:300],
            })
        nxt = str(data.get("sortEnd") or "")
        if not nxt or nxt == sort_end:
            break          # no cursor (or it did not move): this was the last page
        sort_end = nxt
    return items


def fetch_sina_724(limit: int = 100, pages: int = SINA_WIRE_PAGES) -> list[dict[str, Any]] | None:
    """
    Sina 7x24 fast-news wire (财经7x24), paginated backwards.

    One page of 100 spans only ~2.5 h (measured 2026-10-06) against 8-16 h
    between runs, so the page number is walked until a page is empty, a page
    repeats, or the cap is reached. Returns a list of raw items, or None on
    failure (nothing at all retrieved).
    """
    items: list[dict] = []
    seen_ids: set[str] = set()
    for page in range(1, max(1, pages) + 1):
        try:
            resp = requests.get(
                SINA_724_API,
                params={"page": str(page), "page_size": str(limit), "zhibo_id": "152",
                        "tag_id": "0", "dire": "f", "dpc": "1"},
                headers={**WIRE_HEADERS, "Referer": "https://finance.sina.com.cn/7x24/"},
                timeout=20,
            )
            resp.raise_for_status()
            lst = (((resp.json().get("result") or {}).get("data") or {})
                   .get("feed") or {}).get("list") or []
        except Exception as exc:
            print(f"  [error] Sina 7x24 wire (page {page}): {exc}", file=sys.stderr)
            return items if items else None
        fresh = 0
        for it in lst:
            title = strip_tags(it.get("rich_text") or it.get("text") or "")
            if not title:
                continue
            ident = str(it.get("id") or title)
            if ident in seen_ids:
                continue
            seen_ids.add(ident)
            fresh += 1
            items.append({
                "source": "",
                "ticker": "",
                "id": str(it.get("id") or title),
                "title": title[:200],
                # Sina gives a real document URL; the digest used to link nowhere.
                "url": str(it.get("docurl") or "").strip(),
                # create_time is Beijing wall-clock - normalize to ET.
                "date": _zh_date_to_et(it.get("create_time") or ""),
                "lang": "zh",
                "snippet": title[:300],
            })
        if fresh == 0:
            break          # the feed ran out: no need to ask for page N+1
    return items
