"""China macro, sector-watch, and global-markets classification, triage, formatting, and analysis."""

from datetime import datetime, timedelta
import re
import sys

from pnu.ai import ai_analyze
from pnu.config import (
    EASTERN,
    GLOBAL_MARKETS_MAX_PER_RUN,
    MACRO_EXA_QUERY,
    MACRO_MIN_IMPORTANCE,
    MACRO_SOURCE_PRIORITY,
    MACRO_STORE_MAX_PER_RUN,
    MACRO_TRIAGE_POOL_MAX,
    MAX_NEWS_AGE_HOURS,
    SECTOR_WATCH_DEFAULT,
    SECTOR_WATCH_MAX_PER_RUN,
    is_junk_content,
)
from pnu.dates import (
    _is_stale_item,
    _normalize_pub,
    _parse_pub,
)
from pnu.db import (
    delete_rescued_rows,
    get_last_fetched,
    is_new,
    mark_seen,
    promote_run,
    set_last_fetched,
    stage_item,
    update_news_ai,
)
from pnu.dedup import (
    dedupe_same_story,
    is_junk_url,
    normalize_title,
    recent_stored_titles,
    wire_subject_key,
)
from pnu.fetchers.rss import (
    fetch_rss,
    google_news_url,
)
from pnu.fetchers.search import (
    deepseek_enabled,
    deepseek_macro_query,
    fetch_deepseek_search,
    fetch_exa,
)
from pnu.state import _cfg_int
from pnu.telegram import (
    _tg_esc,
    append_source_lines,
)

# ---------------------------------------------------------------------------
# China macro watch - the "I HAVE TO KNOW" tier (huge policy/market news)
# ---------------------------------------------------------------------------
# A FREE regex gate decides whether an item is macro-relevant - NO AI cost to
# filter. Only the few items that match ever reach the AI (one tiny batched
# call per run). This is how "huge Chinese news" gets delivered without
# burning tokens on everything else.
MACRO_KEYWORDS = [    # Monetary policy
    r"降息", r"加息", r"降准", r"LPR", r"贷款市场报价利率", r"中期借贷便利|MLF",
    r"逆回购", r"存款准备金", r"货币政策", r"利率下调|下调利率|降低利率",
    # China-policy anchors. These are what let a China headline read as macro:
    # the gate needs a strong anchor or TWO distinct hits (see is_macro), so a
    # US Fed headline that merely contains 加息 no longer qualifies.
    r"央行", r"利率体系", r"六大行|国有大行", r"公开市场操作",
    r"财政部", r"证监会", r"国家发改委|发改委", r"中国人民银行",
    # Fiscal / stimulus
    r"刺激(经济|消费|内需|市场)", r"万亿", r"特别国债", r"专项债",
    r"财政(刺激|政策)", r"扩大内需", r"消费券", r"国常会", r"政治局会议",
    r"中央经济工作会议", r"中央金融工作会议",
    # Fintech / consumer-loan / online-insurance regulation & liquidity
    r"助贷", r"网络小额贷款|网络小贷|互联网小额贷款", r"消费金融(监管|新规|公司|ABS)?",
    r"小额贷款(新规|利率|监管)?", r"个人征信|征信(新规|监管)?",
    r"金融监管总局|银保监会|国家金融监督管理总局", r"互联网金融(监管|整治|新规|协会)?",
    r"互联网贷款(新规|监管)?", r"贷款(新规|年化利率|利率上限)", r"利率上限",
    r"现金贷", r"金融科技(监管|新规)?", r"人工智能(金融|信贷|风控)|AI(金融|贷款|信贷)",
    # Online insurance ("10 Don'ts" / auto-debit / fee caps / health-ins shifts)
    r"互联网保险(监管|新规|十不得|负面清单|整治|规范)?", r"保险中介|保险经纪(监管|新规)?",
    r"报行合一", r"免健告", r"代理退保",
    # Financial "black/gray" debt-evasion / anti-collection crackdown (directly
    # impacts LX/LU/QFIN collection rates and YB fraudulent surrender claims)
    r"金融黑灰产|黑灰产", r"反催收", r"恶意逃废债|逃废债",
    # Consumer-loan ABS, non-bank liquidity & household credit contraction
    r"消费贷ABS|消费金融ABS|助贷ABS", r"住户短期消费贷款|居民消费贷",
    # Auto steering / smart chassis (CAAS industry shifts & national standards)
    r"线控转向", r"智能底盘",
    # Markets / external risk
    r"中概股", r"中国金龙指数", r"熔断", r"千股跌停", r"退市新规",
    r"制裁", r"关税", r"出口管制", r"实体清单",
]
# English labels for the most important patterns (used as a tag in the digest
# and as the fallback when macro_translate is off - zero AI).
MACRO_TAGS = [
    ("降息", "RATE CUT"), ("加息", "RATE HIKE"), ("降准", "RRR CUT"),
    ("LPR", "LPR"), ("特别国债", "T-BOND ISSUE"), ("万亿", "HUGE STIMULUS"),
    ("刺激", "STIMULUS"), ("国常会", "STATE COUNCIL"), ("政治局", "POLITBURO"),
    ("金融黑灰产|黑灰产|反催收|恶意逃废债|逃废债|代理退保", "ANTI-FRAUD CRACKDOWN"),
    ("互联网保险|十不得|报行合一|免健告|水滴筹|水滴公司", "INSURTECH REG"),
    ("消费贷ABS|消费金融ABS|助贷ABS|住户短期消费贷款|居民消费贷", "CREDIT & ABS"),
    ("助贷", "ASSISTED-LOAN REG"), ("消费金融", "CONSUMER-FINANCE REG"),
    ("网络小贷|网络小额贷款|互联网小额贷款", "ONLINE-LENDING REG"),
    ("信也科技|嘉银科技", "FINTECH PEER"),
    ("线控转向|智能底盘", "AUTO CHASSIS"),
    ("催收", "DEBT-COLLECTION"), ("现金贷", "CASH-LOAN REG"),
    ("金融监管总局|银保监会|国家金融监督管理总局", "FIN REGULATOR"),
    ("中概股|中国金龙", "CHINA ADR"), ("关税", "TARIFF"), ("制裁", "SANCTIONS"),
    ("出口管制|实体清单", "EXPORT CONTROL"),
]
# One compact Google News query for longer-form macro coverage (the wires
# carry the flash items; this catches the articles). Uses OR + when:7d because
# space-separated terms are AND-joined by Google News and returned 0 hits.
MACRO_GNEWS_QUERY = "(央行降息 OR 央行降准 OR LPR OR 助贷监管 OR 消费金融监管 OR 互联网保险监管 OR 金融黑灰产 OR 中概股) when:7d"
# Primary regulator sources, reached through the news index because the
# regulators' own listing pages are JavaScript-driven and their item APIs are
# not public (verified 2026-10-06: the NFRA/CSRC list pages return a JS shell,
# their guessed JSON endpoints 404). These queries DO work: site:nfra.gov.cn
# 处罚 returned items ~2.4 days old and site:csrc.gov.cn 处罚 returned actual
# 行政处罚决定书 documents, i.e. the primary penalty text rather than a news
# write-up of it.
REGULATOR_SITE_QUERIES = (
    "site:nfra.gov.cn 处罚",
    "site:csrc.gov.cn 处罚",
    "site:pbc.gov.cn 行政处罚",
)

