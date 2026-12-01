#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression suite for the Dec 2026 signal/coverage upgrades:
- Junk/static/class-action/forex-SEO/retail-filler blocks
- Homonym vetoes (Tencent Yuanbao AI, price phrases, Super Bowl LX, Hang Lung)
- push_min_importance=5 default & non-primary rolling push-age cap
- Online insurance "10 Don'ts", black-gray anti-collection crackdown, ABS/liquidity,
  and peer read-through macro/sector gates
- Substack query safety & cross-run macro dedup history
"""
import importlib.util
import os
import sys
import tempfile
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

spec = importlib.util.spec_from_file_location("nu", os.path.join(ROOT, "news_updater.py"))
nu = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nu)

fail = 0


def check(name, cond, detail=""):
    global fail
    if not cond:
        fail += 1
    print(f"  {'PASS' if cond else 'FAIL'} - {name}"
          + (f" | {detail}" if detail and not cond else ""))


print("=== 1. Junk content & static-page URL/host blocks ===")
for bad_title in (
    "波默蘭茨律師事務所提醒投資者關於奇富科技(QFIN)的集體訴訟",
    "Levi & Korsinsky Announces Class Action Lawsuit Against QFIN",
    "乐信收盘报3.42美元跌2.84%成交额410万美元",
    "Yuanbao (YB) Insider Ownership and Holdings - StockVane",
    "Yuanbao (YB) Institutional Holdings and Major Shareholders",
    "元保 (YB) 机构持股与主要股东",
    "乐信 (LX) 财务排雷：1项风险提示",
    "Qfin Holdings: 3 Key Takeaways for Long-Term Investors",
    "Why Is Qfin Holdings Stock Rising Today?",
    "Analysts Offer Insights on Financial Companies: UP Fintech (TIGR)",
    "UP Fintech Holding Limited (NASDAQ:TIGR) Stock Now Rated Hold by Wall Street Brokerages",
    "LexinFintech Holdings (LX) Stock May Be Below Fair Value On Earnings - Simply Wall St",
    "助贷“三巨头”重塑消费金融格局-ATFX外汇平台官网",
    "中互金协会规范互联网助贷业务-IG外汇官网",
    "居民消费贷新变化-Tickmill外汇平台",
):
    check(f"is_junk_content blocks: {bad_title[:48]}",
          nu.is_junk_content(bad_title), bad_title)

for good_title in (
    "乐信宣布Q3净利润同比增长12%并维持50%分红比例",
    "Yuanbao Inc. Announces Third Quarter 2026 Unaudited Financial Results",
    "金融监管总局拟推互联网保险“十不得”负面清单",
    "奇富科技三季度发行55亿元ABS融资成本小幅上行",
    "Yuanbao: Paid To Wait While The Market Ignores The Cash",
):
    check(f"is_junk_content keeps: {good_title[:48]}",
          not nu.is_junk_content(good_title), good_title)

for bad_url in (
    "https://stockvane.com/yb/insider-ownership",
    "https://getstockcheck.com/lx/red-flags",
    "https://www.maotaikeji.cn/news/12345.html",
    "https://finance.yahoo.com/quote/QFIN/profile/",
    "https://finance.yahoo.com/quote/YB/holders",
    "https://www.futunn.com/stock/YB-US/earnings",
    "https://www.cnyes.com/usstock/detail/QFIN/news",
    "https://www.smartkarma.com/entities/qfin/announcements",
    "https://stock.stockstar.com/RB2026112800012345.shtml",
):
    check(f"is_junk_url blocks URL: {bad_url[:52]}",
          nu.is_junk_url(bad_url), bad_url)

check("is_junk_host keeps legitimate domain finance.yahoo.com",
      not nu.is_junk_host("https://finance.yahoo.com/quote/QFIN/profile/"))

for good_url in (
    "https://stock.stockstar.com/AN2026112800012345.shtml",
    "https://finance.yahoo.com/news/qfin-holdings-q3-results-1234.html",
    "https://investresearch.substack.com/p/qifu-technology-qfin-deep-dive",
):
    check(f"is_junk_url keeps URL: {good_url[:52]}",
          not nu.is_junk_url(good_url), good_url)

print("\n=== 2. Homonym vetoes (YB / LX / CAAS) & build_zh_terms ===")
yb_meta = {"ticker": "YB", "name_zh": "元保", "name_en": "Yuanbao Inc.",
           "aliases_zh": ["元保保险", "元保数科"]}
lx_meta = {"ticker": "LX", "name_zh": "乐信", "name_en": "LexinFintech Holdings Ltd."}
caas_meta = {"ticker": "CAAS", "name_zh": "中汽系统", "name_en": "China Automotive Systems, Inc.",
             "aliases_zh": ["恒隆", "湖北恒隆", "恒隆汽车"]}

for tk, meta, bad in (
    ("YB", yb_meta, "腾讯元宝接入DeepSeek大模型推出全新AI搜索"),
    ("YB", yb_meta, "Tencent launches Yuanbao Search AI assistant across WeChat"),
    ("YB", yb_meta, "Yuanbao-Reranker open-source model tops benchmark"),
    ("YB", yb_meta, "上海市民注意！445元保一年的沪惠保开始投保"),
    ("YB", yb_meta, "ST股上演1元保卫战，多公司紧急回购"),
    ("LX", lx_meta, "Super Bowl LX betting odds surge ahead of playoffs"),
    ("CAAS", caas_meta, "恒隆地产上半年内地商场租金收入下滑，恒隆广场客流分化"),
):
    v = nu.passes_relevance({"ticker": tk, "title": bad, "snippet": ""},
                            meta, nu.resolve_relevance(meta))
    check(f"homonym blocked [{tk}]: {bad[:42]}", v != "company", v)

for tk, meta, good in (
    ("YB", yb_meta, "元保保险公布三季度财报：保费收入与净利润双增长"),
    ("YB", yb_meta, "Yuanbao Inc. (NASDAQ: YB) files Form 144 insider notice"),
    ("CAAS", caas_meta, "湖北恒隆汽车系统冲刺百亿级智能底盘转向企业"),
):
    v = nu.passes_relevance({"ticker": tk, "title": good, "snippet": ""},
                            meta, nu.resolve_relevance(meta))
    check(f"real company kept [{tk}]: {good[:42]}", v == "company", v)

caas_zh = nu.build_zh_terms(caas_meta)
check("build_zh_terms drops bare 恒隆 but keeps 湖北恒隆",
      "恒隆" not in caas_zh and "湖北恒隆" in caas_zh, str(caas_zh))

print("\n=== 3. push_min_importance=5 default & rolling push-age cap ===")
now = datetime.now(nu.EASTERN)
recent = (now - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
old_15d = (now - timedelta(days=15)).strftime("%Y-%m-%d %H:%M:%S")
sub_5d = (now - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
items = [
    {"ticker": "LX", "source": "GoogleNews", "title": "Lexin Q3 commentary",
     "url": "https://a.com/1", "date": recent, "published_at": recent, "lang": "en",
     "importance": 4, "push": True, "is_dup": False, "is_known": False, "relevant": True},
    {"ticker": "LX", "source": "GoogleNewsZH", "title": "乐信业绩说明会纪要",
     "url": "https://a.com/2", "date": recent, "published_at": recent, "lang": "zh",
     "importance": 5, "push": True, "is_dup": False, "is_known": False, "relevant": True},
    {"ticker": "YB", "source": "DeepSeekCorp", "title": "元保估值点评报告",
     "url": "https://a.com/3", "date": old_15d, "published_at": old_15d, "lang": "zh",
     "_max_push_age_hours": 21 * 24,
     "importance": 6, "push": True, "is_dup": False, "is_known": False, "relevant": True},
    {"ticker": "LU", "source": "DeepSeekCorp", "title": "陆金所控股宣布10合1合股及ADS比例变更",
     "url": "https://a.com/4", "date": old_15d, "published_at": old_15d, "lang": "zh",
     "_max_push_age_hours": 21 * 24,
     "importance": 8, "push": True, "is_dup": False, "is_known": False, "relevant": True},
    {"ticker": "YB", "source": "Substack", "title": "Yuanbao Inc. Deep Dive: Net Cash and VC Overhang",
     "url": "https://a.com/5", "date": sub_5d, "published_at": sub_5d, "lang": "en",
     "_max_push_age_hours": 7 * 24,
     "importance": 7, "push": True, "is_dup": False, "is_known": False, "relevant": True},
]
pushed = nu.select_push_items(items, {"push_mode": "all", "push_max_age_hours": 72},
                              conn=None, now=now)
pushed_urls = {p["url"] for p in pushed}
check("default floor=5 blocks imp=4 item", "https://a.com/1" not in pushed_urls)
check("default floor=5 pushes imp=5 item", "https://a.com/2" in pushed_urls)
check("15d non-primary DeepSeekCorp blocked by 72h cap",
      "https://a.com/3" not in pushed_urls and items[2].get("_too_old"))
check("15d primary reverse-split DeepSeekCorp allowed via rolling window",
      "https://a.com/4" in pushed_urls)
check("5d Substack deep dive allowed via 7d Substack cap",
      "https://a.com/5" in pushed_urls)

print("\n=== 4. New macro/sector gates (10 Don'ts, black-gray, ABS, peers) ===")
for hl in (
    "央视曝光水滴筹诱导自动扣费，互联网保险“十不得”负面清单加速落地",
    "国家网信办、金融监管总局集中整治网上金融“黑灰产”反催收乱象",
    "前三季度消费贷ABS发行规模同比降两成至3119亿元",
    "住户短期消费贷款余额9个月净减1.57万亿，助贷银行白名单大幅缩表",
    "信也科技三季度财报：国内促成放款同比降66.8%",
    "健康险下半场：“免健告”医疗险难拼到底，报行合一推进",
    "线控转向新国标落地，智能底盘产业链迎来强制性标准升级",
):
    check(f"is_sector_regulation matches: {hl[:40]}",
          nu.is_sector_regulation(hl), hl)

for chatter in (
    "互联网保险板块午后拉升，概念股全线飘红",
    "助贷概念股早盘走强",
):
    check(f"is_sector_regulation rejects chatter: {chatter}",
          not nu.is_sector_regulation(chatter), chatter)

print("\n=== 5. Substack query safety & cross-run macro dedup history ===")
q_yb = nu.substack_query_for_ticker(yb_meta, ["Yuanbao"], "YB")
q_lx = nu.substack_query_for_ticker(lx_meta, ["LexinFintech", "Lexin"], "LX")
check("YB Substack query disambiguates insurance/YB",
      'site:substack.com "Yuanbao"' in q_yb and "insurance" in q_yb, q_yb)
check("LX Substack query excludes bare 2-letter LX",
      "site:substack.com" in q_lx and "Lexin" in q_lx and " LX " not in q_lx, q_lx)

tmp_dir = tempfile.mkdtemp(prefix="dec_upg_")
nu.DB_FILE = os.path.join(tmp_dir, "test.db")
nu.NO_WRITE = False
conn = nu._db()
now_s = now.strftime("%Y-%m-%d %H:%M:%S")
conn.execute(
    "INSERT INTO news (ticker, source, lang, item_hash, title_raw, title_en, url, "
    "published_at, first_seen, importance, pushed) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
    ("MACRO", "ExaMacro", "zh", "m_dedup_1", "拉卡拉注销最后一张网络小贷牌照",
     "Lakala cancels its last online micro-lending licence", "https://ex.com/m1",
     now_s, now_s, 5, 0))
conn.commit()
macro_hist = nu.get_recent_macro_titles(conn, "MACRO", days=7, limit=10)
conn.close()
check("get_recent_macro_titles returns stored unpushed macro titles",
      any("Lakala cancels" in h for h in macro_hist), str(macro_hist))

print("\n" + ("ALL TESTS PASSED" if fail == 0 else f"RESULT: {fail} FAILURE(S)"))
sys.exit(1 if fail else 0)