# ---------------------------------------------------------------------------
# INDUSTRY / THEME watch (the fix for "the 15-lender audit news never arrived")
# ---------------------------------------------------------------------------
# The per-ticker sources all require the COMPANY to be named, so a sector-wide
# regulatory event - "中互金协会：15家助贷平台提交专项审计报告", "互联网保险
# 十不得", "网信办整治反催收黑灰产", "信也科技Q3国内放款腰斩" - is invisible
# to per-ticker feeds: the headlines name the industry or a peer, not 乐信/元保.
# These OR-batched queries (5 total, fewer than the old 6 to stay gentle on
# Google News rate limits) search those THEMES and feed the China-macro tier.
#
# Deliberately narrow: each query pairs a sector/peer noun with a policy,
# liquidity, or material-event word, and admission requires BOTH a sector/peer
# pattern AND an action/material pattern so generic chatter stays out.
SECTOR_REGULATORY_QUERIES = (
    "(助贷 OR 互联网贷款) (专项审计 OR 自律 OR 新规 OR 监管 OR 整改 OR 座谈会) when:14d",
    "(消费金融 OR 小额贷款 OR 融资担保) (监管 OR 处罚 OR 利率上限 OR 清退 OR 牌照) when:14d",
    "(互联网保险 OR 水滴筹 OR 健康险) (十不得 OR 自动扣费 OR 静默续保 OR 负面清单 OR 报行合一 OR 免健告) when:14d",
    "(金融黑灰产 OR 反催收 OR 恶意逃废债 OR 代理退保) (整治 OR 监管 OR 打击 OR 处置) when:14d",
    "(消费贷ABS OR 消费金融ABS OR 住户短期消费贷款 OR 信也科技 OR 嘉银科技 OR 水滴公司) (发行 OR 流动性 OR 萎缩 OR 财报 OR 业绩 OR 扣费 OR 违规) when:14d",
)
# An item must match one of these to count as sector regulation / read-through.
# Kept separate from MACRO_KEYWORDS so queries can be batched while admission
# stays strict.
SECTOR_REGULATORY_PATTERNS = (
    r"助贷", r"互联网贷款", r"网络小贷", r"网络小额贷款", r"小额贷款",
    r"消费金融", r"现金贷", r"贷款中介", r"汽车金融", r"征信", r"催收",
    r"融资担保",
    # Online insurance / insurtech (YB & peers)
    r"互联网保险", r"保险中介", r"保险经纪", r"健康险", r"惠民保", r"水滴筹", r"水滴公司",
    # Financial black/gray debt-evasion & surrender fraud
    r"金融黑灰产", r"黑灰产", r"反催收", r"恶意逃废债", r"逃废债", r"代理退保",
    # Consumer-loan ABS, liquidity & household credit volume
    r"消费贷ABS", r"消费金融ABS", r"助贷ABS", r"住户短期消费贷款", r"居民消费贷",
    # Direct listed fintech peers (FinVolution / Jiayin) for sector read-through
    r"信也科技", r"嘉银科技",
    # Auto smart chassis / steer-by-wire (CAAS standards & industry shifts)
    r"线控转向", r"智能底盘",
    # Bank lending-conduct stories ("多家银行严控贷款违规流向…监管力度进一步
    # 增强") matter to the same lenders, and 贷款 alone would match everything.
    r"贷款违规", r"贷款流向", r"银行.{0,4}贷款", r"助贷机构",
)
# A policy/action/material-event word must ALSO be present: sector nouns alone
# match market chatter ("助贷概念股大涨"), which is not actionable.
SECTOR_ACTION_PATTERNS = (
    r"审计", r"自律", r"新规", r"监管", r"检查", r"处罚", r"罚款", r"约谈",
    r"整改", r"合规", r"通知", r"征求意见", r"利率上限", r"备案", r"清退",
    r"通报", r"整治", r"规范", r"指引", r"办法",
    # Online insurance, symposiums, black-gray crackdowns, ABS/liquidity, peer earnings
    r"十不得", r"负面清单", r"自动扣费", r"静默续保", r"报行合一", r"免健告",
    r"座谈会", r"打击", r"处置", r"发行", r"流动性", r"萎缩", r"缩表", r"净减",
    r"牌照", r"扣费", r"违规", r"财报", r"业绩", r"放款", r"国标", r"强制性标准",
)
# World news that is NOT market-moving for Chinese ADRs, however dramatic. Used
# as a veto on the macro tier: drama scores high with an LLM, and without this a
# missile strike outranks an assist-loan regulation. A strong China POLICY anchor
# always overrides it (制裁/关税 stories legitimately mention both).
WORLD_NOISE_PATTERNS = (
    r"袭击|空袭|导弹|无人机|击落|爆炸|枪击|恐袭|交火|停火|伤亡|死亡|受伤",
    r"飓风|台风|地震|洪水|山火|干旱|海啸|火山",
    r"坠机|相撞|脱轨|沉没|火灾|起火|油轮|事故",
    r"选举|大选|就职|弹劾|辞职|组阁",
    r"军事|军舰|战机|武装|冲突|战争",
    r"球队|联赛|世界杯|奥运|比赛|夺冠",
    r"新闻联播|战略安全磋商|外交与安全战略对话|安全事务高级代表会晤",
)


def is_world_noise(text):
    """True for drama/geopolitics/accidents that are not ADR-market news."""
    if not text:
        return False
    return any(re.search(p, text) for p in WORLD_NOISE_PATTERNS)


def is_sector_regulation(text):
    """
    Is this INDUSTRY regulation for the consumer-lending / fintech sector?

    Needs a sector noun AND a policy/action word, so '助贷概念股大涨' or a single
    platform's product launch does not qualify, while '15家助贷平台提交专项审计
    报告' and '互联网贷款自律筹备组将扩容' both do.
    """
    if not text:
        return False
    if not any(re.search(p, text, re.IGNORECASE) for p in SECTOR_REGULATORY_PATTERNS):
        return False
    return any(re.search(p, text, re.IGNORECASE) for p in SECTOR_ACTION_PATTERNS)


def macro_tag(text):
    """English label for a macro item (first matching pattern), or 'MACRO'."""
    for pat, label in MACRO_TAGS:
        if re.search(pat, text, re.IGNORECASE):
            return label
    return "MACRO"

# Global-markets patterns: genuinely systemic US/global news that moves
# Chinese ADRs. Kept SEPARATE from the China-macro tier (below) so a Fed
# headline no longer arrives labelled as "China macro".
GLOBAL_MARKET_PATTERNS = [
    r"美联储", r"鲍威尔", r"沃勒", r"FOMC", r"非农", r"美国CPI|CPI数据",
    r"ADP数据|ADP就业", r"联邦基金利率", r"点阵图",
    # Tolerate the words BETWEEN the country and the indicator: "美国9月PPI同比
    # 增长6.3% 远超市场预期" did NOT match the old "美国PPI" pattern, so a
    # genuinely systemic inflation surprise was dropped while a Fed official's
    # small talk passed the gate.
    r"美国.{0,8}(CPI|PPI|PCE|通胀)", r"(CPI|PPI|PCE)(同比|环比|数据|增速)?",
    r"美国国债收益率|美债收益率", r"华尔街|标普500|纳斯达克指数|道琼斯",
    r"美股", r"美元指数", r"人民币汇率|离岸人民币",
    # Non-China central banks / economies: a foreign rate decision is global
    # markets news, NOT China macro, even though the headline says 加息.
    r"欧洲央行|欧央行|ECB", r"日本央行|日银", r"英国央行|英格兰银行",
    r"韩国央行|澳洲联储|加拿大央行|瑞士央行",
]
# What makes a central-bank mention MARKET-MOVING rather than small talk. A
# central bank NAME alone is no longer enough: "美联储哈马克表示：民间见闻信息可
# 提供重要的经济参考依据" reached the macro tier (it is in the user's junk list)
# purely because it says 美联储. A rate action or a hard data point is news.
SYSTEMIC_MARKERS = (
    r"降息|加息|利率决议|决议|会议纪要|纪要|缩表|扩表|点阵图|加息押注|降息押注",
    r"CPI|PPI|PCE|非农|失业率|就业数据|通胀|通缩|利率区间|基准利率",
)
# The subset of those patterns that unambiguously identifies a FOREIGN subject:
# a foreign central bank or a US-economy datapoint. An item matching one of
# these never counts as China macro unless it ALSO carries a strong China
# anchor (see is_macro). Generic market words (美股/美债/华尔街) are NOT here:
# they are useful for labelling the global tier but too weak to overrule a
# China headline.
FOREIGN_CENTRAL_BANK_PATTERNS = [
    r"美联储", r"鲍威尔", r"沃勒", r"FOMC", r"欧央行", r"欧洲央行", r"ECB",
    r"日本央行", r"日银", r"英国央行", r"英格兰银行", r"韩国央行",
    r"澳洲联储", r"加拿大央行", r"瑞士央行", r"美国非农", r"美国CPI",
]
# US / foreign sovereign and market subjects: an item about these that carries
# no China anchor is GLOBAL MARKETS news, not China macro. This is what keeps
# "美国财政部8周期国库券中标利率" and "华尔街警告美国AI债务扩张" out of the
# China section.
FOREIGN_SUBJECT_PATTERNS = FOREIGN_CENTRAL_BANK_PATTERNS + [
    r"美国财政部", r"美国国债", r"美债", r"华尔街", r"标普500",
    r"纳斯达克", r"道琼斯", r"美股",
    # Broad country/region list. Without this, a headline naming a central bank
    # the list above does not name ("匈牙利央行降息25个基点") read as China macro
    # just because it contains 央行 + 降息. Hong Kong / Macau / Taiwan are
    # deliberately absent: they are China-adjacent and their news is relevant
    # to these ADRs.
    r"美国", r"欧洲", r"欧元区", r"欧盟", r"日本", r"英国", r"德国", r"法国",
    r"意大利", r"西班牙", r"葡萄牙", r"爱尔兰", r"荷兰", r"比利时", r"卢森堡",
    r"奥地利", r"瑞士", r"瑞典", r"挪威", r"丹麦", r"芬兰", r"冰岛", r"波兰",
    r"捷克", r"斯洛伐克", r"匈牙利", r"罗马尼亚", r"保加利亚", r"希腊",
    r"克罗地亚", r"斯洛文尼亚", r"塞尔维亚", r"乌克兰", r"俄罗斯", r"白俄罗斯",
    r"土耳其", r"格鲁吉亚", r"亚美尼亚", r"阿塞拜疆", r"哈萨克斯坦",
    r"乌兹别克斯坦", r"以色列", r"沙特", r"阿联酋", r"卡塔尔", r"科威特",
    r"巴林", r"阿曼", r"伊朗", r"伊拉克", r"埃及", r"南非", r"尼日利亚",
    r"肯尼亚", r"摩洛哥", r"突尼斯", r"阿尔及利亚", r"巴西", r"墨西哥",
    r"阿根廷", r"智利", r"哥伦比亚", r"秘鲁", r"委内瑞拉", r"乌拉圭",
    r"巴拉圭", r"玻利维亚", r"厄瓜多尔", r"印度", r"巴基斯坦", r"孟加拉",
    r"斯里兰卡", r"尼泊尔", r"泰国", r"越南", r"菲律宾", r"马来西亚",
    r"新加坡", r"印度尼西亚", r"印尼", r"文莱", r"柬埔寨", r"老挝", r"缅甸",
    r"蒙古", r"韩国", r"朝鲜", r"澳大利亚", r"新西兰", r"加拿大", r"斐济",
]
# Strong, specific CHINA-policy anchors. One of these is enough to make a
# headline count as China macro on its own.
#
# NOTE: generic rate-move vocabulary (降息/加息/降准/逆回购/非农/关税) is
# deliberately NOT here. "ECB hikes 25bp" also matches 加息 and 逆回购-like
# wording, so treating those as anchors put a European Central Bank decision in
# the CHINA MACRO section. Generic monetary words only count as one half of the
# two-distinct-hits test; these anchors are the China-specific policies.
STRONG_MACRO_PATTERNS = [
    r"LPR", r"贷款市场报价利率", r"MLF", r"存款准备金",
    r"特别国债", r"专项债", r"国常会", r"政治局(?:常委会|召开会议|会议)",
    r"中央经济工作会议", r"中央金融工作会议",
    r"助贷", r"网络小贷", r"网络小额贷款", r"互联网小额贷款",
    r"消费金融", r"金融监管总局", r"银保监会", r"国家金融监督管理总局",
    # The FULL regulator name, because the abbreviation is not a substring of it:
    # "中国证券监督管理委员会" does not contain "证监会".
    #
    # NOT here (and this matters): bare 证监会, 证券交易所, 行政处罚. Those are
    # company-level announcement words - "翔丰华：向特定对象发行股票获证监会同意
    # 注册批复" became a China-macro item that way. The full regulator name is a
    # policy signal; "证监会" alone is not.
    r"中国证券监督管理委员会", r"证券监督管理委员会",
    r"互联网金融", r"互联网贷款", r"小额贷款", r"现金贷",
    r"中概股", r"中国金龙", r"退市新规", r"实体清单", r"出口管制",
    r"财政部", r"国家发改委",
]


# China-side monetary anchors. A story carrying one of these is a China story
# even when it also mentions the Fed/ECB ("中国央行下调LPR 应对美联储加息").
#
# NOTE: a bare 央行 is deliberately NOT an anchor - it is a substring of
# 欧洲央行 / 英国央行 / 日本央行, so including it made ECB and BoE headlines look
# like China stories. Foreign bank names (美联储/欧洲央行/...) are likewise never
# anchors.
#
# NOTE: the generic rate-move words (降息 / 降准 / 逆回购) are also NOT anchors.
# They appear in every country's rate headlines, so treating them as China
# anchors made "匈牙利央行降息25个基点" a China-macro item. They still count as
# one of the two hits in macro_score for a headline with no foreign subject
# ("央行降准").
CHINA_ANCHOR_PATTERNS = [
    r"中国央行", r"中国人民银行", r"人民银行", r"LPR",
    r"贷款市场报价利率", r"MLF", r"存款准备金",
    # A China index is a China story even though its name contains 纳斯达克.
    r"中国金龙", r"中概股",
    # Unambiguous China markers. They matter because the generic rate words are
    # NOT anchors: "央行降息 美联储加息预期降温 人民币汇率走强" is still a China
    # story (人民币), while "匈牙利央行降息25个基点" has none of these and stays
    # out of the China section.
    r"人民币", r"A股", r"沪深", r"上证", r"深证", r"创业板", r"科创板",
    # Unambiguous China policy / regulatory / trade-friction anchors so China
    # policy headlines mentioning the US or another country stay in China macro
    # (bare 财政部 is deliberately excluded so 美国财政部 remains foreign-only,
    # and bare 政治局 is excluded so 王毅's title "政治局委员" never matches).
    r"金融监管总局", r"银保监会", r"国家发改委", r"国常会",
    r"政治局(?:常委会|召开会议|会议)",
    r"中国财政部", r"中国证监会", r"中国证券监督管理委员会",
    r"助贷", r"消费金融", r"实体清单", r"反制关税",
    r"(?:中国|中方|对华).{0,16}出口管制|出口管制.{0,16}(?:中国|中方|对华)",
    r"中国.{0,12}(?:关税|制裁|科技企业|半导体|芯片)",
]


def is_foreign_central_bank(text):
    """True when the text is about a NON-China central bank / economy."""
    return has_foreign_subject(text)


def has_foreign_subject(text):
    """True when the text's subject is foreign (a non-China central bank, the
    US Treasury, US equities...). See FOREIGN_SUBJECT_PATTERNS."""
    if not text:
        return False
    return any(re.search(p, text) for p in FOREIGN_SUBJECT_PATTERNS)


def _foreign_subject_only(text):
    """
    The item's subject is foreign AND it carries no China anchor.

    This is the single rule that keeps the two macro tiers mutually exclusive:
    "ECB hikes 25bp" and "美国财政部回购国债" are global, while
    "中国央行下调LPR 应对美联储加息" is China macro (it has a China anchor).
    """
    if not text or not has_foreign_subject(text):
        return False
    return not any(re.search(p, text) for p in CHINA_ANCHOR_PATTERNS)


def _macro_extra_hits(text, extra):
    """Match user-configured macro_keywords safely as literals (case-insensitive)."""
    hits = []
    for raw in (extra or []):
        kw = str(raw or "").strip()
        if kw and re.search(re.escape(kw), text, re.IGNORECASE):
            hits.append(kw)
    return hits


def macro_score(text, extra=None):
    """(number of distinct China-macro patterns matched, pattern list)."""
    if not text:
        return 0, []
    hits = [p for p in MACRO_KEYWORDS if re.search(p, text)]
    for kw in _macro_extra_hits(text, extra):
        if kw not in hits:
            hits.append(kw)
    return len(hits), hits


def is_macro(text, extra=None):
    """
    Free regex gate: does this item look like BIG China macro news?

    A single generic hit is not enough. '加息' or '关税' alone used to qualify
    US Fed and tariff headlines as China macro, which is how the CHINA MACRO
    section ended up carrying US non-farm payrolls, Fed commentary and even an
    ECB rate decision. So:
      - a foreign central bank / US economy reference alone never qualifies;
      - one hit only counts when it is a strong, specific China-policy pattern;
      - two distinct hits always count (a China story mentioning the Fed too
        still qualifies).
    """
    if not text:
        return False
    # A PURE foreign central bank / US-economy reference is never China macro,
    # however many generic 加息/逆回购-style words the headline also carries
    # ("ECB hikes 25bp, Lagarde flags sticky inflation"). A China anchor wins:
    # "中国央行下调LPR 应对美联储加息" is a China story.
    if _foreign_subject_only(text):
        return False
    hits, _matched = macro_score(text, extra)
    if hits >= 2:
        return True
    if any(re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return True
    if _macro_extra_hits(text, extra):
        return True
    return False


def is_global_markets(text):
    """Free regex gate for the global-markets tier (see GLOBAL_MARKET_PATTERNS)."""
    if not text:
        return False
    return any(re.search(p, text) for p in GLOBAL_MARKET_PATTERNS)


def wants_macro_tier(text, extra=None):
    """
    Should the macro/global tier even SEE this item? (The one admission test.)

    A POSITIVE test: it must match a China-macro pattern or a systemic
    global-markets pattern. It must NOT be "anything that is not about one of my
    tickers" - that is how the tier filled up with Houthi missile strikes,
    KFC/Pepsi deals, Alcoa earnings, hurricanes and India's fuel tax: the broad
    country list makes almost every world-news headline a "foreign subject", and
    the old test accepted every one of them. Three further rules:
      - world drama has to clear the noise veto (is_world_noise);
      - a central-bank NAME alone is small talk - a rate action or hard data is
        required (SYSTEMIC_MARKERS);
      - the user's own macro_keywords still count as macros.
    """
    if not text:
        return False
    if is_world_noise(text) and not any(
            re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return False
    if is_macro(text, extra):
        return True
    if not is_global_markets(text):
        return False
    if any(re.search(p, text) for p in FOREIGN_CENTRAL_BANK_PATTERNS):
        return any(re.search(p, text) for p in SYSTEMIC_MARKERS)
    return True


def news_tier(text, extra=None):
    """
    Route one headline to its tier: 'macro', 'global' or 'ticker'.

    Order matters and is deliberately simple:
      1. WORLD NOISE (geopolitics, disasters, accidents, sport) -> 'ticker',
         i.e. not collected, UNLESS it carries a strong China-policy anchor;
      2. a foreign central bank / US-economy reference WITHOUT a China anchor
         -> 'global';
      3. a strong China-policy anchor -> 'macro';
      4. a China monetary anchor (央行/降息/LPR/逆回购...) -> 'macro';
      5. China sector/peer regulation (is_sector_regulation) -> 'macro';
      6. otherwise anything matching the global vocabulary -> 'global'.

    'extra' are the user's own macro_keywords (config), so a custom watchword
    routes exactly like the built-in ones.
    """
    if not text:
        return "ticker"
    if is_world_noise(text) and not any(
            re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return "ticker"
    if _foreign_subject_only(text):
        return "global"
    if any(re.search(p, text) for p in STRONG_MACRO_PATTERNS):
        return "macro"
    if is_macro(text, extra):
        return "macro"
    if is_sector_regulation(text):
        return "macro"
    if is_global_markets(text):
        return "global"
    return "ticker"


def tag_global_markets(items):
    """Label each item's news tier ('macro' / 'global' / 'ticker')."""
    for it in items:
        it["_tier"] = news_tier(f"{it.get('title', '')} {it.get('snippet', '')}")
    return items


def format_global_markets(items):
    """
    The 🌍 GLOBAL MARKETS section: systemic US/global items that move Chinese
    ADRs (Fed decisions, payrolls, CPI). Capped hard and OFF by default - a
    daily index-close recap is not actionable, but a Fed pivot is.
    """
    if not items:
        return None
    lines = ["🌍 GLOBAL MARKETS — systemic US/global items", ""]
    for it in items:
        title = _tg_esc(it.get("title_en") or it.get("title", ""))
        pub = (it.get("published_at") or _normalize_pub(it.get("date", "")) or "")
        lines.append(f"• {title}" + (f" 📅{_tg_esc(pub[:10])}" if pub else ""))
        if it.get("impact"):
            lines.append(f"    → {_tg_esc(it['impact'])}")
        append_source_lines(lines, it)
        lines.append("")
    return "\n".join(lines)


def format_sector_watch(items):
    """
    The 🏭 SECTOR section - optional (config sector_watch). Sector news that
    does NOT mention the company is only useful when it is explicitly labelled
    as sector context, so it is never mixed into the stock's own items.
    """
    if not items:
        return None
    lines = ["🏭 SECTOR CONTEXT — industry news, not company-specific", ""]
    for it in items:
        title = _tg_esc(it.get("title_en") or it.get("title", ""))
        ticker = _tg_esc(it.get("ticker", ""))
        pub = (it.get("published_at") or _normalize_pub(it.get("date", "")) or "")
        lines.append(f"• [{ticker}] {title}" + (f" 📅{_tg_esc(pub[:10])}" if pub else ""))
        if it.get("summary"):
            lines.append(f"    {_tg_esc(it['summary'])}")
        if it.get("impact"):
            lines.append(f"    → {_tg_esc(it['impact'])}")
        append_source_lines(lines, it)
        lines.append("")
    return "\n".join(lines)


def select_global_markets(items, config):
    """Top-N global-markets items by importance (default cap 2)."""
    cap = max(1, _cfg_int(config, "global_markets_max_per_run",
                          GLOBAL_MARKETS_MAX_PER_RUN))
    ranked = sorted([it for it in items if not it.get("is_dup")
                     and not it.get("is_known") and it.get("push", True)],
                    key=lambda it: it.get("importance") or 0, reverse=True)
    return ranked[:cap]


def collect_macro_items(conn, config, secrets, wire_cache, src_on,
                        initial_hours, run_start, now_utc_str,
                        max_age_hours=MAX_NEWS_AGE_HOURS):
    """
    Collect the "must know" tiers from the wires + one Google News macro query.

    This gathers BOTH the China-macro items and the global-markets items, and
    the caller splits them with news_tier(). It only ever kept is_macro() items
    before, which made the 🌍 GLOBAL MARKETS tier unreachable: a Fed, CPI or
    payrolls headline is global but NOT China macro, so it was discarded here -
    before the tier split that would have routed it to "GLOBAL". Six of seven
    real global headlines could never be collected.

    Everything is stored under the "MACRO" pseudo-ticker for the delta bookkeeping
    (one last_fetched record per source); the caller re-labels the global ones.
    """
    if not config.get("macro_enabled", True):
        return []
    if not secrets.get("ai_api_key"):
        # Nothing here can be pushed without the relevance triage (analyze_macro
        # fails closed), so collecting ~120 regulator/industry candidates per
        # run would be pure waste.
        print("  [macro] skipped: no AI API key, so the relevance triage cannot run.")
        return []
    extra = [str(k) for k in (config.get("macro_keywords") or []) if str(k).strip()]

    def wanted(text):
        """Admission test for the macro/global tiers (see wants_macro_tier)."""
        return wants_macro_tier(text, extra)

    raw_items = []
    for wire_src in ("Eastmoney724", "Sina724"):
        raw = wire_cache.get(wire_src)
        if raw is None:
            print(f"  [warn] macro: {wire_src} wire unavailable (delta not advanced).")
            continue
        if raw:
            set_last_fetched(conn, "MACRO", wire_src, now_utc_str)
        for it in raw:
            if wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = wire_src
                raw_items.append(item)
    if src_on("google_news_macro"):
        last = get_last_fetched(conn, "MACRO", "GoogleNewsMacro")
        since_dt = (datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
        res = fetch_rss(google_news_url(MACRO_GNEWS_QUERY, "zh"), "MACRO", since_dt,
                        source="GoogleNewsMacro", lang="zh")
        if res is None:
            print("  [warn] macro: Google News macro query failed - NOT advancing delta.")
        else:
            for it in res:
                if wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                    raw_items.append(it)
            set_last_fetched(conn, "MACRO", "GoogleNewsMacro", now_utc_str)

    # EXA neural macro search: finds BIG China news semantically - no regex
    # needed, catches differently-worded items (e.g. "助贷的生死时刻").
    if secrets.get("exa_api_key") and src_on("exa_macro"):
        last = get_last_fetched(conn, "MACRO", "ExaMacro")
        since_dt = (datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
        res = fetch_exa(MACRO_EXA_QUERY, secrets, config, since_dt=since_dt,
                        limit=8, category="news")
        if res is None:
            print("  [warn] macro: EXA macro search failed - NOT advancing delta.")
        else:
            for it in res:
                # EXA is semantically pre-filtered, but it was the ONE path that
                # skipped the tier gate entirely: a result that is neither China
                # macro nor systemic-global could take one of the three "must
                # know" seats. It still gets no keyword gate of its own (that is
                # the point of a semantic query) - just the same tier test every
                # other macro candidate passes.
                hay = f"{it.get('title', '')} {it.get('snippet', '')}"
                if not wanted(hay):
                    continue
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = "ExaMacro"
                raw_items.append(item)
            set_last_fetched(conn, "MACRO", "ExaMacro", now_utc_str)

    # DeepSeek Search macro query: the Chinese in-house index with an explicit
    # date filter. It is keyword-driven (so it complements EXA's semantic
    # recall) and costs ~$0.00075 when it returns anything, which also makes it
    # the fallback that keeps the macro tier alive once EXA's credit is gone.
    if deepseek_enabled(secrets, config, "deepseek_macro"):
        last = get_last_fetched(conn, "MACRO", "DeepSeekMacro")
        since_dt = (datetime.strptime(last, "%Y-%m-%d %H:%M:%S").replace(tzinfo=EASTERN)
                    if last else datetime.now(EASTERN) - timedelta(hours=initial_hours))
        res = fetch_deepseek_search(deepseek_macro_query(since_dt), secrets, config,
                                    since_dt=since_dt, limit=10)
        if res is None:
            print("  [warn] macro: DeepSeek Search failed - NOT advancing delta.")
        else:
            added = 0
            for it in res:
                if not wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                    continue
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = "DeepSeekMacro"
                raw_items.append(item)
                added += 1
            set_last_fetched(conn, "MACRO", "DeepSeekMacro", now_utc_str)
            if added:
                print(f"  [macro] DeepSeek Search added {added} candidate(s).")
    # Primary regulator sources (NFRA / CSRC / PBoC penalty announcements), via
    # the news index. These are the highest-signal items for lending and
    # insurance names - a fine is news when the regulator publishes it, not when
    # a portal writes it up.
    if src_on("regulators"):
        got_any = False
        for q in REGULATOR_SITE_QUERIES:
            res = fetch_rss(google_news_url(q, "zh"), "MACRO", None,
                            source="Regulator", lang="zh")
            if res is None:
                continue
            got_any = True
            for it in res:
                if wanted(f"{it.get('title', '')} {it.get('snippet', '')}"):
                    item = dict(it)
                    item["ticker"] = "MACRO"
                    raw_items.append(item)
        if got_any:
            print(f"  [macro] regulator site queries added "
                  f"{sum(1 for i in raw_items if i.get('source') == 'Regulator')} "
                  f"candidate(s).")

    # INDUSTRY REGULATION, searched by THEME rather than by company name. This is
    # the source that catches "15家助贷平台提交专项审计报告" / "互联网贷款自律筹备组
    # 将扩容": sector-wide rules that name no issuer, so every per-ticker gate
    # drops them and the company-name queries never return them. Free (Google
    # News + the Eastmoney search API in title scope), and admission is strict -
    # a sector noun AND a policy/action word.
    if src_on("sector_regulation"):
        added = 0
        for q in SECTOR_REGULATORY_QUERIES:
            res = fetch_rss(google_news_url(q, "zh"), "MACRO", None,
                            source="Sector", lang="zh")
            for it in (res or []):
                text = f"{it.get('title', '')} {it.get('snippet', '')}"
                if not is_sector_regulation(text):
                    continue
                item = dict(it)
                item["ticker"] = "MACRO"
                item["source"] = "Sector"
                raw_items.append(item)
                added += 1
        if added:
            print(f"  [macro] industry-regulation queries added {added} candidate(s).")

    seen_keys = set()
    subjects_seen = set()
    titles_seen = recent_stored_titles(conn, "MACRO")
    candidates = []
    for it in raw_items:
        # Same hard freshness backstop as the per-ticker path: a macro wire/
        # search hit with an ancient publish time is a recycled story.
        if _is_stale_item(it, max_age_hours):
            continue
        hay = f"{it.get('title', '')} {it.get('snippet', '')}"
        # Drop routine market chatter BEFORE storing it. The wire carries every
        # tick ("US futures extend gains", "spot silver rises 1.34%", "euro
        # extends decline", "SK Hynix up 2% premarket", single-stock moves).
        # Storing those filled the browsable database with rows that can never
        # be pushed - and, because only the top few macro items get scored, most
        # of them also showed up with no importance at all.
        if market_noise(hay):
            continue
        # Claim-farming / quote-page filler / forex-SEO scraper farms are not
        # macro news either.
        if is_junk_url(it.get("url", "")) or is_junk_content(
                f"{it.get('title', '')} {it.get('title_en', '')}"):
            continue
        # Same speaker, same run -> one story, but keyed PER SOURCE: the two wires
        # often carry different remarks from the same ministry, and one shared set
        # silently collapsed them into a single item.
        subject = wire_subject_key(it.get("title", ""))
        if subject:
            subj_key = (it.get("source", ""), subject)
            if subj_key in subjects_seen:
                continue
            subjects_seen.add(subj_key)
        key = (it["source"], it["id"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        # Same-title guard. The macro path used to bypass it (it inserts rows
        # directly instead of going through ingest_items), so an item arriving
        # from two sources in one run was stored twice - the user saw the same
        # headline twice in the panel, at the same second.
        title_key = normalize_title(it.get("title", ""))
        if title_key and title_key in titles_seen:
            continue
        if title_key:
            titles_seen.add(title_key)
        it["published_at"] = _normalize_pub(it.get("date", ""))
        it["first_seen"] = run_start
        if is_new(conn, "MACRO", it["source"], it["id"], it["title"]):
            candidates.append(it)

    # The AI now decides relevance, so the pool is deliberately WIDER than the
    # storage cap: pool -> AI triage -> keep the relevant ones (capped). The old
    # 12-item cap meant the model only ever saw whatever the tape printed last,
    # while everything else (including the junk) was stored unfiltered.
    store_cap = max(1, _cfg_int(config, "macro_triage_pool_max",
                                MACRO_TRIAGE_POOL_MAX))
    # Collapse same-story copies BEFORE the cap: one regulatory story arrives from
    # 新浪/搜狐/雪球/界面 with four different headlines, and without this the 12
    # slots held ~6 distinct stories. Keeps the best-sourced copy of each.
    candidates, collapsed = dedupe_same_story(candidates)
    if collapsed:
        print(f"  [macro] collapsed {collapsed} same-story macro copy(ies).")
    if len(candidates) > store_cap:
        # PRIORITY, not insertion order. The cap used to take the first N
        # candidates, and the wires are collected first - so on a busy run the
        # slots went to wire items and the industry-regulation and regulator
        # candidates (the whole point of those sources) were cut off before they
        # could be scored. Sector regulation wins a seat, then regulator
        # penalties, then the semantic/Google macro query, then the wires.
        def _cap_key(it):
            prio = MACRO_SOURCE_PRIORITY.get(it.get("source", ""), 2)
            dt = _parse_pub(it.get("published_at") or it.get("date") or "")
            return (prio, -(dt.timestamp() if dt else 0))
        candidates.sort(key=_cap_key)
        print(f"  [macro] {len(candidates)} candidate(s) from the tape; sending the "
              f"top {store_cap} to the AI for relevance triage (industry/regulator "
              f"first).")
        candidates = candidates[:store_cap]
    for it in candidates:
        mark_seen(conn, "MACRO", it["source"], it["id"], it["title"], it.get("url", ""))
        it["_run_id"] = run_start
        stage_item(conn, it)          # promoted after the AI groups events
    return candidates


# ---------------------------------------------------------------------------
# Routine-market filter for the macro/global tiers
# ---------------------------------------------------------------------------
# The 7x24 wires carry the whole tape, not just news. Filtering only by
# "is this macro-ish" let the database fill with tick-by-tick market chatter:
# "US stock futures extend gains", "spot silver rises 1.34%", "euro extends
# decline against dollar, last at $1.1576", "SK Hynix up over 2% in premarket",
# "VIX falls 1.49 points", single-stock quotes. Those can never be actionable
# and only the top few macro items get an AI score, so the rest were stored with
# no importance at all - pure clutter.
ROUTINE_MARKET_PATTERNS = [
    r"盘前|盘后|premarket|pre-market|after-?hours",
    r"(涨幅|跌幅|升幅|降幅)?(扩大|收窄)(至|到)",
    r"(涨|跌|升|降)[\d.]+\s*(%|％|个百分点|个基点|点)",
    r"上涨|下跌|走高|走低|回落|反弹|跳水",
    r"报[\d.,]+\s*(美元|元|点|%|％)",
    r"最新报|现报|报收|收于|收盘价",
    r"extend(s|ed)?\s+(gains|losses|decline|rally)",
    r"(falls?|rises?|drops?|jumps?|gains?|slides?|climbs?|sinks?|retreats?|extends?|ticks?|eases?|holds?|wavers?|closes?)\b[^.;]{0,24}?\b[\d.]+\s*(%|point|bp|basis point)",
    r"(falls?|rises?|drops?|up|down)\s+(over|more than|nearly)\s+[\d.]+\s*%",
    r"创(日内|历史|阶段)?新(高|低)",
    r"一度|盘中|盘中触及",
    r"美元指数|dollar index",
    r"(欧洲|欧元|英镑|日元|美元).{0,12}(跌|涨|走低|走高|贬值|升值)",
    r"\b(euro|yen|sterling|yuan|dollar)\b[^.;]{0,40}\b(extends?|falls?|rises?|slips?|drops?|weakens?|strengthens?|gains?)\b",
    # Treasury yields / auctions / buybacks: market mechanics, not policy.
    r"(10|2|30|two|ten|thirty)[\s-]*year[^.;]{0,12}(treasury|note|bond)?[^.;]{0,12}(yield|收益率)",
    r"(国债|美债).{0,8}(收益率|回购|招标|中标|发行)",
    r"国库券|Treasury (bill|auction|buyback|note|bond)",
    r"国际金价|现货(黄金|白银|原油)|WTI|布伦特|Brent|COMEX",
    r"金价|油价|银价",
    r"VIX|恐慌指数|fear index",
    r"空头头寸|short interest",
    # Rate-odds chatter: the market's betting line, not a policy action.
    r"加息预期|降息预期|rate-?hike (odds|bets|expectations|probability)|"
    r"Fed (rate )?(odds|bets)|expects? .{0,12}(rate hike|rate cut|加息|降息)|"
    r"traders? .{0,24}(odds|bets|expect)|概率|押注|预计.{0,6}(加息|降息)",
    r"隔夜逆回购|reverse repo|RRP",
    r"外汇指数|currency index|emerging[- ]market",
    # A market reaction to a data release is still just a market reaction
    # ("After inflation data, euro extends decline..."). The release itself
    # ("US August CPI rises 3.4%") is kept by the noteworthy list.
    r"(after|following|despite|amid|on)\s+.{0,24}?\b(inflation|CPI|jobs|payroll|GDP)\b",
    # Chinese market statistics: a bare "上涨0.23%"-style move. A data RELEASE
    # states a comparison ("同比上涨3.2%", "高于预期") and is kept below.
    r"(上涨|下跌|上升|下降|回落|走高|走低|增长|下滑)\s*[\d.]+\s*(%|％|个百分点|点)",
    r"(数据|通胀数据)(公布|发布)?(后|之后)",
    # A single-stock quote with a bare move verb: "SK海力士盘前跌3.05%，现报141.65
    # 美元" (live triage let one through as relevant because its snippet mentioned
    # a CPI print). The patterns above need a longer verb (下跌/回落) or English
    # wording, so bare 涨/跌 slipped past.
    r"(盘前|盘后|现报|收报|早盘|尾盘)?\s*[\u4e00-\u9fffA-Za-z0-9.]{2,12}(涨|跌|升|降)\s*[\d.]+\s*%",
]
# Two or more ticker moves in one headline is a tape recap, not news. Catches
# bare move verbs too ("SK海力士盘前跌3.05%"), which the longer Chinese patterns
# above miss.
_MOVE_RE = re.compile(
    r"[\u4e00-\u9fffA-Za-z0-9.]{2,12}\s*(涨|跌|升|降)\s*[\d.]+\s*%"
    r"|[\u4e00-\u9fff]{2,10}\s*[-+]\s*[\d.]+\s*%")
# Macro data releases ("CPI同比上涨3.2%", "PPI同比下降2.5%", "消费贷利率下降0.3%")
# are NOT equity tape moves and must not trigger the tape-recap short-circuit.
_MACRO_DATA_MOVE_RE = re.compile(
    r"(?:同比|环比|利率)[^\s,，。；;]{0,4}(?:涨|跌|升|降)\s*[\d.]+\s*%")
INDEX_RE = re.compile(r"(?<!价格)(?<!物价)指数|(?<!price )index", re.IGNORECASE)
# Words that mark a headline as a session/quote report rather than a story.
_TAPE_CONTEXT_RE = re.compile(r"盘前|盘后|现报|收报|早盘|尾盘|中概股|premarket|pre-market")
# A market item that ALSO carries one of these is real macro news and is kept.
# Deliberately NARROW: an actual policy ACT or a data RELEASE, never the
# market's reaction to one, and never the market's odds on one.
NOTEWORTHY_MARKET_PATTERNS = [
    r"加息\s*\d|降息\s*\d|上调.{0,6}利率|下调.{0,6}利率",
    r"(hikes?|cuts?|raises?|lowers?)\s+(rates?|the (benchmark|policy) rate)",
    r"利率决议|议息会议|点阵图|政策声明",
    # A data release: the noun followed by a reported change (never a bare
    # mention of "inflation data", which is usually a market reaction).
    r"(CPI|通胀|inflation|PPI|非农|payrolls?|失业率|GDP|出口|进口)"
    r"\s*(同比|环比)?\s*(rise|rose|rises|fall|fell|falls|jump|jumps|climb|climbs|"
    r"slow|slows|accelerat|ease|eases|beat|beats|miss|misses|print)",
    # Chinese data release: needs a comparison, which market stats lack.
    r"(同比|环比|超预期|高于预期|低于预期|不及预期|超出预期)",
    r"(CPI|GDP|非农|通胀)\s*(数据)?\s*(公布|发布|出炉)",
    r"衰退|recession", r"刺激|stimulus", r"关税|tariff", r"制裁|sanction",
    r"降准|LPR|MLF|存款准备金|货币政策|宽松|紧缩",
    r"助贷|消费金融|小额贷款|互联网贷款|贷款新规",
    r"证监会|金融监管总局|银保监会|国务院|发改委|政治局",
    r"中央金融|中央经济|国常会|中国金龙|中概股",
]
ROUTINE_MARKET_RE = re.compile("|".join(ROUTINE_MARKET_PATTERNS), re.IGNORECASE)
NOTEWORTHY_MARKET_RE = re.compile("|".join(NOTEWORTHY_MARKET_PATTERNS),
                                  re.IGNORECASE)


_TV_DIPLOMACY_NOISE_RE = re.compile(
    r"新闻联播|战略安全磋商|外交与安全战略对话|安全事务高级代表会晤"
)


def market_noise(text):
    """
    True when an item is routine market chatter that should never be stored.

    It is noise when it looks like price/market reporting AND carries no
    policy-grade subject. "Fed's Powell says further hikes possible" and
    "US August CPI rises 3.4%" survive (they have a subject that matters);
    "Nasdaq 100 futures extend gains to 1%" and "SK Hynix up 2% premarket"
    do not.
    """
    if not text:
        return False
    if _TV_DIPLOMACY_NOISE_RE.search(text):
        return True
    # A headline that ENUMERATES PRICE MOVES is tape, whatever subject it also
    # name-drops. This must be checked before the noteworthy list, because such a
    # recap often carries policy-grade words as context ("...盘前跌3.05%...美国9月
    # CPI高于预期推升加息与融资成本"), and the noteworthy test used to rescue it.
    # Strip macro YoY/MoM/rate data phrases first so CPI/PPI/PCE/rate-cut
    # announcements are not mistaken for stock-tape moves.
    tape_text = _MACRO_DATA_MOVE_RE.sub(" ", text)
    moves = len(_MOVE_RE.findall(tape_text))
    if moves >= 2:
        return True
    if moves >= 1 and (_TAPE_CONTEXT_RE.search(tape_text) or INDEX_RE.search(tape_text)):
        return True
    if not ROUTINE_MARKET_RE.search(text):
        return False
    return not NOTEWORTHY_MARKET_RE.search(text)


def purge_macro_noise(conn, dry_run=False):
    """
    Delete stored macro/global rows that the new quality gate would never keep,
    plus unanalyzed macro rows that were never going to be pushed.

    The macro tier used to store EVERY candidate the wires produced and only
    score the top few, so the browsable database filled with tape chatter
    ("US futures extend gains", "SK Hynix up 2% premarket") that showed up with
    no importance at all. This removes that backlog. Pushed rows are never
    touched - they are the record of what was actually delivered.

    Returns (deleted, scanned).
    """
    rows = conn.execute(
        "SELECT id, title_raw, title_en, snippet, pushed, importance FROM news "
        "WHERE ticker IN ('MACRO', 'GLOBAL')").fetchall()
    doomed = []
    for row in rows:
        # Positional access: this connection has no row factory.
        row_id, title_raw, title_en, snippet, pushed, importance = row[:6]
        if pushed:
            continue                       # never delete what was delivered
        hay = " ".join(str(x or "") for x in (title_raw, title_en, snippet))
        if market_noise(hay):
            doomed.append(row_id)
        elif importance is None:
            # Stored but never scored, and not delivered: the wire's leftovers.
            doomed.append(row_id)
    if dry_run:
        return len(doomed), len(rows)
    for chunk_start in range(0, len(doomed), 200):
        chunk = doomed[chunk_start:chunk_start + 200]
        conn.execute("DELETE FROM news WHERE id IN (%s)"
                     % ",".join("?" * len(chunk)), chunk)
    conn.commit()
    return len(doomed), len(rows)

def analyze_macro(macro_items, config, secrets, conn, run_start, pseudo="MACRO"):
    """
    ONE tiny batched AI call for the macro items (translate + score + impact
    on the user's fintech names) - typically 0-3 items, so a few hundred
    tokens per run at most. When macro_translate is off (or no AI key), falls
    back to pushing the raw Chinese headline + an English tag: ZERO AI cost.
    """
    if not macro_items:
        return []
    key = secrets.get("ai_api_key", "")
    macro_extra = [str(k) for k in (config.get("macro_keywords") or []) if str(k).strip()]
    batch_sids = [it.get("_staging_id") for it in macro_items if it.get("_staging_id")]
    # ai_analyze() already injects relevance_test_prompt(config) for macro/global
    # modes; only add tier-specific scoring guidance here.
    extra = ""
    if pseudo == "GLOBAL":
        extra += (
            "IMPORTANCE SCALE (this is the GLOBAL MARKETS tier): 8-10 = a "
            "systemic event that reprices global risk and Chinese ADRs "
            "(a Fed rate decision/pivot, an inflation or payrolls surprise, a "
            "major tariff or sanctions action); 5-7 = notable macro data or "
            "index moves; 2-4 = a routine daily session recap (index closed "
            "down 0.3%, premarket futures fell). Score routine recaps LOW and "
            "set push=false for them - the user does not need a daily index "
            "recap.\n")
    if config.get("macro_translate", True) and key:
        profile = ({"name_zh": "全球宏观", "name_en": "Global Markets",
                    "subsidiaries_zh": [], "subsidiaries_other": []}
                   if pseudo == "GLOBAL" else
                   {"name_zh": "中国宏观", "name_en": "China Macro",
                    "subsidiaries_zh": [], "subsidiaries_other": []})
        meta = {pseudo: profile, "MACRO": profile}
        # THE AI IS THE FILTER (prompt_mode ensures GLOBAL gets the global-markets
        # analyst prompt even though rows keep ticker="MACRO").
        analyzed = ai_analyze(macro_items, config, secrets, meta,
                              conn=conn, run_start=run_start,
                              prompt_mode=pseudo.lower(), prompt_extra=extra)
        # Storage: keep ONLY what the AI accepted as relevant to this portfolio.
        # The tape is ~1,400 items a run and the regex gate cannot tell a
        # hydrogen-pilot notice from a lending regulation (both are Chinese
        # policy), which is how "Sri Lanka RMB clearing bank opened in Colombo"
        # got stored. The model is asked the relevance question directly, with
        # the reject categories spelled out in the prompt.
        kept, rejected = [], []
        for it in analyzed:
            verdict = it.get("relevant")
            if verdict is False:
                it["_drop_reason"] = "ai_irrelevant"
                rejected.append(it)
                continue
            if verdict is None:
                # No verdict (the model was not asked, or the whole response was
                # unusable). Fall back to the STRICT screen - market chatter plus
                # the keyword gate - never the raw pool, which is exactly the
                # firehose this replaced.
                text = f"{it.get('title', '')} {it.get('title_en', '')} " \
                       f"{it.get('snippet', '')}"
                if market_noise(text) or not (wants_macro_tier(text, extra=macro_extra)
                                              or is_sector_regulation(text)):
                    it["_drop_reason"] = "no_ai_verdict_strict_screen"
                    rejected.append(it)
                    continue
            kept.append(it)
        store_cap = max(1, _cfg_int(config, "macro_store_max_per_run",
                                    MACRO_STORE_MAX_PER_RUN))
        kept.sort(key=lambda it: it.get("importance") or 0, reverse=True)
        cap_dropped = []
        if len(kept) > store_cap:
            cap_dropped = kept[store_cap:]
            kept = kept[:store_cap]
        if rejected or cap_dropped:
            delete_rescued_rows(conn, rejected + cap_dropped)
        if rejected or len(analyzed) != len(kept):
            print(f"  [{pseudo.lower()}] AI triage: {len(kept)} kept, "
                  f"{len(rejected)} irrelevant -> not stored.")
            for it in rejected[:6]:
                print(f"      dropped: {(it.get('title') or '')[:66]}")
        # One row per EVENT: promote the canonical item of each event into
        # `news` before writing the AI fields back (the row must exist first).
        # Pass explicit batch_sids so promoting MACRO does not close GLOBAL's
        # staging rows before GLOBAL is analyzed.
        promoted, copies, known = promote_run(
            conn, kept, run_id=None if batch_sids else run_start,
            tickers=None if batch_sids else ["MACRO"], staging_ids=batch_sids)
        if copies or known:
            print(f"  [{pseudo.lower()}] {len(kept)} item(s) -> {promoted} "
                  f"event row(s); {copies} same-event copy(ies) + {known} "
                  f"already-delivered repeat(s) not stored again.")
        for it in kept:
            update_news_ai(conn, it)
        analyzed = kept
        cap = _cfg_int(config, "macro_max_per_run", 3) if pseudo == "MACRO" \
            else _cfg_int(config, "global_markets_max_per_run", GLOBAL_MARKETS_MAX_PER_RUN)
        ranked = sorted(
            [it for it in analyzed
             if not it.get("is_dup") and not it.get("is_known") and it.get("push", True)],
            key=lambda it: it.get("importance") or 0, reverse=True)
        # The global tier additionally requires a real score: a recap the model
        # scored 3 must not occupy a seat.
        if pseudo == "GLOBAL":
            ranked = [it for it in ranked if (it.get("importance") or 0) >= 5]
        else:
            # The China-macro tier had NO floor: it is always pushed (never
            # floor-capped) on top of the digest's seats, so a routine item the
            # model scored 4 took one of the three "must know" places. A real
            # floor is what makes the section signal rather than filler.
            macro_floor = _cfg_int(config, "macro_min_importance",
                                   MACRO_MIN_IMPORTANCE)
            if macro_floor > 0:
                ranked = [it for it in ranked
                          if (it.get("importance") or 0) >= macro_floor]
        return ranked[:cap]
    # Zero-AI fallback (no key, or macro_translate off): raw Chinese headline +
    # English tag, always pushed (capped). No model filtered these, so the STRICT
    # keyword gate decides what is stored - otherwise this path recreates the
    # firehose - and the rows must be promoted explicitly, because
    # collect_macro_items now only STAGES them.
    keep = []
    for it in macro_items:
        text = f"{it.get('title', '')} {it.get('snippet', '')}"
        if market_noise(text):
            continue
        if wants_macro_tier(text, extra=macro_extra) or is_sector_regulation(text):
            keep.append(it)
    if conn is not None and (keep or batch_sids):
        promote_run(conn, keep, run_id=None if batch_sids else run_start,
                    tickers=None if batch_sids else ["MACRO"],
                    staging_ids=batch_sids)
    if len(macro_items) != len(keep):
        print(f"  [{pseudo.lower()}] no AI triage: strict gate kept {len(keep)} of "
              f"{len(macro_items)} candidate(s).")
    if not key:
        # No key at all (as opposed to the deliberate macro_translate=false
        # opt-out, which keeps its zero-AI delivery): nothing judged these, so
        # they are stored for browsing and NOT pushed. The strict regex gate is
        # not a substitute for the relevance test - it is the gate that let the
        # Sri Lanka RMB clearing bank and hydrogen-pilot notices through.
        print(f"  [{pseudo.lower()}] no AI key - {len(keep)} item(s) stored, "
              f"nothing pushed (no relevance triage available).", file=sys.stderr)
        for it in keep:
            it["title_en"] = it.get("title", "")
            it["impact"] = ""
            it["importance"] = 1
            it["push"] = False
            it["reason"] = "No AI API key - stored only"
            if conn is not None:
                update_news_ai(conn, it)
        return []
    for it in keep:
        it["title_en"] = it.get("title", "")
        it["impact"] = ""
        it["importance"] = 8 if pseudo == "MACRO" else 5
        it["push"] = True
        if conn is not None:
            update_news_ai(conn, it)
    cap = _cfg_int(config, "macro_max_per_run", 3) if pseudo == "MACRO" \
        else _cfg_int(config, "global_markets_max_per_run", GLOBAL_MARKETS_MAX_PER_RUN)
    return keep[:cap]


def format_macro(items):
    """The 'China Macro' digest section - big China policy/market news, shown
    at the top of the digest, tagged with an English label."""
    if not items:
        return None
    lines = ["📢 CHINA MACRO — big policy/market news", ""]
    for it in items:
        title = _tg_esc(it.get("title_en") or it.get("title", ""))
        tag = _tg_esc(macro_tag(f"{it.get('title', '')} {it.get('snippet', '')}"))
        pub = (it.get("published_at")
               or _normalize_pub(it.get("date", "")) or "")
        lines.append(f"• [{tag}] {title}" + (f" 📅{_tg_esc(pub[:10])}" if pub else ""))
        if it.get("impact"):
            lines.append(f"    → {_tg_esc(it['impact'])}")
        append_source_lines(lines, it)
        lines.append("")
    return "\n".join(lines)


def collect_sector_watch(sector_report, conn, config, secrets, run_start,
                         meta_map=None):
    """
    Optional 🏭 SECTOR tier (config sector_watch, default OFF).

    Items that are about the company's INDUSTRY but never mention the company
    are stored as `_sector` during ingestion. When the tier is enabled they get
    one small batched AI call per ticker and the best few (capped globally) are
    shown in a separate, clearly-labelled section - so sector context is
    available without polluting the per-stock items.

    'meta_map' is the effective per-ticker profile (company_lookup + config
    overrides). It used to be passed as an EMPTY dict, so the prompt fell back
    to the bare ticker as the company name and had no site/subsidiaries - the
    sector items were scored with less context than the ticker items.
    """
    if not config.get("sector_watch", SECTOR_WATCH_DEFAULT):
        return []
    meta_map = meta_map or {}
    pool = []
    for ticker, items in (sector_report or {}).items():
        if not items:
            continue
        batch_sids = [it.get("_staging_id") for it in items if it.get("_staging_id")]
        reviewed = ai_analyze(items, config, secrets,
                              {ticker: meta_map.get(ticker, {})}, conn=conn,
                              run_start=run_start, prompt_mode="sector",
                              prompt_extra=("IMPORTANCE SCALE (this is the "
                                            "SECTOR tier): 8-10 = a sector-wide "
                                            "change that directly alters this "
                                            "company's market (new regulation, "
                                            "a big industry shock); 5-7 = "
                                            "meaningful industry development; "
                                            "2-4 = generic industry commentary. "
                                            "Score generic commentary LOW and "
                                            "set push=false for it.\n"))
        # Scope promotion strictly to this ticker's sector staging IDs so
        # un-analyzed company news for the same ticker stays recoverable.
        promoted, copies, known = promote_run(
            conn, reviewed, run_id=None if batch_sids else run_start,
            staging_ids=batch_sids)
        if copies or known:
            print(f"  [sector] {len(reviewed)} item(s) -> {promoted} event row(s); "
                  f"{copies} copy(ies) + {known} repeat(s) not stored again.")
        for it in reviewed:
            update_news_ai(conn, it)
            if it.get("push", True) and (it.get("importance") or 0) >= 5 \
                    and not it.get("is_dup") and not it.get("is_known"):
                it["_sector"] = True
                pool.append(it)
    pool.sort(key=lambda it: it.get("importance") or 0, reverse=True)
    cap = max(1, _cfg_int(config, "sector_watch_max_per_run",
                          SECTOR_WATCH_MAX_PER_RUN))
    return pool[:cap]
