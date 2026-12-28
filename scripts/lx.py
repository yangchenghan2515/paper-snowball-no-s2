#!/usr/bin/env python3
# Copyright 2026 yangchenghan2515
# SPDX-License-Identifier: Apache-2.0
"""lit-expand 数据层：Exa 找种子论文，OpenAlex 补元数据、沿引文图扩一层，去重、记账、打分、交接。只用标准库。

一次文献拓展 = 一个运行目录：
  budget.json        Exa 调用次数上限（init 写入，不覆盖）
  exa_ledger.jsonl   Exa 账本：每次请求前先预留并写盘，拿到正常响应再结算
  items.jsonl        论文条目。key = arxiv:<编号>；没有 arXiv 编号的用 doi:<DOI>，再没有用 oa:<OpenAlex W 号>；
                     Exa 在论文站点上找到、但没解析出编号的用 web:<url>。旧目录里的 s2:<paperId> 照常读，新运行不再产生。
                     入库时对全库做身份去重：arXiv 号、DOI、规范化标题任一相同就算同一篇（arXiv 版和发表版只入一次）
  queries.jsonl      每次查询的记录：返回数、新增数、Exa 花费
  marks.jsonl        相关度（0–3），模型读完标题和摘要后写入
  paper_links.jsonl  每个种子扩出来的原始结果（dir=oa_seed）和共同引用、related_works 的解析结果（dir=oa_global），
                     续跑和排序特征要用
  coupling_cands.jsonl  书目耦合的全部结果（身份、k；k≥2 的带摘要），不进 items.jsonl；coupling_state.json 记分块进度
  rank.jsonl         lx rank 给打分子代理的清单：前 N 篇和抽检里还没打分的，打乱，不带名次和分数
  rank_meta.json     lx rank 的冻结记录：每篇的名次、模型分数、是否抽检，随机种子、正则、锚点（只给主代理和报告）
  specter2_vecs.npz  本地 SPECTER2 向量缓存（按文本的 sha1），lx rank 被杀后重跑不重算
  rank_notext.jsonl  lx rank 时排进打分范围、但没有摘要的条目：主代理看标题逐篇单条打，note 以 [仅标题] 开头
  audit.jsonl        lx audit 抽出的双盲复打样本（不带分数）；audit_marks.jsonl 是复打结果，连同复打入库时的主分数
  handoff.txt        交接清单（arXiv 编号），给下载和精读用
  items.jsonl 里 text 只放摘要（OpenAlex、arXiv、Crossref、PMLR 给的）；Exa 带回的网页摘录放 hl，不当摘要读、不进打分。
  items.jsonl 里 lx abstracts 补的字段：text_src（摘要来自 arxiv、crossref 或 pmlr）、abs_tried（查过没补到的日期）、
                     fill_mark_n（补到时 marks.jsonl 的行数：这之前的分数是没看摘要打的，lx list --refill 列出要重打的）

OpenAlex key 从 macOS 钥匙串（service openalex-api，账户名是当前用户名）读，没有再读 ~/.config/paper-snowball/openalex-api
（Linux 只读这个文件，权限要是 600）；放在 Authorization 头里，从不打印。
语义检索之间至少隔 1 秒。当日额度用完（429，reason 是每日额度）时已做的落盘、非 0 退出，报这个账号的重置时刻；
其他 429 按服务器给的 Retry-After 等（至少 3、10、30、60、60 秒）再重试，仍失败和网络错误一样落盘退出，再跑同一条命令续跑。
lx rank 的向量用本地 SPECTER2（独立 venv 里的 specter2_embed.py，子进程调用；setup_specter2.sh 安装）。
"""
import argparse, datetime as dt, errno, getpass, hashlib, html, http.client, json, math, os, re, subprocess, sys, time, urllib.error, \
    unicodedata, urllib.parse, urllib.request
from pathlib import Path

EXA_SERVICE = os.environ.get("LX_EXA_SERVICE", "exa-api")
# key 文件目录，文件名就是服务名：Linux 上存 key 的地方，macOS 钥匙串里没有时也读
KEY_DIR = os.path.expanduser("~/.config/paper-snowball")
# 可选：钥匙串里没有 Exa key 时，先读 LX_EXA_KEY_FILE 指定的文件，再读 KEY_DIR 里的
EXA_KEY_FILE = os.path.expanduser(os.environ.get("LX_EXA_KEY_FILE", ""))
DEFAULT_EXA_MAX = 10
# expand 自己找来的论文的首次发现路径，默认不再当种子（只扩一层）。coupling 是 lx rank 给书目耦合层入库用的；
# similar、multisim 是旧目录（S2 版）的路径
DERIVED = ("citedby", "ref", "related", "sem", "sem_recent", "coupling", "similar", "multisim")

# ---- OpenAlex ----
OA = "https://api.openalex.org"
OA_SERVICE = os.environ.get("LX_OA_SERVICE", "openalex-api")
# 各类请求取哪些字段
OA_SEL = "id,doi,display_name,publication_year,locations,primary_location"           # 被引、解析、语义检索
OA_SEL_FULL = "id,doi,display_name,publication_year,cited_by_count,abstract_inverted_index,locations,primary_location"
OA_VER_SEL = "id,display_name,referenced_works,related_works"                         # 版本解析
OA_COUP_SEL = OA_SEL + ",referenced_works,cited_by_count,abstract_inverted_index"     # 耦合：顺带取摘要，省掉补摘要那一轮
OA_MAX_CITES = 200       # 每个种子最多取多少条被引（按发表日期倒序）
OA_SEM_CHARS = 1400      # 语义检索查询串上限（接口实测 1500 字）
OA_COUP_MAX_CITED = 500  # 书目耦合：总被引超过它的参考文献不进查询池（k 仍对完整池数）
OA_COUP_CHUNK = 50       # 书目耦合：每次查询带多少篇参考文献
OA_SEM_GAP, OA_GAP = 1.05, 0.05  # 语义检索所有用户 1 次/秒；其余带 key 30 次/秒，留余量

# arXiv 本站、doi，以及常见镜像（alphaXiv、arxiv.gg、arxiv.science、emergentmind、HF Papers）都归到同一篇论文。
# 链接路径必须整段匹配（2601.000012345junk 这类不算）。只认 2007 年以后的新式编号：旧式编号（hep-th/9901001）
# 拼进接口路径会被斜杠拆开，这类老论文用 DOI 或 OpenAlex W 号输入
ARXIV_PATH = re.compile(r"/(?:abs|pdf|html|overview|papers)/(\d{4}\.\d{4,5})(?:v\d+)?(?:\.pdf)?/?"
                        r"|/10\.48550/arxiv\.(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
ARXIV_NEW = re.compile(r"\d{4}\.\d{4,5}")
ARXIV_DOI = re.compile(r"10\.48550/arxiv\.(\d{4}\.\d{4,5})", re.I)
NO_SPACE = r"[^\s\x00-\x1f\x7f]+"  # DOI、PDF 链接里不许有空白和控制字符：写进交接清单时会多出一行
ARXIV_HOSTS = {"arxiv.org", "export.arxiv.org", "doi.org", "dx.doi.org", "alphaxiv.org", "arxiv.gg", "arxiv.science",
               "emergentmind.com", "huggingface.co"}
# Exa 返回的非 arXiv 结果，只留这些论文站点上的；博客、仓库、视频丢掉
PAPER_HOSTS = ("openreview.net", "aclanthology.org", "proceedings.mlr.press", "proceedings.neurips.cc", "papers.nips.cc",
               "dl.acm.org", "ieeexplore.ieee.org", "link.springer.com", "sciencedirect.com", "roboticsproceedings.org",
               "semanticscholar.org", "openaccess.thecvf.com", "ojs.aaai.org", "ijcai.org", "jmlr.org", "nature.com",
               "science.org", "biorxiv.org", "pnas.org", "frontiersin.org", "mdpi.com", "researchgate.net")


# ---------- 存储与记账 ----------
def jl_read(p):
    p = Path(p)
    # 只按 \n 分行：splitlines 还会在 U+2028/2029/0085 处断行，而 ensure_ascii=False 不转义它们
    return [json.loads(l) for l in p.read_text().split("\n") if l.strip()] if p.exists() else []

def jl_append(p, rows):
    with open(p, "a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

def budget(d):
    p = Path(d, "budget.json")
    if not p.exists():
        sys.exit(f"{d} 不是运行目录：先 lx init")
    return json.loads(p.read_text())

def check_cap(d, field="exa_max_calls"):
    cap = budget(d).get(field)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
        sys.exit(f"budget.json 的 {field} 必须是非负整数，现在是 {cap!r}")
    return cap

def ledger_pages(d, name, unit=None):
    """读账本并校验：每个 page 先恰好一条 reserved、至多一条 actual；值是非负整数（unit 不为空时必须等于 unit）。
    任何不合规（坏 JSON、重复预留或结算、先结算后预留）都直接拒绝，宁可停也不少算。"""
    try:
        rows = jl_read(Path(d, name))
    except ValueError as e:
        sys.exit(f"{name} 不是合法 JSONL（{e}），拒绝继续")
    pages = {}
    for r in rows:
        ok = isinstance(r, dict) and isinstance(r.get("page"), str) and len(set(r) & {"reserved", "actual"}) == 1
        k = next(iter(set(r) & {"reserved", "actual"}), None) if ok else None
        v = r.get(k) if ok else None
        ok = ok and isinstance(v, int) and not isinstance(v, bool) and v >= 0 and (unit is None or v == unit)
        p = pages.get(r.get("page")) if ok else None
        ok = ok and (k == "reserved" and p is None or k == "actual" and p is not None and "actual" not in p)
        if not ok:
            sys.exit(f"{name} 有非法记录 {r}，拒绝继续")
        pages.setdefault(r["page"], {})[k] = v
    return pages

def ledger_spent(d, name, unit=None):
    """已结算的按实际计，未结算的（进程被杀、请求失败）按预留计。"""
    return sum(p.get("actual", p["reserved"]) for p in ledger_pages(d, name, unit).values())

def new_page_id(d, name):
    import uuid
    used = ledger_pages(d, name)
    for _ in range(5):  # 完整 uuid 基本不会撞，撞了换一个；连续撞说明 uuid 坏了，停下而不是复用
        pid = uuid.uuid4().hex
        if pid not in used:
            return pid
    sys.exit(f"{name}：连续 5 次生成的 page ID 都已存在，拒绝继续")

def ledger_write(d, row, name="exa_ledger.jsonl"):
    with open(Path(d, name), "a") as f:
        f.write(json.dumps(row) + "\n")
        f.flush()
        os.fsync(f.fileno())

# 控制字符、零宽空格、双向控制符、Unicode 标签字符：抓回内容里人看不见、模型读得到的部分，入库前去掉
# （保留 \t \n，以及 emoji 拼接要用的 U+200C/U+200D）
HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f\x85\u200b\u200e\u200f\u061c\u2028-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]")

def strip_hidden(v):
    if isinstance(v, str):
        return HIDDEN.sub("", v)
    if isinstance(v, list):
        return [strip_hidden(x) for x in v]
    return {k: strip_hidden(x) for k, x in v.items()} if isinstance(v, dict) else v

def norm(s):
    """规范化标题：只留小写字母和数字。非拉丁文字的标题规范化后为空，不参与标题匹配。"""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())

def ident(it):
    """条目 → (arXiv 号, 小写 DOI, 规范化标题)，没有的位置是 None / ""。"""
    k = it.get("key") or ""
    return (k[6:] if k.startswith("arxiv:") else None, (it.get("doi") or "").lower() or None, norm(it.get("title")))

def canon(it):
    """身份键，优先级 arXiv 号 > DOI > 规范化标题；三样都没有返回 None。"""
    ax, doi, t = ident(it)
    return f"ax:{ax}" if ax else f"doi:{doi}" if doi else f"t:{t}" if t else None

GENERIC_TITLE = 20  # 规范化标题短于这么多字符算通用标题（「introduction」「conclusion」这类，同名的多是别的论文）

def hard_ids(it):
    """(arXiv 号, 非 arXiv 的 DOI)：只有标题相同时，用它判断是不是同一篇。arXiv DOI（10.48550/arxiv.*）算 arXiv 号，
    所以 arXiv 版和期刊版（arXiv DOI 对期刊 DOI）照样合并。"""
    ax, doi, _ = ident(it)
    m = ARXIV_DOI.match(doi or "")
    return (ax or m.group(1), None) if m else (ax, doi)

def title_match_ok(a, b):
    """两条规范化标题相同的记录，能不能只凭标题算同一篇。长标题能。短标题（GENERIC_TITLE 以下，「introduction」这类，
    或非拉丁文标题规范化后只剩「ai」「2025」的）要原始标题的字母数字相同（不分大小写、不看标点，但保留非拉丁字母：
    norm 只留 ASCII），并且 arXiv 号、非 arXiv DOI 不冲突。"""
    if len(norm(a.get("title"))) >= GENERIC_TITLE:
        return True
    raw = lambda x: re.sub(r"[\W_]+", "", (x.get("title") or "").casefold())
    return raw(a) == raw(b) and not any(x and y and x != y for x, y in zip(hard_ids(a), hard_ids(b)))

class LibIndex:
    """全库身份索引：key、arXiv 号、DOI、规范化标题任一相同就算同一篇。
    例外：规范化标题短于 GENERIC_TITLE 个字符（「introduction」「ai」「conclusion」这类通用标题）时按 title_match_ok 判。
    长标题不看编号冲突：真实运行里，长标题挂两个不同 DOI 的
    都是同一篇的不同版本（Underline、zenodo、ResearchGate、预印本），按冲突拆开只会多出重复条目。
    find 返回库里那条的 key。旧目录的 s2: 条目按它的 doi 和标题参与比对。
    已知简化：每个标题只记第一条；短标题和第一条冲突、却和同名的第二条相同的，会当成新论文入库（宁可多一条，不错并）。"""
    def __init__(self, items=()):
        self.maps, self.rec = ({}, {}, {}, {}), {}
        for it in items:
            self.add(it)

    def _vals(self, it):
        return (it.get("key"),) + ident(it)

    def find(self, it):
        for n, (m, v) in enumerate(zip(self.maps, self._vals(it))):
            if v and v in m and (n < 3 or title_match_ok(it, self.rec[m[v]])):
                return m[v]
        return None

    def add(self, it):
        self.rec.setdefault(it["key"], {k: it.get(k) for k in ("key", "doi", "title")})
        for m, v in zip(self.maps, self._vals(it)):
            if v:
                m.setdefault(v, it["key"])

def record(d, path, query, items, dry=None):
    """写入新条目，返回 (返回数, 新增数, 每条对应的库内 key)。入库前对全库做身份去重（LibIndex），同一批里 arXiv 键优先
    （arXiv 版和发表版同批出现时留 arXiv 版）；新条目按输入顺序写。dry 是列表时不写盘，新条目放进 dry。"""
    lib = LibIndex(jl_read(Path(d, "items.jsonl")))
    items = [strip_hidden(it) for it in items]
    keys, new = [None] * len(items), []
    for n in sorted(range(len(items)), key=lambda n: not items[n]["key"].startswith("arxiv:")):
        keys[n] = lib.find(items[n])
        if keys[n] is None:
            keys[n] = items[n]["key"]
            lib.add(items[n])
            new.append((n, {**items[n], "first_path": path, "first_query": query}))
    rows = [it for _, it in sorted(new, key=lambda x: x[0])]
    if dry is None:
        jl_append(Path(d, "items.jsonl"), rows)
    else:
        dry.extend(rows)
    return len(items), len(new), keys

def log_query(d, **row):
    jl_append(Path(d, "queries.jsonl"), [{"ts": int(time.time()), **row}])

def marks_of(d):
    return {m["key"]: m["relevance"] for m in jl_read(Path(d, "marks.jsonl"))}


# ---------- 密钥与网络 ----------
def keychain(service):
    if sys.platform != "darwin":
        return None
    r = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", getpass.getuser(), "-s", service, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None

def first_line(file):
    return (Path(file).read_text().strip().splitlines() or [""])[0].strip() if os.path.isfile(file) else ""

def key_file(service):
    """KEY_DIR 里的 key 文件（只取第一行），没有返回 ""。同机别的用户能读写就拒绝，和 ssh 对私钥的做法一样。"""
    f = os.path.join(KEY_DIR, service)
    if os.path.isfile(f) and os.stat(f).st_mode & 0o077:
        sys.exit(f"{f} 的权限太宽，别的用户也能访问。请用户自己在终端运行 chmod 600 '{f}'，再重跑")
    return first_line(f)

def store_cmd(service):
    """缺 key 时给用户的存 key 命令：运行后才输入 key，不进命令历史。Linux 那条包一层 bash，登录 shell 是 zsh、fish 也能用。"""
    if sys.platform == "darwin":
        return f'security add-generic-password -U -a "$USER" -s {service} -w'
    return (f"bash -c 'umask 077; mkdir -p ~/.config/paper-snowball; read -rsp \"key: \" k; echo; "
            f"printf \"%s\\n\" \"$k\" > ~/.config/paper-snowball/{service}'")

def secret(service, file="", what=""):
    """先查钥匙串，再读 file，最后读 KEY_DIR 里的 key 文件。都没有就退出。"""
    return keychain(service) or first_line(file) or key_file(service) or sys.exit(
        f"没有找到 {service}{what}" + (f"，{file} 也读不到" if file else "") + "。请用户自己在终端运行下面的命令存进去，再重跑：\n"
        + store_cmd(service))

class NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随重定向：urllib 跟随时会把 x-api-key 头原样带到新主机。重定向一律当请求失败。"""
    def redirect_request(self, *args, **kwargs):
        return None

OPENER = urllib.request.build_opener(NoRedirect)

def redact(text, secrets):
    """先脱敏再截断；JSON 转义后的写法也一并替换。"""
    for s in secrets:
        if s:
            text = text.replace(s, "***").replace(json.dumps(s)[1:-1], "***")
    return text

def get_json(url, headers=None, secrets=(), data=None):
    """data 不为空时发 JSON POST。出错直接退出，报错里的密钥脱敏。"""
    body = json.dumps(data).encode() if data is not None else None
    hdr = {"User-Agent": "lit-expand/1", **({"Content-Type": "application/json"} if body else {}), **(headers or {})}
    try:
        with OPENER.open(urllib.request.Request(url, data=body, headers=hdr), timeout=60) as r:
            return json.load(r)
    except Exception as e:
        try:  # 错误响应体也可能读不出来（连接被重置），那就只报状态码
            txt = e.read().decode(errors="replace") if isinstance(e, urllib.error.HTTPError) else repr(e)
        except Exception:
            txt = ""
        try:  # JSON 响应体先解析再写回：等价的各种转义写法都归一成同一种，redact 才认得全
            txt = json.dumps(json.loads(txt))
        except ValueError:
            pass
        raise SystemExit(redact(f"{getattr(e, 'code', 'ERR')} {url.split('?')[0]}: {txt}", secrets)[:400])

def net_why(e):
    """网络错误只报异常类型和按 errno 查到的标准系统文本（如 No route to host）：不用异常自带的 strerror，
    免得带出 URL、查询串。"""
    r = getattr(e, "reason", e)
    r = r if isinstance(r, BaseException) else e
    return type(r).__name__ + (f" {os.strerror(r.errno)}" if isinstance(r, OSError) and isinstance(r.errno, int) else "")


# ---------- OpenAlex ----------
_sleep = time.sleep  # 限速睡眠走这个名字：自检替换它，不真睡
_oa_state = {"key": None, "t_any": 0.0, "t_sem": 0.0}

class OAError(Exception):
    """OpenAlex 请求失败。daily=True 表示当日额度用完；transient=True 表示其他 429，oa_get 会先有限次重试。
    wait 是服务器要求等的秒数（没给是 None）。消息里没有 key 和查询串。"""
    def __init__(self, msg, daily=False, transient=False, wait=None):
        super().__init__(msg)
        self.daily, self.transient, self.wait = daily, transient, wait

# 不是每日额度的 429 至少等这么多秒再重试，Retry-After 更长就按它等，用完再抛。
# 起因：一次 expand 在当日额度还剩很多时撞了 4 次，隔几秒再请求就过；
# 语义检索负载高时对免费用户限量放行，回包没有 reason、Retry-After 约 40 秒，只重试 3 次等不过去
OA_RETRY_WAITS = (3, 10, 30, 60, 60)
OA_MAX_WAIT = 300  # Retry-After 超过它就不等，落盘退出并报什么时候能重跑
OA_KNOWN_429 = ("semantic_search", "first_dollar", "requests_per_second")  # 实测见过的（前两个）和官方文档列的 429 reason，报错里原样留着便于排查

def oa_get(url, kind="list"):
    """GET OpenAlex，返回解析后的 JSON；404 返回 None。不是每日额度的 429 按 OA_RETRY_WAITS 和 Retry-After 里较长的等，
    每次在 stderr 打一行；当日额度用完、Retry-After 超过 OA_MAX_WAIT、别的状态码、网络错误、响应不是 JSON 都不重试，直接抛 OAError。"""
    for n, w in enumerate(OA_RETRY_WAITS + (None,)):
        try:
            return _oa_get_once(url, kind)
        except OAError as e:
            if not e.transient or w is None or (e.wait or 0) > OA_MAX_WAIT:
                raise
            w = max(w, math.ceil(e.wait or 0) + 1)
            print(f"{e}：偶发超限，第 {n + 1}/{len(OA_RETRY_WAITS)} 次重试，等 {w} 秒", file=sys.stderr, flush=True)
            _sleep(w)

def oa_key():
    """OpenAlex key。没有就退出：匿名额度每天只有 0.1 美元、整个 IP 共用。"""
    if not _oa_state["key"]:
        _oa_state["key"] = secret(OA_SERVICE, what="（OpenAlex key，每天 1 美元免费额度）")
    return _oa_state["key"]

def _reason(o):
    """429 响应体里的 reason 字段（OpenAlex 文档：429 的 reason 说明撞的是哪种限额）；找不到返回 ""。"""
    if not isinstance(o, dict):
        return ""
    if isinstance(o.get("reason"), str):
        return o["reason"]
    return next((r for r in map(_reason, o.values()) if r), "")

def _secs(v):
    """Retry-After、X-RateLimit-Reset 的秒数；不是非负数字（没给、HTTP 日期）返回 None。"""
    return float(v) if re.fullmatch(r"[0-9]{1,7}(\.[0-9]+)?", v or "") else None

def oa_when(e):
    """OAError → 什么时候能重跑。每个账号的重置时刻不同（2026-12-16 起不再是 UTC 零点），只信响应头。"""
    if e.wait is None:
        return "等额度重置（响应里没给时刻；每个账号不同，在 openalex.org/settings/usage 查）"
    return f"本地 {dt.datetime.fromtimestamp(time.time() + e.wait + 60):%m-%d %H:%M}"

def _oa_get_once(url, kind="list"):
    """GET OpenAlex 一次，返回解析后的 JSON；404 返回 None。其他失败一律抛 OAError：429 且 reason 是每日额度时
    daily=True，其余 429 transient=True（由 oa_get 重试）；别的状态码、网络错误、响应不是 JSON 两者都是 False。
    kind="semantic" 时和上一次语义检索至少隔 OA_SEM_GAP 秒；任意两次请求至少隔 OA_GAP 秒。
    key 只放在 Authorization 头里；报错只带 URL 的路径部分（查询串里有种子标题和摘要），key 一律脱敏。"""
    key = oa_key()
    wait = max(_oa_state["t_any"] + OA_GAP, _oa_state["t_sem"] + OA_SEM_GAP if kind == "semantic" else 0) - time.time()
    if wait > 0:
        _sleep(wait)
    _oa_state["t_any"] = time.time()
    if kind == "semantic":
        _oa_state["t_sem"] = _oa_state["t_any"]
    path = urllib.parse.urlsplit(url).path  # 报错只用状态码、路径和固定文字：查询串（种子标题和摘要）、响应原文都不进
    req = urllib.request.Request(url, headers={"User-Agent": "lit-expand/2", "Authorization": f"Bearer {key}"})
    try:
        with OPENER.open(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        if e.code == 429:
            try:
                why = _reason(json.loads(e.read().decode(errors="replace")))
            except Exception:
                why = ""
            daily = "budget" in why.lower()
            wait = _secs(e.headers.get("Retry-After"))
            if daily and wait is None:
                wait = _secs(e.headers.get("X-RateLimit-Reset"))
            # 报错只用固定标签：reason 原文可能回显查询值或 key；原文只用来判当日额度
            tag = "当日额度" if daily else why if why in OA_KNOWN_429 else "其他" if why else \
                "没给，多半是语义检索负载高、对免费用户限量放行" if kind == "semantic" and (wait or 0) <= OA_MAX_WAIT else "响应里没有"
            raise OAError(redact(f"OpenAlex 429（reason: {tag}）{path}", (key,))[:300],
                          daily=daily, transient=not daily, wait=wait) from None
        raise OAError(redact(f"OpenAlex {e.code} {path}", (key,))[:300]) from None  # 响应体不进报错：可能回显查询值
    except (OSError, http.client.HTTPException, ValueError) as e:  # 断网、超时、连接重置、读到一半断开、响应不是 JSON
        raise OAError(redact(f"OpenAlex 请求失败 {net_why(e)} {path}", (key,))[:300]) from None

def tq(title):
    """标题 → title.search 的检索词：标点换成空格（冒号、逗号会被当成过滤语法）。"""
    return urllib.parse.quote(" ".join(re.sub(r"[^\w]+", " ", title).split()))

def oa_abstract(inv):
    """abstract_inverted_index（词 → 位置）还原成摘要原文。"""
    if not isinstance(inv, dict):
        return ""
    return " ".join(w for _, w in sorted((p, w) for w, ps in inv.items() if isinstance(ps, list)
                                         for p in ps if isinstance(p, int)))

def wid(x):
    """OpenAlex 记录或链接 → W 号。"""
    return str((x.get("id") if isinstance(x, dict) else x) or "").rsplit("/", 1)[-1]

def oa_item(w):
    """OpenAlex 记录 → 条目。DOI 是 10.48550 的、或任一 location 是
    arXiv 页面的归 arxiv:，否则 doi:，再否则 oa:。select 里没带 cited_by_count 时 citations 是 None（= 缺元数据）。"""
    doi = str(w.get("doi") or "").removeprefix("https://doi.org/") or None
    doi = doi if doi and re.fullmatch(r"10\.\d{4,9}/" + NO_SPACE, doi) else None
    ax = m.group(1) if doi and (m := ARXIV_DOI.fullmatch(doi)) else None
    for loc in w.get("locations") or []:
        ax = ax or (arxiv_id(loc.get("landing_page_url") or "") if isinstance(loc, dict) else None)
    oid = wid(w)
    if ax:
        key, url, src = f"arxiv:{ax}", f"https://arxiv.org/abs/{ax}", "arxiv"
    elif doi:
        key, url, src = f"doi:{doi}", f"https://doi.org/{doi}", "paper"
    else:
        key, url, src = f"oa:{oid}", f"https://openalex.org/{oid}", "paper"
    pl = w.get("primary_location") if isinstance(w.get("primary_location"), dict) else {}
    so = pl.get("source") if isinstance(pl.get("source"), dict) else {}
    pdf = pl.get("pdf_url")
    return {"key": key, "source": src, "url": url, "title": w.get("display_name") or "",
            "created": str(w.get("publication_year") or ""), "venue": so.get("display_name"),
            "citations": w.get("cited_by_count"), "text": oa_abstract(w.get("abstract_inverted_index"))[:5000],
            "doi": doi, "pdf": pdf if isinstance(pdf, str) and re.fullmatch(r"https?://" + NO_SPACE, pdf) else None,
            "oa_id": oid}

def ident_row(it):
    """写进 paper_links.jsonl 的身份（排序特征按它和 items.jsonl、耦合候选比对）。"""
    return strip_hidden({k: it.get(k) for k in ("key", "doi", "title", "oa_id")})

def oa_lookup(reqs, out):
    """按 W 号（kind="wid"）或 DOI（kind="doi"，小写）取完整元数据，结果写进 out[(kind, 值)]：找到是记录，确实没有是 None。
    先列表过滤每 100 个一批；列表没返回的逐个查单篇（新记录列表查不到、单篇查得到）。
    请求失败时抛 OAError，已取到的留在 out 里，调用方据此落盘；不在 out 里的就是没查完的。"""
    for kind, filt in (("wid", "openalex"), ("doi", "doi")):
        vals = sorted({v for k, v in reqs if k == kind and (k, v) not in out})
        lst = [v for v in vals if not re.search(r"[\s,|]", v)]  # 带逗号、竖线的 DOI 会搅乱过滤语法：只走单篇
        for lo in range(0, len(lst), 100):
            part = lst[lo:lo + 100]
            r = oa_get(f"{OA}/works?filter={filt}:{'|'.join(urllib.parse.quote(v, safe='/') for v in part)}"
                       f"&per-page=100&select={OA_SEL_FULL}") or {}
            for w in r.get("results") or []:
                v = wid(w) if kind == "wid" else str(w.get("doi") or "").lower().removeprefix("https://doi.org/")
                if v in part:
                    out.setdefault((kind, v), w)
        for v in vals:
            if (kind, v) not in out:
                out[(kind, v)] = oa_get(f"{OA}/works/{v if kind == 'wid' else 'doi:' + urllib.parse.quote(v, safe='/')}"
                                        f"?select={OA_SEL_FULL}", "single")

def oa_resolve(wids):
    """W 号 → 条目：列表过滤 filter=openalex: 每 100 个一批，列表没返回的逐个查单篇。"""
    out, wids = {}, sorted({x for x in wids if re.fullmatch(r"W\d+", x)})
    for lo in range(0, len(wids), 100):
        r = oa_get(f"{OA}/works?filter=openalex:{'|'.join(wids[lo:lo + 100])}&per-page=100&select={OA_SEL}") or {}
        for w in r.get("results") or []:
            out[wid(w)] = oa_item(w)
    for x in wids:
        if x not in out and (w := oa_get(f"{OA}/works/{x}?select={OA_SEL}", "single")):
            out[x] = oa_item(w)
    return out

def works_list(filt, cap, extra=""):
    """列表请求按 cursor 翻页，最多 cap 条。返回 (记录, 总条数 meta.count)。"""
    out, cur, total = [], "*", None
    while cur and len(out) < cap:
        r = oa_get(f"{OA}/works?filter={filt}&per-page=100&cursor={urllib.parse.quote(cur)}&select={OA_SEL}{extra}") or {}
        meta = r.get("meta") or {}
        total = meta.get("count") if total is None else total
        out += r.get("results") or []
        cur = meta.get("next_cursor") if r.get("results") else None
    return out[:cap], total

META_FIELDS = ("title", "created", "venue", "citations", "text", "pdf", "oa_id")

def merge_meta(it, m):
    """OpenAlex 元数据（oa_item 的结果）并进已有条目：空值不覆盖；key 和来源字段不动；DOI 只在条目没有时补
    （旧条目的 DOI 可能是发表版的，换成 arXiv DOI 会让身份去重对不上）。"""
    out = {**it, **{k: m[k] for k in META_FIELDS if m.get(k) not in (None, "")}}
    if not it.get("doi") and m.get("doi"):
        out["doi"] = m["doi"]
    return out

def oa_route(it):
    """条目 → 怎么在 OpenAlex 查它：有 W 号按 W 号；arXiv 条目按 arXiv DOI；否则按条目的 DOI；web: 这类没编号的返回 None。"""
    if re.fullmatch(r"W\d+", str(it.get("oa_id") or "")):
        return ("wid", it["oa_id"])
    k = it.get("key") or ""
    if k.startswith("arxiv:") and ARXIV_NEW.fullmatch(k[6:]):
        return ("doi", f"10.48550/arxiv.{k[6:]}")
    doi = it.get("doi")
    return ("doi", doi.lower()) if isinstance(doi, str) and re.fullmatch(r"10\.\d{4,9}/" + NO_SPACE, doi) else None

def fill_meta(d):
    """补 OpenAlex 元数据和文本。要补的：没有 OpenAlex 元数据的（种子、Exa 条目、旧目录的 S2 条目，
    库内也一律换成 OpenAlex 文本），和 citations 为空的（expand 取数时没带摘要和引用数的候选、seed 时还没收录的）。
    取到的合并后整份重写 items.jsonl；中途请求失败也先把已取到的写进去，再把 OAError 抛给调用方。返回 (要补的篇数, 补上的篇数)。"""
    p = Path(d, "items.jsonl")
    need = {i["key"]: r for i in jl_read(p) if (not i.get("oa_id") or i.get("citations") is None) and (r := oa_route(i))}
    got, found = {}, {}
    try:
        oa_lookup(list(need.values()), got)
    finally:
        found = {k: strip_hidden(oa_item(got[r])) for k, r in need.items() if got.get(r)}
        patch_items(d, {k: (lambda i, m=m: merge_meta(i, m)) for k, m in found.items()})
    return len(need), len(found)

def patch_items(d, fns):
    """按 key 改 items.jsonl 里的条目（fns：key → 条目 → 新条目），整份重写。"""
    import fcntl
    if not fns:
        return
    p = Path(d, "items.jsonl")
    with open(Path(d, ".exa.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # 和 cmd_exa 入库互斥：重读到替换之间追加进来的条目不会被覆盖掉
        tmp = Path(d, "items.jsonl.tmp")
        tmp.write_text("".join(json.dumps(fns[i["key"]](i) if i["key"] in fns else i, ensure_ascii=False) + "\n"
                               for i in jl_read(p)))
        os.replace(tmp, p)  # 先写临时文件再替换：中途出错或被杀，items.jsonl 还是旧的完整版本

ARXIV_API = "https://export.arxiv.org/api/query"
CROSSREF = "https://api.crossref.org/works/"
DOI_RE = re.compile(r"10\.\d{4,9}/\S+")

def get_text(url):
    """GET，返回响应正文；404 返回 None。别的状态码和网络错误抛 OAError（消息只有状态码或错误类型和路径）。"""
    try:
        with OPENER.open(urllib.request.Request(url, headers={"User-Agent": "lit-expand/1"}), timeout=60) as r:
            return r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise OAError(f"{e.code} {url.split('?')[0]}")
    except Exception as e:
        raise OAError(f"网络错误 {net_why(e)} {url.split('?')[0]}")

class ItemSkip(Exception):
    """这一篇这次没查成，跳过它、接着查后面的。不记 abs_tried：整站跳转（代理登录页、站点迁移）时也会走到这里，下次再查。"""

def get_item_text(url):
    """逐篇查时用的 get_text：多半只和这一篇有关的状态码（重定向、400、410 等）抛 ItemSkip；
    限流、服务端错误、403、网络错误照样抛 OAError，中断这一轮。"""
    try:
        return get_text(url)
    except OAError as e:
        if re.match(r"(3\d\d|400|406|410|451) ", str(e)):
            raise ItemSkip(str(e))
        raise

def arxiv_entries(body):
    """arXiv API 的 Atom 响应 → {编号: 摘要}（编号去掉版本号）。summary 只是作者名的记成空串（真实出现过）：返回了这篇、但没有摘要。"""
    import xml.etree.ElementTree as ET
    A = "{http://www.w3.org/2005/Atom}"
    out = {}
    for e in ET.fromstring(body).iter(A + "entry"):
        m = re.search(r"abs/(\d{4}\.\d{4,5})", e.findtext(A + "id") or "")
        s = clean(e.findtext(A + "summary"))
        if m:
            out[m.group(1)] = "" if alnum(s) == alnum("".join(a.findtext(A + "name") or "" for a in e.iter(A + "author"))) else s
    return out

def crossref_text(body):
    """Crossref /works/<doi> 的 JSON → 摘要纯文本（去掉 JATS 标签和开头的 Abstract 字样）；没有摘要返回空串。
    响应不是 JSON（代理页、登录页）抛 OAError，不当「没有摘要」记下。"""
    try:
        a = (json.loads(body).get("message") or {}).get("abstract")
    except (ValueError, AttributeError):
        raise OAError("Crossref 返回的不是 JSON")
    a = clean(html.unescape(re.sub(r"<[^>]+>", " ", a))) if isinstance(a, str) else ""
    return re.sub(r"^abstract\b\W*", "", a, flags=re.I)

PMLR_PAGE = re.compile(r"/(v\d+)/([\w-]+)(?:\.html|/\2\.pdf)?")  # 不带扩展名的论文页也有（如 v3/sample25c）

def pmlr_url(it):
    """PMLR 论文页或 PDF 链接 → 论文页（摘要在 <div id="abstract"> 里）；别的链接返回 None。"""
    u = urllib.parse.urlparse(str(it.get("url") or ""))
    m = PMLR_PAGE.fullmatch(u.path) if host(it.get("url") or "") == "proceedings.mlr.press" else None
    return f"https://proceedings.mlr.press/{m.group(1)}/{m.group(2)}.html" if m else None

def pmlr_text(body):
    m = re.search(r'<div[^>]*\bid="abstract"[^>]*>(.*?)</div>', body or "", re.S)
    return clean(html.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))) if m else ""

def exa_text(it):
    """text 里放的是不是 Exa 摘录（或 OpenAlex 给的作者名一类短文本），而不是摘要。旧版本建的目录里，Exa 条目把
    highlights 写进了 text：没合并过元数据的（citations 为空：web: 条目、OpenAlex 还没收录的 arXiv 条目），text 只可能来自 Exa；
    合并过的，OpenAlex 有摘要就换掉了，剩下 ≤300 字符的多是 Exa 摘录或作者名。lx abstracts 补的（有 text_src）不算。
    只认 first_path == "exa"：lx exa --path 自定路径的条目不认（真实目录都没用过；用到时改成按 base_keys 的 Exa 路径判）。"""
    t = clean(it.get("text"))
    return bool(t) and it.get("first_path") == "exa" and not it.get("text_src") and (it.get("citations") is None or len(t) <= 300)

def text_fp(text):
    """text 的指纹：只留字母数字后的 sha1 前 12 位。notabs 标记存它，text 换了标记就失效。"""
    return hashlib.sha1(alnum(clean(text)).encode()).hexdigest()[:12]

def notabs_now(it):
    """打分者报过「text 里没有这篇的摘要」，并且 text 还是报的那一段。"""
    return bool(it.get("notabs")) and it["notabs"] == text_fp(it.get("text"))

def abstract_of(it):
    """当摘要读的 text。不算摘要的：Exa 摘录（exa_text）；没有字母数字的（只有标点，tail 门对它失效）；
    打分者报了 notabs 的（notabs_now：作者名单、图注、只有标题这类，形态各不相同，由读它的人报，脚本不按形态猜）。
    打分、列清单、入库校验、补摘要、排序分流都按它判有没有摘要。"""
    t = clean(it.get("text"))
    return "" if exa_text(it) or not alnum(t) or notabs_now(it) else t

def cmd_abstracts(a):
    """给没有摘要的条目补摘要：arXiv 条目查 arXiv API（每次 50 个，间隔 3 秒），其余有 DOI 的查 Crossref（间隔 1 秒）。
    补到的写进 text，text_src 记来源；查过没补到的记 abs_tried，下次不再查。中途失败先落盘已查完的，再非 0 退出。
    PMLR 论文页的 <div id="abstract"> 也查（间隔 1 秒）。text 里是 Exa 摘录的（exa_text）也当没摘要补：补到的覆盖 text；
    补不到的留在 text 里，各处照样按 abstract_of 当没摘要（不清空：合并过的 ≤300 字符文本也可能是真摘要，清掉就丢了）。
    为什么：OpenAlex 常不给摘要，打分子代理只能看标题，容易全给低分，也没人复核。
    Exa 摘录（约 250 字符的片段，或截在句中的网页块）占着 text 时，补摘要跳过它、tail 门照过，子代理只读了片段。"""
    todo = [i for i in jl_read(Path(a.dir, "items.jsonl")) if not abstract_of(i) and not i.get("abs_tried")]
    ax = [i["key"][6:] for i in todo if i["key"].startswith("arxiv:") and ARXIV_NEW.fullmatch(i["key"][6:])]
    dois = [i for i in todo if not i["key"].startswith("arxiv:") and DOI_RE.fullmatch(str(i.get("doi") or ""))]
    pmlr = [i for i in todo if not i["key"].startswith("arxiv:") and i not in dois and pmlr_url(i)]
    got, tried, err, skipped = {}, set(), None, 0
    try:
        for n in range(0, len(ax), 50):
            _sleep(3) if n else None
            chunk = ax[n:n + 50]
            found = arxiv_entries(get_text(f"{ARXIV_API}?id_list={','.join(chunk)}&max_results={len(chunk)}") or "<feed/>")
            if not found:  # 一整批一篇都没回：多半是接口出了问题，不当「查过没有」记下；
                err = OAError("arXiv API 有一批一条都没返回")  # 跳过这批，Crossref 照查，最后再非 0 退出
                continue
            got.update({"arxiv:" + x: (found[x], "arxiv") for x in chunk if found.get(x)})
            tried.update("arxiv:" + x for x in chunk)
        for n, i in enumerate(dois):
            _sleep(1) if n else None
            try:
                t = crossref_text(get_item_text(CROSSREF + urllib.parse.quote(i["doi"], safe="/")) or "{}")
            except ItemSkip:
                skipped += 1
                continue
            if t:
                got[i["key"]] = (t, "crossref")
            tried.add(i["key"])
        for n, i in enumerate(pmlr):
            _sleep(1) if n or dois else None
            try:
                t = pmlr_text(get_item_text(pmlr_url(i)) or "")
            except ItemSkip:
                skipped += 1
                continue
            if t:
                got[i["key"]] = (t, "pmlr")
            tried.add(i["key"])
    except (OAError, SyntaxError) as e:  # SyntaxError：ElementTree 的 ParseError 是它的子类
        err = e  # 这次的错误比 arXiv 空批更要紧：先报它
    finally:
        today, n_marks = dt.date.today().isoformat(), len(jl_read(Path(a.dir, "marks.jsonl")))
        patch_items(a.dir, {k: (lambda i, k=k: {**i, "text": strip_hidden(got[k][0]), "text_src": got[k][1], "fill_mark_n": n_marks,
                                                  **({"notabs": "refilled"} if i.get("notabs") else {})}  # 补回同一段也让标记失效
                                if k in got else {**i, "abs_tried": today}) for k in tried})
    print(json.dumps({"to_ask": len(todo), "arxiv_asked": len(ax), "crossref_asked": len(dois), "pmlr_asked": len(pmlr),
                      "filled": len(got), "still_empty": len(todo) - len(got), "not_asked": len(todo) - len(ax) - len(dois) - len(pmlr), "item_errors": skipped},
                     ensure_ascii=False))
    if skipped:
        print(f"{skipped} 篇这次没查成（网站返回跳转或 4xx），没有记成查过，下次 lx abstracts 会再查", file=sys.stderr)
    if err:
        sys.exit(f"补摘要中途失败（{err}）：已查完的已写入，再跑同一条 lx abstracts 接着补")

def write_json(p, obj):
    write_text_atomic(p, json.dumps(obj, ensure_ascii=False))

def write_text_atomic(p, text):
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, p)


# ---------- 论文编号 ----------
def host(url):
    return (urllib.parse.urlparse(url).hostname or "").removeprefix("www.")

def arxiv_id(url):
    """只认真实主机名是 arXiv 或已知镜像、路径整段是论文页的链接（evil.com/arxiv.org/abs/… 这类不算）。"""
    u = urllib.parse.urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or host(url) not in ARXIV_HOSTS:
        return None
    m = ARXIV_PATH.fullmatch(u.path)
    return (m.group(1) or m.group(2)) if m else None

def parse_seed(tok):
    """arXiv 编号或链接、DOI、OpenAlex W 号 → (类型, 值)，类型是 arxiv / doi / oa；认不出返回 None。
    S2 paperId 不再收。标题由 cmd_seed 另认（只认命令行参数，不认文件行）。"""
    t = tok.strip()
    if m := re.fullmatch(r"(?:arxiv:)?(\d{4}\.\d{4,5})(?:v\d+)?", t, re.I):
        return ("arxiv", m.group(1))
    if m := re.fullmatch(r"(?:oa:|https?://(?:api\.)?openalex\.org/(?:works/)?)?(W\d+)", t, re.I):
        return ("oa", m.group(1).upper())
    if ax := arxiv_id(t):
        return ("arxiv", ax)
    if m := re.fullmatch(r"(?:https?://(?:dx\.)?doi\.org/|doi:)?(10\.\d{4,9}/\S+)", t, re.I):
        if a := re.fullmatch(r"10\.48550/arxiv\.(\d{4}\.\d{4,5})(?:v\d+)?", m.group(1), re.I):
            return ("arxiv", a.group(1))
        return ("doi", m.group(1))
    return None

def year_of(item):
    m = re.match(r"(\d{4})", str(item.get("created") or ""))
    return int(m.group(1)) if m else None

def clean(s):
    return " ".join(str(s or "").split())


# ---------- Exa：按一句描述找种子论文（花钱，记账） ----------
def exa_papers(results):
    """把 Exa 结果分成：arXiv 论文（同一篇的镜像合并）、其他论文站点上的论文（web:），以及丢掉的条数。
    博客、仓库、视频、推文都丢掉。"""
    ax, web, dropped = {}, [], 0
    for r in results:
        url = r["url"].strip() if isinstance(r, dict) and isinstance(r.get("url"), str) else ""
        # 链接中间带空白或控制字符的直接丢：写进交接清单时会多出一行
        if re.search(r"[\s\x00-\x1f\x7f]", url) or urllib.parse.urlparse(url).scheme not in ("http", "https") \
                or not host(url):
            dropped += 1
            continue
        hl = r.get("highlights") if isinstance(r.get("highlights"), list) else []
        base = {"title": clean(r.get("title")), "author": r.get("author"), "created": r.get("publishedDate"),
                "text": "", "hl": " … ".join(str(x) for x in hl)[:2000]}  # 摘录不是摘要：不进 text（见 exa_text）
        h = host(url)
        if i := arxiv_id(url):
            ax.setdefault(i, {"key": f"arxiv:{i}", "source": "arxiv", "url": f"https://arxiv.org/abs/{i}", **base})
        elif any(h == p or h.endswith("." + p) for p in PAPER_HOSTS):
            web.append({"key": "web:" + url.split("#")[0].rstrip("/"), "source": "web", "url": url, **base})
        else:
            dropped += 1
    return list(ax.values()), web, dropped

def cmd_exa(a):
    import fcntl
    budget(a.dir)
    if not 1 <= a.num <= 25:
        sys.exit("--num 只能是 1–25（实测 25 条一次约 $0.022；更多条数的价格没核实）")
    lock = open(Path(a.dir, ".exa.lock"), "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:  # 锁一直持有到入库、记日志完成：同一目录两个进程同时跑，既不会超额，也不会重复入库
        cap, used = check_cap(a.dir), ledger_spent(a.dir, "exa_ledger.jsonl", unit=1)
        if used >= cap:
            sys.exit(f"Exa 调用次数已到预算上限（{used}/{cap}）。要继续先和用户确认，再改 budget.json")
        key = secret(EXA_SERVICE, EXA_KEY_FILE)
        oa_key()  # 没有 OpenAlex key 就在花 Exa 之前退出：补元数据时才退出，这次 Exa 的结果就丢了
        body = {"query": a.query, "type": "auto", "contents": {"highlights": True}}
        if a.num:
            body["numResults"] = a.num
        if a.since:
            body["startPublishedDate"] = f"{a.since}T00:00:00.000Z"
        call = new_page_id(a.dir, "exa_ledger.jsonl")
        # 先预留再请求：失败或进程被杀也算一次（限流、计费都按请求次数）
        ledger_write(a.dir, {"page": call, "reserved": 1})
        d = get_json("https://api.exa.ai/search", {"x-api-key": key}, (key,), data=body)  # HTTP 出错直接退出，不入库
        # 200 里也可能是错误对象：只要带 error 字段（值不是 null）、results 不是列表、或有结果的 url 不是字符串，
        # 一律当失败，预留保持未结算（照算一次）
        results = d.get("results") if isinstance(d, dict) else None
        if (not isinstance(results, list) or ("error" in d and d["error"] is not None)
                or not all(isinstance(r, dict) and isinstance(r.get("url"), str) for r in results)):
            msg = json.dumps(d, ensure_ascii=False) if isinstance(d, (dict, list)) else repr(d)
            sys.exit(f"Exa 返回的不是正常结果，未入库：{redact(msg, (key,))[:300]}")
        ledger_write(a.dir, {"page": call, "actual": 1})
        papers, web, dropped = exa_papers(results)
        if papers:  # 用 OpenAlex 补摘要、年份、引用数；还没收录的新论文保留 Exa 的标题，text 留空（citations 为空，expand 开头再补；lx abstracts 补摘要）
            got, ad = {}, lambda p: ("doi", f"10.48550/arxiv.{p['key'][6:]}")
            try:
                oa_lookup([ad(p) for p in papers], got)
            except OAError as e:  # Exa 这次已经花了：结果照样入库，元数据留给 expand 开头补
                print(f"这批论文没补全 OpenAlex 元数据（{e}）：下次 lx expand 开头会补"
                      + (f"；当日额度已用完，{oa_when(e)}之后再跑 expand" if e.daily else ""), file=sys.stderr)
            papers = [merge_meta(p, strip_hidden(oa_item(got[ad(p)]))) if got.get(ad(p)) else p for p in papers]
        cost = (d.get("costDollars") or {}).get("total")
        ret, new, _ = record(a.dir, a.path, a.query, papers + web)
        log_query(a.dir, source="exa", path=a.path, query=a.query, returned=ret, new=new, exa_cost_usd=cost,
                  results=len(results), non_paper_dropped=dropped)
        spent_now = ledger_spent(a.dir, "exa_ledger.jsonl")
    finally:
        lock.close()
    print(json.dumps({"results": len(results), "papers": ret, "new": new, "non_paper_dropped": dropped,
                      "exa_calls_total": spent_now, "cost_usd": cost}, ensure_ascii=False))


# ---------- 种子：用户给的论文 ----------
def seed_tokens(ids, file):
    """返回 [(编号, 标签)]。认不出时只报标签：命令行参数报原文；文件里的行只报行号，不回显文件内容。"""
    toks = [(t, t) for t in ids or []]
    if file:
        for n, line in enumerate(Path(file).read_text().splitlines(), 1):
            s = line.strip()
            if s and not s.startswith("#"):
                toks.append((s.split()[0], f"{Path(file).name}:{n}"))
    return toks

def oa_title_hits(title):
    """标题 → OpenAlex 里规范化标题完全相同的记录（title.search 前 10 条）；没有就是空列表，不猜。"""
    if not norm(title):
        return []
    r = oa_get(f"{OA}/works?filter=title.search:{tq(title)}&per-page=10&select={OA_SEL_FULL}") or {}
    return [w for w in r.get("results") or [] if norm(w.get("display_name")) == norm(title)]

def cmd_seed(a):
    """种子入库：arXiv 编号、DOI、OpenAlex W 号按编号查 OpenAlex；命令行里含空白、又不是编号的参数当标题查
    （规范化标题完全相同才收）。OpenAlex 没收录的 arXiv 论文先按编号入库（expand 开头再补元数据），DOI、W 号、标题查不到的报出来。
    请求中途失败：已取到的照常写入，没查完的列在 retry_needed，非 0 退出；重跑同一条命令补齐，不重复入库。"""
    budget(a.dir)
    toks, bad = [], []
    for t, label in seed_tokens(a.ids, a.file):
        p = parse_seed(t)
        if p:
            toks.append(p)
        elif label == t and re.search(r"\S\s+\S", t.strip()):  # 只认命令行参数：文件里认不出的行不发给 OpenAlex
            toks.append(("title", " ".join(t.split())))
        else:
            bad.append(label)
    toks = list(dict.fromkeys(toks))
    if not toks:
        sys.exit(f"没有认得出的种子（只认新式 arXiv 编号或链接、DOI、OpenAlex W 号，或命令行里带引号的完整标题）：{bad[:20]}")
    req = {p: ("wid", p[1]) if p[0] == "oa" else ("doi", f"10.48550/arxiv.{p[1]}" if p[0] == "arxiv" else p[1].lower())
           for p in toks if p[0] != "title"}
    got, hits, err = {}, {}, None
    try:
        oa_lookup(list(req.values()), got)
        for p in toks:
            if p[0] == "title":
                hits[p] = oa_title_hits(p[1])
    except OAError as e:
        err = e
    items, missing, title_nf, title_amb, retry = [], [], [], [], []
    for p in toks:
        lab = p[1] if p[0] == "title" else f"{p[0]}:{p[1]}"
        if p[0] == "title":
            if p not in hits:
                retry.append(lab)
            elif hits[p]:  # 同名的 arXiv 版和发表版都在时，入库按身份去重、留 arXiv 版
                same, lib = [oa_item(w) for w in hits[p]], LibIndex()
                for it in same:
                    if lib.find(it) is None:
                        lib.add(it)
                if len(lib.rec) > 1:  # 通用短标题下有几篇不同的论文：不猜是哪篇
                    title_amb.append(lab)
                else:
                    items += same
            else:
                title_nf.append(lab)
        elif req[p] not in got:
            retry.append(lab)
        elif got[req[p]]:
            items.append(oa_item(got[req[p]]))
        else:
            missing.append(lab)
            if p[0] == "arxiv":  # OpenAlex 还没收录（太新）：先按编号入库，expand 开头再补
                items.append({"key": "arxiv:" + p[1], "source": "arxiv", "url": f"https://arxiv.org/abs/{p[1]}",
                              "title": "", "created": "", "text": "", "citations": None})
    if err and not items:  # 一篇都没取到：不写，免得留下没有标题和年份的种子；待续跑的照样报出来
        print(json.dumps({"seeds": 0, "new": 0, "not_in_oa": missing, "title_not_found": title_nf,
                          "title_ambiguous": title_amb, "unrecognized": bad, "retry_needed": retry}, ensure_ascii=False))
        raise err
    q = "seed:" + ",".join(f"{p[0]}:{p[1]}" for p in toks)[:300]
    ret, new, keys = record(a.dir, "seed", q, items)
    log_query(a.dir, source="seed", path="seed", query=q, returned=ret, new=new)
    marked, path = marks_of(a.dir), {i["key"]: i.get("first_path") for i in jl_read(Path(a.dir, "items.jsonl"))}
    # 早就在库里、这次不会当种子扩的：已打了 3 分以下的（保留原分），或是 expand 自己找来的（只扩一层）。报出来，不悄悄跳过
    unused = [k for k in dict.fromkeys(keys) if marked.get(k, 3) < 3 or path.get(k) in DERIVED]
    if not a.no_mark:  # 用户给的种子按定义就是主题核心；已在库里（含同一篇的另一个版本）的标在库里那条上
        jl_append(Path(a.dir, "marks.jsonl"), [{"key": k, "relevance": 3, "note": "种子"}
                                               for k in dict.fromkeys(keys) if k not in marked])
    print(json.dumps({"seeds": len(set(keys)), "new": new, "not_in_oa": missing, "title_not_found": title_nf,
                      "title_ambiguous": title_amb, "not_used_as_seed": unused, "unrecognized": bad, "retry_needed": retry}, ensure_ascii=False))
    if err:
        print(f"这几篇这次没查完，没写入（共 {len(retry)} 篇，见 retry_needed）；已写入的不会重复记账", file=sys.stderr)
        raise err


# ---------- 扩一层（OpenAlex）：版本、被引、共同参考文献、related_works、语义检索、书目耦合 ----------
def co_cited(ref_lists, min_co):
    """参考文献只留被至少 min_co 篇种子论文共同引用的（种子不足 min_co 篇时全留）。返回 {key: 引用它的种子数}。"""
    cnt = {}
    for refs in ref_lists:
        for k in set(refs):
            cnt[k] = cnt.get(k, 0) + 1
    need = min(min_co, len(ref_lists)) if ref_lists else 1
    return {k: n for k, n in cnt.items() if n >= need}

def seed_candidates(items, marks, min_rel, allow_derived):
    """相关度 ≥min_rel 的条目；只扩一层：expand 自己找来的论文默认不当种子，除非 allow_derived。按入库顺序。"""
    return [i for i in items if marks.get(i["key"], -1) >= min_rel and (allow_derived or i.get("first_path") not in DERIVED)]

def seed_rows(pl):
    """paper_links.jsonl 的行 → {种子 key: 它的 oa_seed 行}（有这一行就算扩过）。"""
    return {r["page"]: r for r in pl if r.get("dir") == "oa_seed"}

def seed_route(it):
    """种子 → 主记录的单篇 URL（不带 select）：arXiv 种子按 arXiv DOI，其余按 W 号或 DOI；查不了返回 None。"""
    k = it["key"]
    if k.startswith("arxiv:") and ARXIV_NEW.fullmatch(k[6:]):
        return f"{OA}/works/doi:10.48550/arXiv.{k[6:]}"
    r = oa_route(it)
    return f"{OA}/works/{r[1] if r[0] == 'wid' else 'doi:' + urllib.parse.quote(r[1], safe='/')}" if r else None

def expand_seed(it, year):
    """一个种子的第 1–5 路。返回 paper_links.jsonl 的一行（dir=oa_seed）：
    versions 是版本的 W 号；primary_refs 是主记录（arXiv 版）的参考文献，书目耦合的池用它；refs、related 是各版本的并集；
    citedby、sem、sem_recent 先是条目，调用方入库后换成身份。主记录查不到时返回 not_in_oa 行（也算扩过，stdout 报出来）。"""
    url = seed_route(it)
    w = oa_get(f"{url}?select={OA_VER_SEL}", "single") if url else None
    if not w:
        return {"page": it["key"], "dir": "oa_seed", "not_in_oa": True}
    vers = {wid(w): w}
    title = it.get("title") or w.get("display_name") or ""
    # 同名的发表版记录：被引和参考文献可能挂在那边。短标题（「introduction」这类）不收：同名的多是别的论文，
    # 这里只取了 id 和标题，判断不了编号冲突
    if len(norm(title)) >= GENERIC_TITLE:
        sib = oa_get(f"{OA}/works?filter=title.search:{tq(title)}&per-page=10&select={OA_VER_SEL}") or {}
        for x in sib.get("results") or []:
            if norm(x.get("display_name")) == norm(title):
                vers.setdefault(wid(x), x)
    cits, total = works_list("cites:" + "|".join(vers), OA_MAX_CITES, "&sort=publication_date:desc")
    q = urllib.parse.quote((title + ". " + (it.get("text") or ""))[:OA_SEM_CHARS])
    sem = oa_get(f"{OA}/works?search.semantic={q}&per-page=50&select={OA_SEL}", "semantic") or {}
    rec = oa_get(f"{OA}/works?search.semantic={q}&per-page=50&select={OA_SEL}&filter=publication_year:{year - 1}|{year}",
                 "semantic") or {}
    ws = lambda v, f: [x for x in map(wid, v.get(f) or []) if re.fullmatch(r"W\d+", x)]
    return {"page": it["key"], "dir": "oa_seed", "versions": list(vers), "primary_refs": ws(w, "referenced_works"),
            "refs": [x for v in vers.values() for x in ws(v, "referenced_works")],
            "related": [x for v in vers.values() for x in ws(v, "related_works")], "cites_total": total,
            "citedby": [oa_item(c) for c in cits], "sem": [oa_item(x) for x in sem.get("results") or []],
            "sem_recent": [oa_item(x) for x in rec.get("results") or []]}

def oa_global(rows, min_co):
    """所有种子做完后：参考文献按身份（canon）数被几个种子引用，留 ≥min_co 的（种子不足 min_co 个时全留）；
    related_works 全留。返回 (参考文献条目, related 条目)。"""
    refsets = [r["refs"] for r in rows if "refs" in r]
    rmap = oa_resolve([x for ws in refsets for x in ws])
    keep = co_cited([{canon(rmap[x]) for x in ws if x in rmap} - {None} for ws in refsets], min_co)
    seen, refs = set(), []
    for ws in refsets:
        for x in ws:
            if x in rmap and (c := canon(rmap[x])) in keep and c not in seen:
                seen.add(c)
                refs.append(rmap[x])
    return refs, list(oa_resolve([x for r in rows for x in r.get("related") or []]).values())

def coupling_pool(rows, year):
    """书目耦合的完整池 = 每个种子主记录（arXiv 版）的参考文献的并集（不是各版本并集）。
    返回 (排好序的池, 签名)；签名变了（种子变了、跨年）耦合从头重跑。"""
    import hashlib
    pool = sorted({x for r in rows for x in r.get("primary_refs") or []})
    return pool, hashlib.sha1(json.dumps([year, pool]).encode()).hexdigest()[:16]

def oa_coupling(d, rows, year):
    """书目耦合：完整池去掉总被引 >OA_COUP_MAX_CITED 的作为查询池，每 OA_COUP_CHUNK 篇一组查
    近两年引用它们的论文；每篇的 k = 它的参考文献和**完整池**共享几条。全部结果写 coupling_cands.jsonl（k≥2 的带摘要，
    不进 items.jsonl）。每查完一组就落盘并记进 coupling_state.json，续跑从下一组接着查。返回状态。"""
    pool, sig = coupling_pool(rows, year)
    sp, cp = Path(d, "coupling_state.json"), Path(d, "coupling_cands.jsonl")
    st = json.loads(sp.read_text()) if sp.exists() else {}
    if st.get("sig") != sig:
        cbc = {}
        for lo in range(0, len(pool), 100):
            r = oa_get(f"{OA}/works?filter=openalex:{'|'.join(pool[lo:lo + 100])}&per-page=100&select=id,cited_by_count") or {}
            for w in r.get("results") or []:
                cbc[wid(w)] = w.get("cited_by_count") or 0
        st = {"sig": sig, "year": year, "pool": len(pool), "chunks_done": 0, "done": False, "cands": 0, "k2": 0,
              "query_pool": [x for x in pool if cbc.get(x, 0) <= OA_COUP_MAX_CITED]}  # 列表没返回的按 0 算、留下
        cp.write_text("")
        write_json(sp, st)
    keep, poolset = st["query_pool"], set(pool)
    seen = {r.get("oa_id") for r in jl_read(cp)}
    for ci in range(st["chunks_done"], 0 if st["done"] else -(-len(keep) // OA_COUP_CHUNK)):
        grp, out, cur = keep[ci * OA_COUP_CHUNK:(ci + 1) * OA_COUP_CHUNK], [], "*"
        while cur:
            r = oa_get(f"{OA}/works?filter=cites:{'|'.join(grp)},publication_year:{year - 1}|{year}&per-page=100"
                       f"&cursor={urllib.parse.quote(cur)}&select={OA_COUP_SEL}") or {}
            for w in r.get("results") or []:
                if wid(w) not in seen:
                    seen.add(wid(w))
                    it, k = oa_item(w), sum(1 for x in w.get("referenced_works") or [] if wid(x) in poolset)
                    out.append(strip_hidden({**it, "text": it["text"] if k >= 2 else "", "k": k}))
            cur = (r.get("meta") or {}).get("next_cursor") if r.get("results") else None
        jl_append(cp, out)
        st.update(chunks_done=ci + 1, cands=st["cands"] + len(out), k2=st["k2"] + sum(x["k"] >= 2 for x in out))
        write_json(sp, st)
    if not st["done"]:
        st["done"] = True
        write_json(sp, st)
    return st

def meta_done(mp):
    """meta_state.json 记着末轮补元数据做完了没有；文件缺失、坏掉都当没做完（rank 会提示再跑 expand）。"""
    try:
        return json.loads(mp.read_text()).get("done") is True
    except (OSError, ValueError, AttributeError):
        return False

def expand_status(d, min_rel=3, allow_derived=False, year=None):
    """expand 做完没有（lx rank 要用）：还没扩的种子 key，书目耦合是否已按当前种子集合跑完。"""
    year = year or dt.date.today().year
    items, marks, rows = jl_read(Path(d, "items.jsonl")), marks_of(d), seed_rows(jl_read(Path(d, "paper_links.jsonl")))
    sp, mp = Path(d, "coupling_state.json"), Path(d, "meta_state.json")
    st = json.loads(sp.read_text()) if sp.exists() else {}
    return {"pending_seeds": [i["key"] for i in seed_candidates(items, marks, min_rel, allow_derived) if i["key"] not in rows],
            "coupling_done": bool(st.get("done")) and st.get("sig") == coupling_pool(list(rows.values()), year)[1],
            "meta_done": meta_done(mp)}

def cmd_expand(a):
    """从相关度 ≥min_rel 的论文出发扩一层。先把库内条目换成 OpenAlex 元数据和文本；每个种子取版本、
    被引（≤200）、参考文献、related_works、两次语义检索，做完一个就落盘；所有种子做完后解析共同引用的参考文献和 related_works、
    跑书目耦合，最后给新入库的候选补摘要和引用数。OpenAlex 请求失败时已做的留在盘上，再跑同一条命令从没做的接着做。"""
    budget(a.dir)
    year, pl_path = dt.date.today().year, Path(a.dir, "paper_links.jsonl")
    write_json(Path(a.dir, "meta_state.json"), {"done": False})  # 这次 expand 走完末轮补元数据才改成 True
    n_need, n_filled = fill_meta(a.dir)
    if n_need:
        print(json.dumps({"meta_need": n_need, "meta_filled": n_filled}), flush=True)
    items, marks = jl_read(Path(a.dir, "items.jsonl")), marks_of(a.dir)
    done = seed_rows(jl_read(pl_path))
    pending = [i for i in seed_candidates(items, marks, a.min_rel, a.allow_derived) if i["key"] not in done]
    # 超过 --top 的按入库顺序留到下次；书目耦合要等全部种子扩完才跑
    top = a.top or len(pending)
    seeds, deferred = pending[:top], [i["key"] for i in pending[top:]]
    print(json.dumps({"seeds": len(seeds), "deferred": len(deferred)}), flush=True)
    for n, s in enumerate(seeds, 1):
        row, news = expand_seed(s, year), {}
        for ch in ("citedby", "sem", "sem_recent"):
            if ch in row:
                q = f"{ch}:{s['key']}"
                ret, news[ch], _ = record(a.dir, ch, q, row[ch])
                log_query(a.dir, source="openalex", path=ch, query=q, returned=ret, new=news[ch])
                row[ch] = [ident_row(x) for x in row[ch]]
        jl_append(pl_path, [row])  # 写下这一行才算这个种子扩过；在这之前被打断的，续跑整个重做（入库按身份去重，不重复）
        print(json.dumps({"seed": s["key"], "title": clean(s.get("title"))[:50], "not_in_oa": bool(row.get("not_in_oa")),
                          "versions": len(row.get("versions") or []), "cited_by": len(row.get("citedby") or []),
                          "sem": len(row.get("sem") or []), "sem_recent": len(row.get("sem_recent") or []), "new": news,
                          "progress": f"{n}/{len(seeds)}"}, ensure_ascii=False), flush=True)
    rows = list(seed_rows(jl_read(pl_path)).values())
    pages = [r["page"] for r in rows]
    summ = {"deferred_seeds": deferred, "not_in_oa": [r["page"] for r in rows if r.get("not_in_oa")]}
    last = next((r for r in reversed(jl_read(pl_path)) if r.get("dir") == "oa_global"), None)
    if rows and (not last or last.get("seeds") != pages or last.get("min_co") != a.min_co):
        refs, rel = oa_global(rows, a.min_co)
        for path, lst in (("ref", refs), ("related", rel)):
            ret, new, _ = record(a.dir, path, path, lst)
            log_query(a.dir, source="openalex", path=path, query=path, returned=ret, new=new)
            summ[path] = {"returned": ret, "new": new}
        jl_append(pl_path, [{"page": "*", "dir": "oa_global", "seeds": pages, "min_co": a.min_co,
                             "ref": [ident_row(x) for x in refs], "related": [ident_row(x) for x in rel]}])
    if rows and not deferred:
        st = oa_coupling(a.dir, rows, year)
        summ["coupling"] = {k: st[k] for k in ("pool", "chunks_done", "cands", "k2", "done")} | {"query_pool": len(st["query_pool"])}
    n_need, n_filled = fill_meta(a.dir)  # 新入库的候选补摘要和引用数
    write_json(Path(a.dir, "meta_state.json"), {"done": True, "at": dt.datetime.now().isoformat(timespec="seconds")})
    summ.update(meta_need=n_need, meta_filled=n_filled, **expand_status(a.dir, a.min_rel, a.allow_derived, year))
    print(json.dumps(summ, ensure_ascii=False))
    if summ["not_in_oa"]:
        print(f"{len(summ['not_in_oa'])} 个种子在 OpenAlex 查不到主记录（见 not_in_oa），没有扩，也不参与排序特征的计数", file=sys.stderr)
    if deferred:
        print(f"超过 --top {a.top}：{len(deferred)} 个种子这次没扩（见 deferred_seeds），书目耦合也还没跑。"
              "再跑一次 expand 会接着扩剩下的（已扩的不重复），或把 --top 调到种子数一次扩完", file=sys.stderr)


# ---------- 排序：候选全集 U、14 个特征、逻辑回归，取前 N 篇加抽检；第一次 rank 时冻结 ----------
RANK_N, RANK_SAMPLE, RANK_SEG = 2000, 50, 1000  # 默认值同 SKILL.md；lx stats 按 1000 名一段报
RANK_SEEDS = {"sample": 20261201, "shuffle": 20261202}  # 抽检、打乱各一个，写进 rank_meta.json
CHANNELS = ("oa_cit200", "oa_ref", "oa_rel", "oa_sem", "sem_recent")  # 名字和 rank_model.json 的特征名一致
FEATS = ("maxsim", "top3", "top10", "logminrank", "kw", "logk", "semcnt", "core") + CHANNELS + ("coupling",)
SCRIPTS = Path(__file__).resolve().parent

def base_keys(d, items):
    """base：种子和 Exa 带回的条目（first_path 是 seed、exa，或 lx exa --path 自定的路径）。不进 U，锚点从这里出。"""
    paths = {"seed", "exa"} | {q.get("path") for q in jl_read(Path(d, "queries.jsonl")) if q.get("source") == "exa"}
    return {i["key"] for i in items if i.get("first_path") in paths}

def rank_sources(d):
    """排序特征要的来源，从 expand 的落盘读。返回 (chan, semc, coupk, skipped)：
    chan：5 个来源各一个 LibIndex（被引 = 各种子的 citedby；参考文献、related = 最后一行 oa_global；语义检索 = 各种子的 sem、sem_recent）；
    semc：身份键 → 被几个种子的语义检索带回（不限年份、近两年分开数，同一个种子最多算 2）；
    coupk：身份键 → 书目耦合的 k（同一身份取最大，k=1 也算）；skipped：没有 OpenAlex 记录、不参与计数的种子。"""
    pl = jl_read(Path(d, "paper_links.jsonl"))
    seeds = seed_rows(pl)
    rows = [r for r in seeds.values() if not r.get("not_in_oa")]
    glob = next((r for r in reversed(pl) if r.get("dir") == "oa_global"), {})
    lists = {"oa_cit200": [x for r in rows for x in r.get("citedby") or []], "oa_ref": glob.get("ref") or [],
             "oa_rel": glob.get("related") or [], "oa_sem": [x for r in rows for x in r.get("sem") or []],
             "sem_recent": [x for r in rows for x in r.get("sem_recent") or []]}
    semc, coupk = {}, {}
    for r in rows:
        for f in ("sem", "sem_recent"):
            for c in {canon(x) for x in r.get(f) or []} - {None}:
                semc[c] = semc.get(c, 0) + 1
    for x in jl_read(Path(d, "coupling_cands.jsonl")):
        if c := canon(x):
            coupk[c] = max(coupk.get(c, 0), x.get("k") or 0)
    return {n: LibIndex(v) for n, v in lists.items()}, semc, coupk, [k for k, r in seeds.items() if r.get("not_in_oa")]

def kw_text(it):
    return (it.get("title") or "") + ". " + (it.get("text") or "")  # 关键词匹配的文本：标题 + ". " + 摘要

def rank_table(items, base, chan, semc, coupk, rx):
    """候选全集 U 和 10 个不靠向量的特征。U = 不在 base 里、并且
    core（5 个来源任一碰到，按 LibIndex 任一身份相同判）或「耦合 k≥2 且标题加摘要命中关键词」的条目，按 items 的顺序。
    身份键为空的条目（非拉丁标题、没有 DOI 和 arXiv 号）也进 U：靠 key 和来源对得上，semcnt、k 记 0。
    返回 [(条目, {特征名: float})]，还缺 4 个向量特征。"""
    out = []
    for it in items:
        if it["key"] in base:
            continue
        f = {n: float(chan[n].find(it) is not None) for n in CHANNELS}
        core, c = float(any(f.values())), canon(it)
        k = coupk.get(c, 0)
        f.update(core=core, coupling=float(k >= 2), logk=math.log1p(k), semcnt=float(semc.get(c, 0)),
                 kw=float(bool(rx.search(kw_text(it)))))
        if core or f["kw"] and k >= 2:
            out.append((it, f))
    return out

def emb_text(it):
    return (it.get("title") or "") + " [SEP] " + (it.get("text") or "")  # SPECTER2 的输入：标题 [SEP] 摘要

def specter2_cmd():
    """本地 SPECTER2 的子进程命令前半段。解释器默认 $LX_SPECTER2_HOME/venv/bin/python（setup_specter2.sh 建），
    LX_SPECTER2_PY 可覆盖。不可用就退出并说怎么装：不退回别的排序。"""
    py = os.path.expanduser(os.environ.get("LX_SPECTER2_PY") or os.path.join(
        os.environ.get("LX_SPECTER2_HOME") or "~/.cache/lit-expand/specter2", "venv", "bin", "python"))
    script = SCRIPTS / "specter2_embed.py"
    if not (os.path.isfile(py) and os.access(py, os.X_OK)) or not script.is_file():
        sys.exit(f"本地 SPECTER2 不可用（{py} 不能执行，或 {script} 不在）。先跑 {SCRIPTS / 'setup_specter2.sh'}"
                 "（会下载 PyTorch 和模型，占约 1.8 GB，要用户批准），或用 LX_SPECTER2_PY 指向装好的解释器。lx rank 不退回别的排序")
    return [py, str(script)]

def specter2_feats(d, anchors, urows):
    """anchors、urows 是 [(key, 文本)] → 和 urows 同序的 [最大余弦, 前 3 均值, 前 10 均值, 最好名次]（specter2_embed.py feats）。
    向量缓存在 <dir>/specter2_vecs.npz，被杀后重跑不重算。子进程失败或输出对不上就退出，不退回别的排序。"""
    cmd = specter2_cmd()
    inp, outp = Path(d, "specter2_in.jsonl"), Path(d, "specter2_out.json")
    inp.write_text("".join(json.dumps({"id": k, "text": t, "anchor": a}, ensure_ascii=False) + "\n"
                           for a, rows in ((True, anchors), (False, urows)) for k, t in rows))
    if outp.exists():
        outp.unlink()
    r = subprocess.run(cmd + ["feats", str(inp), str(outp), "--cache", str(Path(d, "specter2_vecs.npz"))],
                       stdout=subprocess.DEVNULL)  # 进度和报错走 stderr；stdout 留给 lx 自己的 JSON
    try:
        feats = json.loads(outp.read_text())["feats"] if r.returncode == 0 else None
    except (OSError, ValueError, KeyError, TypeError):
        feats = None
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    if not (isinstance(feats, list) and len(feats) == len(urows)
            and all(isinstance(f, list) and len(f) == 4 and all(map(num, f)) for f in feats)):
        sys.exit(f"本地 SPECTER2 计算失败（退出码 {r.returncode}，原因见上面的 stderr），或输出和候选对不上（要 {len(urows)} 行）。"
                 "lx rank 不退回别的排序；修好后重跑（已算的向量在缓存里）")
    inp.unlink()
    outp.unlink()
    return feats

def rank_model():
    """读 scripts/rank_model.json（在两个已打过分的论文库上联合训练的逻辑回归）。
    特征名和顺序要和 FEATS 一致，数都要是有限值、标准差不为 0，否则退出。"""
    p = SCRIPTS / "rank_model.json"
    try:
        m = json.loads(p.read_text())
        vals = [v for k in ("mean", "scale", "coef") for v in m[k]] + [m["intercept"]]
        ok = list(m["features"]) == list(FEATS) and all(len(m[k]) == len(FEATS) for k in ("mean", "scale", "coef")) \
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in vals) \
            and all(s != 0 for s in m["scale"])
    except (OSError, ValueError, KeyError, TypeError):
        ok = False
    if not ok:
        sys.exit(f"{p} 读不出，或和特征列表 {FEATS} 对不上，拒绝排序")
    return m

def lr_logit(m, x):
    """逻辑回归的线性分（sklearn 的 StandardScaler + LogisticRegression.decision_function）：截距 + Σ 系数 ×（x − 均值）/ 标准差。"""
    return m["intercept"] + sum(c * (v - mu) / s for c, v, mu, s in zip(m["coef"], x, m["mean"], m["scale"]))

def sigmoid(z):
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))  # 两边分开写：z 很小时 exp(-z) 会溢出

def hkey(seed, key):
    """固定种子的伪随机序：按 sha1(种子:key) 排。和 Python 版本、平台无关（random 的实现可能随版本变）。"""
    return hashlib.sha1(f"{seed}:{key}".encode()).hexdigest()

def cmd_rank(a):
    """给候选全集 U 排序并冻结。写两个文件：
    rank.jsonl：前 N 篇和抽检里还没打分的，按固定种子打乱，每行只有 key、title、text、year、cites（给打分子代理切分片）；
    rank_meta.json：U 里每篇的名次、模型分数、是否抽检、14 个特征，两个随机种子、正则、锚点、N、冻结时已有分数的 key（只给主代理和报告）。
    已冻结时拒绝（--rerank 例外：旧的 rank_meta.json 留作备份，新的记下重排过）；expand 没做完时拒绝。"""
    budget(a.dir)
    if a.n < 1 or a.sample < 0:
        sys.exit("-n 至少是 1，--sample 不能是负数")
    bad = sorted({f"0x{ord(c):02x}" for c in a.match if ord(c) < 0x20 or ord(c) == 0x7f})
    if bad:
        sys.exit(f"--match 里有控制字符 {bad}（例如 shell 把 \\b 变成了退格符）：那一支永远不命中。改用单引号或从文件读入再试")
    try:
        rx = re.compile(a.match, re.I)
    except re.error as e:
        sys.exit(f"--match 不是合法的正则：{e}")
    if rx.search(""):
        sys.exit("--match 能匹配空串，等于不筛：全部书目耦合候选都会进来。写出具体的关键说法再试")
    mp = Path(a.dir, "rank_meta.json")
    if mp.exists() and not a.rerank:
        sys.exit(f"{mp} 已存在：排序在第一次 lx rank 时冻结，之后打出的分数都按这份名次统计，新 3 分也不成为新锚点。"
                 "确实要重排加 --rerank（会换掉前 N 名和抽检样本，已打的分数对不上新名次；报告里要写明重排过）")
    st, pl = expand_status(a.dir), jl_read(Path(a.dir, "paper_links.jsonl"))
    glob = next((r for r in reversed(pl) if r.get("dir") == "oa_global"), None)
    if not st["meta_done"]:
        sys.exit("上一次 lx expand 没走完末轮补元数据（请求中断或还没跑过）：先再跑一次 lx expand，补完再排序，"
                 "否则冻结的排序和打分清单会用缺摘要的文本")
    if st["pending_seeds"] or not st["coupling_done"] or not glob or glob.get("seeds") != list(seed_rows(pl)):
        sys.exit(f"expand 没做完（还没扩的种子 {len(st['pending_seeds'])} 个，书目耦合{'已' if st['coupling_done'] else '还没'}"
                 "按当前种子跑完）：先把 lx expand 跑完再排序，否则排序缺一部分候选")
    model = rank_model()
    specter2_cmd()  # 先查装没装好：没装好就别往下走（下面会给耦合层的候选入库）
    items, marks = jl_read(Path(a.dir, "items.jsonl")), marks_of(a.dir)
    base = base_keys(a.dir, items)
    anchors = [i for i in items if i["key"] in base and marks.get(i["key"]) == 3]
    if not anchors:
        sys.exit("没有锚点：base（种子和 Exa 带回的论文）里要有已打 3 分的（seed 会自动打 3 分）")
    chan, semc, coupk, skipped = rank_sources(a.dir)
    # 耦合层里 k≥2、标题加摘要命中关键词的入库（已在库里的按身份对上、不另入）；没命中的留在 coupling_cands.jsonl
    hits = [{k: v for k, v in x.items() if k != "k"} for x in jl_read(Path(a.dir, "coupling_cands.jsonl"))
            if (x.get("k") or 0) >= 2 and rx.search(kw_text(x))]
    newc = []  # 耦合层要新入库的候选：先只在内存里，排序成功后只写进了 U 的那些（失败、换正则重跑都不留残余）
    if hits:
        record(a.dir, "coupling", "coupling", hits, dry=newc)
    lib_items = jl_read(Path(a.dir, "items.jsonl"))
    items = lib_items + newc
    table = rank_table(items, base, chan, semc, coupk, rx)
    if not table:
        sys.exit("候选全集 U 是空的：expand 没碰到候选，没有可排的")
    print(f"候选全集 U {len(table)} 篇（其中耦合层新候选 {len(newc)} 篇），开始算 SPECTER2 向量（已缓存的不重算）",
          file=sys.stderr, flush=True)
    vf = specter2_feats(a.dir, [(i["key"], emb_text(i)) for i in anchors], [(it["key"], emb_text(it)) for it, _ in table])
    for (_, f), (mx, t3, t10, mr) in zip(table, vf):
        f.update(maxsim=mx, top3=t3, top10=t10, logminrank=math.log1p(mr))
    z = [lr_logit(model, [f[n] for n in FEATS]) for _, f in table]
    order = sorted(range(len(table)), key=lambda j: (-z[j], j))  # 分数相同按 items 的顺序
    keys = [table[j][0]["key"] for j in order]
    in_u = set(keys)
    new_u = [it for it in newc if it["key"] in in_u]
    jl_append(Path(a.dir, "items.jsonl"), new_u)
    new, items = len(new_u), lib_items + new_u
    stale = sum(1 for i in lib_items if i.get("first_path") == "coupling" and i["key"] not in in_u and i["key"] not in base)
    if stale:
        print(f"库里有 {stale} 篇以前写进来的耦合候选不在这次的 U 里（换了正则重排，或上次排序在发布时中断）：它们不在名次段里，"
              "lx stats 的 after_freeze_candidates 会数到；报告里写明", file=sys.stderr)
    scored = {i["key"] for i in items if i["key"] in marks}
    all_in = len(keys) < a.n + a.sample  # U 不到 N + 抽检篇数：全部打分，没有抽检
    top = keys if all_in else keys[:a.n]  # 已打过分的照样占名次，不另补
    pool = [] if all_in else [k for k in keys[a.n:] if k not in scored]  # 抽检只从名次 N 之后、还没打分的里抽
    sample = sorted(pool, key=lambda k: hkey(RANK_SEEDS["sample"], k))[:a.sample]
    byk, sset = {it["key"]: it for it, _ in table}, set(sample)
    need = [k for k in top + sample if k not in scored]
    notext = [k for k in need if not abstract_of(byk[k])]  # 没有摘要的不交给打分子代理，主代理看标题判
    todo = sorted((k for k in need if abstract_of(byk[k])), key=lambda k: hkey(RANK_SEEDS["shuffle"], k))
    write_text_atomic(Path(a.dir, "rank_notext.jsonl"), "".join(json.dumps({"key": k, "title": clean(byk[k].get("title")),
                      "year": year_of(byk[k]), "cites": byk[k].get("citations")}, ensure_ascii=False) + "\n" for k in notext))
    rp = Path(a.dir, "rank.jsonl")
    tmp = Path(a.dir, "rank.jsonl.tmp")
    tmp.write_text("".join(json.dumps({"key": k, "title": clean(byk[k].get("title")), "text": abstract_of(byk[k]),
                                       "year": year_of(byk[k]), "cites": byk[k].get("citations")}, ensure_ascii=False) + "\n"
                           for k in todo))  # text 是完整摘要：打分分片直接从 rank.jsonl 切
    os.replace(tmp, rp)
    prev = json.loads(mp.read_text()) if mp.exists() else None
    history = (prev.get("rerank_history") or []) + [prev.get("frozen_at")] if prev else []
    now = dt.datetime.now().isoformat(timespec="seconds")
    meta = {"frozen_at": now, "rerank": bool(history), "rerank_history": history, "N": a.n, "sample_n": a.sample,
            "seeds": RANK_SEEDS, "regex": a.match, "anchors": [i["key"] for i in anchors],
            "model": {"file": "scripts/rank_model.json", "sha1": hashlib.sha1((SCRIPTS / "rank_model.json").read_bytes()).hexdigest(),
                      "trained": (model.get("train") or {}).get("date")},
            "U": len(keys), "all_scored": all_in, "sample_population": len(pool), "skipped_seeds": skipped,
            "scored_at_freeze": sorted(scored), "keys_at_freeze": sorted(i["key"] for i in items), "features": list(FEATS),
            "rows": [{"key": keys[r], "rank": r + 1, "score": sigmoid(z[j]), "sample": keys[r] in sset,
                      "feat": [table[j][1][n] for n in FEATS]} for r, j in enumerate(order)]}
    if prev:  # 重排：旧的冻结记录留作备份，不覆盖丢掉
        os.replace(mp, Path(a.dir, f"rank_meta.before-rerank-{now.replace(':', '')}.json"))
    write_json(mp, meta)
    print(json.dumps({"rank_jsonl": str(rp), "U": len(keys), "core": sum(f["core"] == 1 for _, f in table),
                      "coupling_kw_only": sum(f["core"] == 0 for _, f in table), "coupling_new_items": new,
                      "anchors": len(anchors),
                      "anchors_no_abstract": sum(not abstract_of(i) for i in anchors), "top": len(top), "sample": len(sample), "sample_population": len(pool),
                      "to_score": len(todo), "no_text_for_main": len(notext), "already_scored_in_list": len([k for k in top if k in scored]),
                      "all_scored": all_in, "rerank": meta["rerank"], "skipped_seeds_not_in_oa": skipped,
                      "u_without_identity": sum(canon(it) is None for it, _ in table)}, ensure_ascii=False))
    if all_in:
        print(f"U 只有 {len(keys)} 篇，不到 N + 抽检（{a.n} + {a.sample}）：全部打分，没有抽检。报告里写明", file=sys.stderr)
    if meta["rerank"]:
        print(f"这次是重排（之前冻结于 {', '.join(map(str, history))}，旧记录已备份）：报告里写明重排过", file=sys.stderr)
    if skipped:
        print(f"{len(skipped)} 个种子在 OpenAlex 没有记录，不参与语义检索计数和来源标记（见 skipped_seeds_not_in_oa）", file=sys.stderr)


# ---------- 打分、清单、交接 ----------
def cmd_list(a):
    marks, mp = marks_of(a.dir), Path(a.dir, "rank_meta.json")
    items = jl_read(Path(a.dir, "items.jsonl"))
    only = base_keys(a.dir, items) if getattr(a, "base", False) else None
    refill = refill_keys(a.dir, items) if getattr(a, "refill", False) else None
    m = json.loads(mp.read_text()) if mp.exists() else None
    seg = {r["key"]: seg_of(r, rank_top(m)) for r in m["rows"]} if m else {}  # 不在 U 里的（base 等）是 null
    for i in items:
        m = marks.get(i["key"])
        if (only is not None and (i["key"] not in only or i.get("first_path") == "seed")) or (refill is not None and i["key"] not in refill):
            continue
        if (a.unmarked and m is not None) or (a.min_rel is not None and (m is None or m < a.min_rel)) \
                or (a.path and i.get("first_path") != a.path) or (getattr(a, "text", "any") != "any" and bool(abstract_of(i)) != (a.text == "yes")):
            continue
        hl = "" if abstract_of(i) else " … ".join(x for x in (clean(i.get("text")), clean(i.get("hl"))) if x)  # 没摘要时给原文本和 Exa 摘录作参考（[仅标题] 单条打时看）
        print(json.dumps({"key": i["key"], "rel": m, "year": year_of(i), "cites": i.get("citations"), "venue": i.get("venue"),
                          "path": i.get("first_path"), "seg": seg.get(i["key"]), "title": clean(i.get("title")),
                          "text": abstract_of(i)[:a.chars or None], **({"hl": hl[:a.chars or None]} if hl else {}),
                          **({"notabs": True} if notabs_now(i) else {})},
                         ensure_ascii=False))  # --chars 0：整段

TAIL_CHARS = 30

def alnum(s):
    """NFKD 拆开后只留字母和数字（下划线、标点、空白、重音符号都去掉），小写。"""
    return "".join(c for c in unicodedata.normalize("NFKD", s).casefold() if c.isalnum())

def tail_ok(text, tail):
    """读完证明：tail 是子代理从摘要末尾照抄的一段。两边都只留字母数字后比后缀，至少 TAIL_CHARS 个字符
    （摘要更短时就是整段）。没有摘要的条目在 cmd_mark 里先被拒，不走到这里。按字符比，中文、LaTeX 下标、连字符、丢掉的重音都不误拒。
    为什么：打分子代理会把摘要截短了读，入库照过不报错；
    截短读不到结尾，交不出这一段。"""
    if not isinstance(tail, str):
        return False
    w, t = alnum(text), alnum(tail)
    return len(t) >= min(TAIL_CHARS, len(w)) and w.endswith(t)

def cmd_mark(a):
    """并行入库时用文件锁排队，免得两批结果写交错。做法见 _mark。"""
    import fcntl
    with open(Path(a.dir, ".mark.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _mark(a)

def _mark(a):
    """mark <dir> <key> <0-3> [--note]，或 mark <dir> <file.jsonl>（每行 {"key","relevance","note","tail"}）。
    全部校验通过才写入：key 必须在 items 里，relevance 必须是 0–3 的整数。报错只报行号，不回显内容。
    按文件入库时每行都要带 tail（读完证明，见 tail_ok，和 items.jsonl 里的摘要比），没有摘要的条目不能按文件入库；
    单条标注是主代理手工改分，不查 tail，但没有摘要的条目 note 要以 [仅标题] 开头。
    --audit：写进 audit_marks.jsonl（双盲复打，见 cmd_audit），连同当时的主分数，不改 marks.jsonl。
    按文件入库时，行里带 "notabs": true 表示打分者读完发现 text 里没有这篇的摘要：tail 对原 text 核对、不按「没摘要」拒收
    （同一文件重跑不被已写的标记挡住），不写分数，给条目记 notabs 指纹（见 notabs_now）；条目的 text 是 lx abstracts 补来的
    （有 text_src）时同时记 abs_tried，不再去取同一段。"""
    its = {i["key"]: i for i in jl_read(Path(a.dir, "items.jsonl"))}
    text, raw = {k: abstract_of(i) for k, i in its.items()}, {k: clean(i.get("text")) for k, i in its.items()}
    audit = getattr(a, "audit", False)
    if a.relevance is None and not Path(a.target).is_file():
        sys.exit(f"标注文件不存在：{a.target}（单条标注要写 lx mark <dir> <key> <0-3>）")
    if audit and a.relevance is not None:
        sys.exit("--audit 只收复打子代理的结果文件，不收单条标注")
    try:
        rows = jl_read(a.target) if a.relevance is None else [{"key": a.target, "relevance": a.relevance, "note": a.note}]
    except ValueError as e:
        sys.exit(f"标注文件不是合法 JSONL（{e}），全部没写入")
    bad = [n for n, r in enumerate(rows, 1) if not (isinstance(r, dict) and isinstance(r.get("key"), str) and r["key"] in text
                                                     and isinstance(r.get("relevance"), int)
                                                     and not isinstance(r.get("relevance"), bool) and 0 <= r["relevance"] <= 3
                                                     and isinstance(r.get("notabs", False), bool))]  # "true"、1 这类写错的整批拒收
    if bad:
        sys.exit(f"{len(bad)} 条不合法（第 {bad[:20]} 条），全部没写入")
    isna = lambda r: a.relevance is None and r.get("notabs") is True
    if a.relevance is None:
        notext = [n for n, r in enumerate(rows, 1) if not (alnum(raw[r["key"]]) if isna(r) else text[r["key"]])]
        if notext:
            sys.exit(f"{len(notext)} 条的论文没有摘要（第 {notext[:20]} 条），全部没写入：先跑 lx abstracts 补摘要；"
                     "补不到的由主代理看标题判，单条 lx mark，note 以 [仅标题] 开头")
        unread = [n for n, r in enumerate(rows, 1) if not tail_ok((raw if isna(r) else text)[r["key"]], r.get("tail"))]
        if unread:
            sys.exit(f"{len(unread)} 条的 tail 不是 items.jsonl 里摘要的结尾（至少 {TAIL_CHARS} 个字母数字，第 {unread[:20]} 条），"
                     "全部没写入：这几篇很可能没读完整段摘要，把这份结果文件对应的分片重派")
    elif not text[a.target] and not a.note.startswith("[仅标题]"):
        sys.exit("这篇没有摘要：先跑 lx abstracts 补；补不到时只凭标题判，note 以 [仅标题] 开头")
    primary, aud = marks_of(a.dir), {r["key"] for r in jl_read(Path(a.dir, "audit.jsonl"))}
    na, rows_all, rows = [r for r in rows if isna(r)], rows, [r for r in rows if not isna(r)]
    today = dt.date.today().isoformat()
    def flag_notabs():  # 先写分数再写标记：写到一半被杀，重跑同一文件照样能过
        patch_items(a.dir, {r["key"]: (lambda i: {**i, "notabs": text_fp(i.get("text")),
                                                  **({"abs_tried": today} if i.get("text_src") else {})}) for r in na})
    if audit:
        stray = [n for n, r in enumerate(rows_all, 1) if r["key"] not in aud or r["key"] not in primary]
        if stray:
            sys.exit(f"{len(stray)} 条不在 audit.jsonl 里或还没有主分数（第 {stray[:20]} 条），全部没写入：--audit 只收 lx audit 抽出的样本")
        jl_append(Path(a.dir, "audit_marks.jsonl"), [{"key": r["key"], "relevance": r["relevance"], "primary": primary.get(r["key"]),
                                                      "note": str(r.get("note") or "")} for r in rows])
        flag_notabs()
        print(json.dumps({"audit_marked": len(rows), **({"notabs": len(na)} if na else {})}, ensure_ascii=False))
        return
    if a.relevance is None and len(rows_all) >= 5 and all(r["key"] in aud for r in rows_all):
        sys.exit("这份文件的论文全在 audit.jsonl 里，像是双盲复打的结果：复打加 --audit 入库；"
                 "确实要改主分数就逐条单条 lx mark（忘加 --audit 会盖掉主分数，一致率变成 1.0）")
    jl_append(Path(a.dir, "marks.jsonl"), [{"key": r["key"], "relevance": r["relevance"], "note": str(r.get("note") or "")}
                                           for r in rows])
    flag_notabs()
    print(json.dumps({"marked": len(rows), "changed": sum(1 for r in rows if r["key"] in primary and primary[r["key"]] != r["relevance"]),
                      **({"notabs": len(na)} if na else {})}, ensure_ascii=False))

def refill_keys(d, items=None):
    """lx abstracts 补到摘要、补到之后还没重新打分的条目里，要交给打分的：补之前打过分的（当时只看了标题），
    和 rank_notext.jsonl 里的（排进了打分范围，但排序时没摘要）。marks.jsonl 只追加，行号就是先后。
    种子不列：它的 3 分是用户给的，重打会盖掉，它就不再是 expand 起点和排序锚点。"""
    items = items if items is not None else jl_read(Path(d, "items.jsonl"))
    rows = jl_read(Path(d, "marks.jsonl"))
    seen = {}
    for n, m in enumerate(rows):
        seen.setdefault(m["key"], []).append(n)
    notext = {r["key"] for r in jl_read(Path(d, "rank_notext.jsonl"))}
    out = set()
    for i in items:
        f = i.get("fill_mark_n")
        if isinstance(f, int) and abstract_of(i) and i.get("first_path") != "seed" \
                and not any(n >= f for n in seen.get(i["key"], [])) \
                and (seen.get(i["key"]) or i["key"] in notext or i.get("notabs")):  # notabs：报过假摘要、补到了真摘要
            out.add(i["key"])
    return out

AUDIT_SEED = 20261204

def cmd_audit(a):
    """双盲复打：从已打分、有摘要、不是种子的条目里按固定随机种子抽 frac（至少 min 篇），写 audit.jsonl
    （每行 key、title、text、year、cites，不带分数）。交给另一个打分子代理打，lx mark --audit 入库，lx stats 的 audit 段报一致率。
    为什么：同一批论文换一个子代理打，有一部分分数会变；只复核 3 分和待复核的 2 分时，判低的不会被发现。"""
    marks = marks_of(a.dir)
    pool = [i for i in jl_read(Path(a.dir, "items.jsonl"))
            if i["key"] in marks and abstract_of(i) and i.get("first_path") != "seed"]
    n = min(len(pool), max(a.min, math.ceil(a.frac * len(pool))))
    pick = sorted(pool, key=lambda i: hkey(AUDIT_SEED, i["key"]))[:n]
    write_text_atomic(Path(a.dir, "audit.jsonl"), "".join(json.dumps({"key": i["key"], "title": clean(i.get("title")),
                      "text": abstract_of(i), "year": year_of(i), "cites": i.get("citations")}, ensure_ascii=False) + "\n"
                      for i in pick))
    print(json.dumps({"audit_jsonl": str(Path(a.dir, "audit.jsonl")), "pool": len(pool), "picked": n}, ensure_ascii=False))

def audit_stats(d):
    """双盲复打的一致率：每个 key 取最后一次复打，和复打入库时的主分数比。review：两边分数不同的，主代理复核。"""
    rows = {r["key"]: r for r in jl_read(Path(d, "audit_marks.jsonl")) if r.get("primary") is not None}
    if not rows:
        return None
    m = [[0] * 4 for _ in range(4)]
    for r in rows.values():
        m[r["primary"]][r["relevance"]] += 1
    n = len(rows)
    return {"n": n, "agree": round(sum(m[i][i] for i in range(4)) / n, 3),
            "cross_2": sum(1 for r in rows.values() if (r["primary"] >= 2) != (r["relevance"] >= 2)),
            "matrix_primary_by_audit": m,
            "review": sorted(k for k, r in rows.items() if r["primary"] != r["relevance"])}

def cmd_handoff(a):
    marks, b = marks_of(a.dir), budget(a.dir)
    sel = [i for i in jl_read(Path(a.dir, "items.jsonl")) if marks.get(i["key"], -1) >= a.min_rel]
    sel.sort(key=lambda i: (-marks[i["key"]], -(year_of(i) or 0), -(i.get("citations") or 0)))
    ax = [i for i in sel if i["key"].startswith("arxiv:") and ARXIV_NEW.fullmatch(i["key"][6:])]
    other = [i for i in sel if i not in ax]
    lines = [f"# lit-expand 交接清单：{clean(b.get('topic'))}；相关度 ≥{a.min_rel}；共 {len(sel)} 篇，其中 arXiv {len(ax)} 篇",
             "# 每行第一个字段是 arXiv 编号；下载地址是 https://arxiv.org/pdf/<编号>"]
    lines += [f"{i['key'][6:]}  # {year_of(i) or '?'} | {marks[i['key']]} 分 | {clean(i.get('title'))[:120]}" for i in ax]
    if other:  # 这几行全是注释：url、标题、DOI、PDF 链接都清洗过换行，不会多出一行被当成编号
        lines.append("# 没有 arXiv 编号（手动下载）：")
        lines += [f"# {clean(i.get('url'))}  | {year_of(i) or '?'} | {clean(i.get('title'))[:120]}"
                  + (f" | DOI https://doi.org/{clean(i['doi'])}" if i.get("doi") else "")
                  + (f" | PDF {clean(i['pdf'])}" if i.get("pdf") else "") for i in other]
    p = Path(a.dir, "handoff.txt")
    p.write_text("\n".join(lines) + "\n")
    print(json.dumps({"file": str(p), "papers": len(sel), "arxiv": len(ax), "other": len(other)}, ensure_ascii=False))

def rank_top(m):
    """打分范围的名次上界：U 不到 N + 抽检时是 U，否则是 N。"""
    return m["U"] if m["all_scored"] else m["N"]

def seg_of(r, top):
    """rank_meta.json 的一行 → 名次段：每 RANK_SEG 名一段（到 top 为止）、sample（抽检）或 rest（名次 >top 又不在抽检里）。"""
    lo = (r["rank"] - 1) // RANK_SEG * RANK_SEG
    return "sample" if r["sample"] else "rest" if r["rank"] > top else f"{lo + 1}-{min(lo + RANK_SEG, top)}"

def rank_stats(d, items, marks):
    """lx rank 冻结之后的统计，从 rank_meta.json 和 marks.jsonl 算；没排过序返回 None。
    segments：名次段（每 RANK_SEG 名一段，到 N 为止；U 不到 N + 抽检时到 U 为止）、抽检、其余（名次 >N 又不在抽检里）各有几篇 3 分、2 分、
    没打分，以及「冻结时没有分数、之后打出 ≥2 分」的篇数；sample：抽检结果和按比例乘剩余篇数的估计；
    after_freeze_candidates：冻结后才入库的候选（不在冻结的排序里）。"""
    mp = Path(d, "rank_meta.json")
    if not mp.exists():
        return None
    m = json.loads(mp.read_text())
    top, frozen = rank_top(m), set(m["scored_at_freeze"])
    zero = lambda: dict.fromkeys(("rel3", "rel2", "unscored", "new_rel2plus"), 0)
    segs = {f"{lo + 1}-{min(lo + RANK_SEG, top)}": zero() for lo in range(0, top, RANK_SEG)}
    segs.update(sample=zero(), rest=zero())
    for r in m["rows"]:
        s = segs[seg_of(r, top)]
        v = marks.get(r["key"])
        for f, hit in (("rel3", v == 3), ("rel2", v == 2), ("unscored", v is None),
                       ("new_rel2plus", r["key"] not in frozen and v is not None and v >= 2)):
            s[f] += hit
    got = [marks[r["key"]] for r in m["rows"] if r["sample"] and r["key"] in marks]
    drawn, left = sum(r["sample"] for r in m["rows"]), m["sample_population"] - sum(r["sample"] for r in m["rows"])
    est = lambda n: round(n / len(got) * left, 1) if got else None
    r2, r3 = sum(v >= 2 for v in got), sum(v == 3 for v in got)
    in_u, base = {r["key"] for r in m["rows"]}, base_keys(d, items)  # 库里不在冻结的 U、也不是 base 的：冻结后入库或重排前留下的
    return {"frozen_at": m["frozen_at"], "rerank": m["rerank"], "N": m["N"], "U": m["U"], "all_scored": m["all_scored"],
            "segments": segs,
            "sample": {"drawn": drawn, "scored": len(got), "rel2plus": r2, "rel3": r3, "population": m["sample_population"],
                       "remaining": left, "est_rel2plus_remaining": est(r2), "est_rel3_remaining": est(r3)},
            "new_rel2plus_note": "new_rel2plus = 冻结时没有分数、之后打出 ≥2 分。库里本来就有、"
                                 "当时没打分的条目也算在里面；全新运行里冻结时 U 内都没分数，它就等于各段的 ≥2 分",
            "after_freeze_candidates": sum(1 for i in items if i["key"] not in in_u and i["key"] not in base)}

def cmd_stats(a):
    items, queries, marks, b = jl_read(Path(a.dir, "items.jsonl")), jl_read(Path(a.dir, "queries.jsonl")), \
        marks_of(a.dir), budget(a.dir)
    notes = {m["key"]: str(m.get("note") or "") for m in jl_read(Path(a.dir, "marks.jsonl"))}
    paths = {}
    for i in items:
        s = paths.setdefault(i.get("first_path"), {"items": 0, "rel3": 0, "rel2plus": 0, "unmarked": 0})
        m = marks.get(i["key"])
        s["items"] += 1
        s["rel3"] += m == 3
        s["rel2plus"] += m is not None and m >= 2
        s["unmarked"] += m is None
    for qr in queries:
        paths.setdefault(qr.get("path"), {"items": 0, "rel3": 0, "rel2plus": 0, "unmarked": 0})
        paths[qr["path"]]["queries"] = paths[qr["path"]].get("queries", 0) + 1
    exa = []  # 每次 Exa 查询带回的新论文里有几篇 ≥2 分：连续两个角度都很少，就别再换角度了
    for qr in queries:
        if qr.get("source") == "exa":
            new = [i for i in items if i.get("first_path") == qr["path"] and i.get("first_query") == qr["query"]]
            exa.append({"query": qr["query"][:80], "new": qr["new"], "new_rel2plus": sum(marks.get(i["key"], -1) >= 2 for i in new),
                        "new_unmarked": sum(i["key"] not in marks for i in new)})
    print(json.dumps({"paths": paths, "exa_queries": exa,
                      "exa_calls": f"{ledger_spent(a.dir, 'exa_ledger.jsonl')}/{check_cap(a.dir)}",
                      "exa_cost_usd": round(sum(qr.get("exa_cost_usd") or 0 for qr in queries), 4),
                      "marked": len(marks), "topic": b.get("topic"), "rank": rank_stats(a.dir, items, marks),
                      # 没有摘要、分数又不是按 [仅标题] 单条打的（新规则之前的旧目录）：只凭标题判过，要复核
                      "no_text_marked_unflagged": sum(1 for i in items if i["key"] in marks and not abstract_of(i)
                                                      and i.get("first_path") != "seed" and not notes.get(i["key"], "").startswith("[仅标题]")),
                      "title_only_marked": sum(1 for k in marks if notes.get(k, "").startswith("[仅标题]")),
                      "refill_to_score": len(refill_keys(a.dir, items)),
                      # text 里是 Exa 摘录、不当摘要的（旧目录）：lx abstracts 去补，补到就换掉；打过分的已算进上面的 unflagged
                      "exa_text_in_text": sum(map(exa_text, items)),
                      # 打分者报了 text 里没有摘要（notabs），text 还是那一段的
                      "notabs": sum(map(notabs_now, items)),
                      # 报过 notabs 的总篇数（含已补到摘要的 "refilled"）
                      "notabs_reported": sum(1 for i in items if i.get("notabs")),
                      "audit": audit_stats(a.dir)},
                     ensure_ascii=False, indent=1))

def cmd_init(a):
    Path(a.dir).mkdir(parents=True, exist_ok=True)
    p = Path(a.dir, "budget.json")
    if p.exists():
        sys.exit(f"{p} 已存在，init 不覆盖预算。加预算要先问用户，再手动改这个文件")
    p.write_text(json.dumps({"exa_max_calls": a.exa_max_calls, "topic": a.topic}, ensure_ascii=False, indent=1))
    print(p)


# ---------- 自检（不联网、不碰钥匙串） ----------
def cmd_selftest(_):
    import contextlib, io, tempfile
    g = globals()
    # 下面按名字替换这些全局函数来避免联网；名字对不上（改名后忘了改测试），替身就不生效、自检会真去联网
    names = ("secret", "get_json", "oa_lookup", "oa_key", "OA_COUP_CHUNK", "_sleep", "specter2_cmd", "specter2_feats", "rank_model",
             "RANK_SEG", "SCRIPTS")
    assert all(n in g for n in names)
    with tempfile.TemporaryDirectory() as d:  # U+2028 等断行符不能让 items.jsonl 读不出来；隐形字符入库前去掉
        record(d, "kw", "q", [{"key": "arxiv:1", "title": "a" + chr(0x2028) + "b" + chr(0x202e) + "c" + chr(0x200d)}])
        assert jl_read(Path(d, "items.jsonl"))[0]["title"] == "abc" + chr(0x200d)
        Path(d, "t.jsonl").write_text(json.dumps({"t": "x" + chr(0x2028) + "y"}, ensure_ascii=False) + "\n")
        assert jl_read(Path(d, "t.jsonl")) == [{"t": "x" + chr(0x2028) + "y"}]  # 旧文件里已有的也读得出
    assert NoRedirect().redirect_request(None, None, 302, "x", {}, "https://evil.com") is None  # key 不随重定向带走
    assert any(isinstance(h, NoRedirect) for h in OPENER.handlers)
    with tempfile.TemporaryDirectory() as d:  # key：钥匙串优先，再读指定的文件，最后读 KEY_DIR（只取第一行），都没有就退出
        def quits(fn, *want):
            try:
                fn()
            except SystemExit as e:
                assert all(w in str(e.code) for w in want), e.code
                return str(e.code)
            raise AssertionError("应退出")
        real, plat = {n: g[n] for n in ("keychain", "KEY_DIR")}, sys.platform
        kdir = Path(d, "home", ".config", "paper-snowball")
        g["KEY_DIR"] = str(kdir)
        try:
            Path(d, "k").write_text("file-k\nsecond\n")
            sys.platform = "linux"
            assert keychain("s") is None  # Linux 上不去找 security
            msg = quits(lambda: secret("s"), "read -rsp", "paper-snowball/s'")
            # 真跑一遍打印出来的命令：存得进、权限 600、读得回
            r = subprocess.run(["sh", "-c", msg.splitlines()[-1]], input="dir-k\n", text=True, capture_output=True,
                               env={**os.environ, "HOME": str(Path(d, "home"))})
            assert r.returncode == 0 and "dir-k" not in r.stdout + r.stderr, r
            assert (kdir / "s").stat().st_mode & 0o777 == 0o600 and secret("s") == "dir-k"
            (kdir / OA_SERVICE).write_text("oa-k\n"); (kdir / OA_SERVICE).chmod(0o600)
            assert _oa_state["key"] is None and oa_key() == "oa-k"  # OpenAlex 也走同一条路
            _oa_state["key"] = None
            assert secret("s", str(Path(d, "k"))) == "file-k"
            for mode in (0o640, 0o604, 0o620):
                (kdir / "s").chmod(mode)
                assert "dir-k" not in quits(lambda: secret("s"), "chmod 600")
            (kdir / "s").chmod(0o600); (kdir / "s").write_text("\n")
            quits(lambda: secret("s"), "read -rsp")  # 空文件当作没有
            sys.platform = "darwin"
            g["keychain"] = lambda s: "chain-k"
            assert secret("s", str(Path(d, "k"))) == "chain-k"
            g["keychain"] = lambda s: None
            quits(lambda: secret("s"), "security add-generic-password")
        finally:
            sys.platform = plat
            g.update(real)
    assert parse_seed("2601.90005v2") == ("arxiv", "2601.90005") == parse_seed("arXiv:2601.90005")
    assert parse_seed("https://www.alphaxiv.org/abs/2601.90004") == ("arxiv", "2601.90004")
    assert parse_seed("https://doi.org/10.48550/arXiv.2601.90006") == ("arxiv", "2601.90006")
    assert parse_seed("10.48550/arxiv.2601.90001v1") == ("arxiv", "2601.90001")
    assert parse_seed("10.1145/1234567.7654321") == ("doi", "10.1145/1234567.7654321")
    assert parse_seed("https://doi.org/10.1109/EXAMPLE.2024.1") == ("doi", "10.1109/EXAMPLE.2024.1")
    assert parse_seed("W2741809807") == parse_seed("https://openalex.org/W2741809807") == parse_seed("oa:w2741809807") \
        == ("oa", "W2741809807")
    assert parse_seed("s2:" + "a" * 40) is None and parse_seed("b" * 40) is None  # S2 paperId 不再收
    assert parse_seed("https://evil.com/arxiv.org/abs/2601.90005") is None and parse_seed("Some plain title") is None
    assert parse_seed("https://arxiv.org.evil.com/abs/2601.90005") is None and parse_seed("https://evil.com/W123") is None
    assert parse_seed("https://arxiv.org/abs/2601.000012345junk") is None  # 路径要整段匹配，不截取前缀
    assert parse_seed("https://arxiv.org/pdf/2601.90006v1.pdf") == ("arxiv", "2601.90006")
    assert parse_seed("hep-th/9901001") is None  # 旧式编号不支持（见 ARXIV_PATH 的注释），用 DOI 输入
    assert redact(json.dumps({"e": 'FA"KE k'}), ('FA"KE',)) == '{"e": "*** k"}'  # JSON 转义后的写法也脱敏
    key = "-".join(("SECRET", "KEY", "123456"))  # get_json 报错：JSON 响应体里逐字转义写法的 key 也要脱敏（拼出来免得 gitleaks 误报）
    raw = ('{"k": "' + "".join(chr(92) + f"u{ord(c):04x}" for c in key) + '"}').encode()
    real_open = OPENER.open
    OPENER.open = lambda req, timeout=60: (_ for _ in ()).throw(urllib.error.HTTPError("https://x", 500, "e", {}, io.BytesIO(raw)))
    try:
        get_json("https://x/api", secrets=(key,)); raise AssertionError("HTTP 错误应退出")
    except SystemExit as e:
        assert "SECRET" not in str(e) and "u0053" not in str(e), e
    finally:
        OPENER.open = real_open
    ps, web, dropped = exa_papers([
        {"url": "https://arxiv.org/abs/2601.90006v2", "title": "A\n paper", "highlights": ["h1", "h2"]},
        {"url": "https://www.alphaxiv.org/overview/2601.90006"},  # 同一篇的镜像，合并
        {"url": "https://openreview.net/forum?id=abc#x", "title": "B"},
        {"url": "https://evil.com/arxiv.org/abs/2601.00001"}, {"url": "https://github.com/a/b"},
        {"url": "https://x.com/u/status/1"}, {"url": "ftp://arxiv.org/abs/2601.00002"},
        {"url": "https://blog.example.com/p"}, "notadict", {"url": "https://arxiv.org/abs/2601.00003", "highlights": "str"},
        {"url": "https://openreview.net/forum?id=a\nb"}, {"url": 123}])  # 链接中间带换行、url 不是字符串：丢
    assert [p["key"] for p in ps] == ["arxiv:2601.90006", "arxiv:2601.00003"], ps
    assert ps[0]["title"] == "A paper" and (ps[0]["text"], ps[0]["hl"]) == ("", "h1 … h2") and ps[1]["text"] == ps[1]["hl"] == ""
    assert [w["key"] for w in web] == ["web:https://openreview.net/forum?id=abc"] and dropped == 8, (web, dropped)
    assert co_cited([["a", "b"], ["b", "c"], ["b", "a"]], 2) == {"a": 2, "b": 3}
    assert co_cited([["a", "b"]], 2) == {"a": 1, "b": 1}  # 只有 1 篇种子时全留
    # OpenAlex 记录 → 条目（含 DOI、PDF 链接的清洗）
    W0 = lambda **k: {"id": "https://openalex.org/W9", "display_name": "T", **k}
    assert oa_item(W0(doi="https://doi.org/10.48550/arxiv.2601.90002"))["key"] == "arxiv:2601.90002"
    assert oa_item(W0(locations=[{"landing_page_url": "https://arxiv.org/abs/2601.00001v2"}]))["key"] == "arxiv:2601.00001"
    it = oa_item(W0(doi="https://doi.org/10.1145/123", cited_by_count=0, publication_year=2024,
                    abstract_inverted_index={"b": [1], "a": [0, 2]},
                    primary_location={"pdf_url": "https://x.org/a.pdf", "source": {"display_name": "V"}}))
    assert (it["key"], it["doi"], it["citations"], it["created"], it["text"], it["pdf"], it["venue"], it["oa_id"]) == \
        ("doi:10.1145/123", "10.1145/123", 0, "2024", "a b a", "https://x.org/a.pdf", "V", "W9"), it
    assert oa_item(W0(locations=[{"landing_page_url": "https://evil.com/arxiv.org/abs/2601.00001"}, "junk"]))["key"] == "oa:W9"
    it = oa_item(W0(doi="https://doi.org/10.1145/1 2", primary_location={"pdf_url": "javascript:alert(1)", "source": None}))
    assert (it["key"], it["doi"], it["pdf"], it["venue"]) == ("oa:W9", None, None, None), it  # 带空白的 DOI、非 http 的 PDF 不用
    assert oa_item(W0())["citations"] is None  # select 里没带 cited_by_count：缺元数据
    saved = {k: g[k] for k in names}
    leaked = []  # 兜底：哪个测试漏了替身、真去请求网络，这里记下路径，最后断言为空（退避也不真睡）
    def no_net(req, timeout=60):
        leaked.append(urllib.parse.urlsplit(req.full_url).path)
        raise urllib.error.URLError(OSError(errno.EHOSTUNREACH, "selftest 不该联网"))
    FK = "-".join(("OA", "FAKE", "KEY", "4242"))  # 假 OpenAlex key（拼出来免得 gitleaks 误报）；钥匙串一次都不读
    try:
        OPENER.open, g["_sleep"], g["oa_key"] = no_net, (lambda s: None), (lambda: FK)
        with tempfile.TemporaryDirectory() as d:  # 账本：失败的请求照算，重复预留、先结算后预留、坏 JSON 一律拒绝
            ledger_write(d, {"page": "e1", "reserved": 1}); ledger_write(d, {"page": "e1", "actual": 1})
            ledger_write(d, {"page": "e2", "reserved": 1})
            assert ledger_spent(d, "exa_ledger.jsonl", unit=1) == 2
            for bad in ({"page": "e1", "reserved": 1}, {"page": "e1", "actual": 1}, {"page": "e9", "actual": 1},
                        {"page": "e3", "reserved": 0}, {"page": "e4", "reserved": True}):
                Path(d, "t.jsonl").write_text(Path(d, "exa_ledger.jsonl").read_text() + json.dumps(bad) + "\n")
                try:
                    ledger_spent(d, "t.jsonl", unit=1); raise AssertionError(f"应拒绝 {bad}")
                except SystemExit:
                    pass
            Path(d, "t.jsonl").write_text("{\n")
            try:
                ledger_spent(d, "t.jsonl"); raise AssertionError("坏 JSON 应拒绝")
            except SystemExit:
                pass
        with tempfile.TemporaryDirectory() as d:  # Exa：预留后结算；200 里带 error 也照算一次；到上限后不再请求
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 4, "topic": "t"}))
            calls = []
            resp = [{"results": [{"url": "https://arxiv.org/abs/2601.00001", "title": "A"}, {"url": "https://blog.x.com/p"}],
                     "costDollars": {"total": 0.02}}, {"error": "bad key k123"},
                    {"error": "", "results": [{"url": "https://arxiv.org/abs/2601.00005"}]},  # 空 error 也算失败
                    {"results": [{"url": 123}]}]  # url 不是字符串：结算前就判失败
            g["secret"] = lambda s, f: "k123"
            g["get_json"] = lambda url, headers, redact, data: calls.append(data) or resp[len(calls) - 1]
            g["oa_lookup"] = lambda reqs, out: None  # OpenAlex 一篇都查不到：保留 Exa 的标题和摘录
            ns = argparse.Namespace(dir=d, query="q", num=25, since=None, path="exa")
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_exa(ns)
            assert [i["key"] for i in jl_read(Path(d, "items.jsonl"))] == ["arxiv:2601.00001"]
            try:
                cmd_exa(ns); raise AssertionError("带 error 的响应应退出")
            except SystemExit as e:
                assert "k123" not in str(e), e  # key 不进报错
            for _ in range(2):
                try:
                    cmd_exa(ns); raise AssertionError("空 error、url 类型不对的响应应退出")
                except SystemExit:
                    pass
            pages = ledger_pages(d, "exa_ledger.jsonl", unit=1)
            assert len(pages) == 4 and sum("actual" in p for p in pages.values()) == 1 and len(calls) == 4, pages
            assert [i["key"] for i in jl_read(Path(d, "items.jsonl"))] == ["arxiv:2601.00001"]
            try:
                cmd_exa(ns); raise AssertionError("到上限应退出")
            except SystemExit:
                pass
            assert len(calls) == 4, "到上限后不该再发请求"
            try:
                cmd_exa(argparse.Namespace(dir=d, query="q", num=26, since=None, path="exa")); raise AssertionError
            except SystemExit:
                pass
        g["oa_lookup"] = saved["oa_lookup"]
        # ---- OpenAlex：假的 HTTP 层（替换 OPENER.open），按 URL 应答、记下每个请求 ----
        Y = dt.date.today().year
        def W(n, title, doi=None, refs=(), rel=(), year=Y, ax=None, cbc=None, abstract=None):
            w = {"id": f"https://openalex.org/{n}", "display_name": title, "publication_year": year,
                 "referenced_works": [f"https://openalex.org/{r}" for r in refs],
                 "related_works": [f"https://openalex.org/{r}" for r in rel]}
            if ax or doi:
                w["doi"] = f"https://doi.org/{'10.48550/arxiv.' + ax if ax else doi}"
            if cbc is not None:
                w["cited_by_count"] = cbc
            if abstract:
                w["abstract_inverted_index"] = {t: [i] for i, t in enumerate(abstract.split())}
            return w
        def err(code, body, hdr=None):
            return urllib.error.HTTPError(f"{OA}/x", code, "e", hdr or {}, io.BytesIO(json.dumps(body).encode()))
        class FakeOA:
            """假 OpenAlex：只回 select 里的字段。lag：列表过滤查不到、单篇查得到的 W 号；sem：{("all"/"recent", 查询串): [记录]}；
            titles：{title.search 检索词: [记录]}；fail：{第 n 个请求（从 1 数）或 URL 里的一段: 要抛的异常}，各触发一次。"""
            def __init__(self, works, lag=(), sem=None, titles=None, fail=None):
                self.w = {wid(x): x for x in works}
                self.lag, self.sem, self.titles, self.fail = set(lag), sem or {}, titles or {}, dict(fail or {})
                self.urls, self.auth = [], []
                OPENER.open = self.open
            def open(self, req, timeout=60):
                self.urls.append(req.full_url)
                self.auth.append(req.get_header("Authorization"))
                hit = next((k for k in self.fail if k == len(self.urls) or isinstance(k, str) and k in req.full_url), None)
                if hit is not None:
                    raise self.fail.pop(hit)
                body = self.answer(req.full_url)
                if body is None:
                    raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b"{}"))
                return io.BytesIO(json.dumps(body).encode())
            def answer(self, url):
                u = urllib.parse.urlsplit(url)
                qs = dict(urllib.parse.parse_qsl(u.query))
                cut = lambda x: {k: x[k] for k in qs.get("select", "").split(",") if k in x}
                if u.path.startswith("/works/"):
                    k = urllib.parse.unquote(u.path[7:])
                    w = next((x for x in self.w.values() if x.get("doi", "").lower() == "https://doi.org/" + k[4:].lower()),
                             None) if k.startswith("doi:") else self.w.get(k)
                    return cut(w) if w else None
                f = dict(p.split(":", 1) for p in qs.get("filter", "").split(",") if p)
                if "search.semantic" in qs:
                    res = self.sem.get(("recent" if "publication_year" in f else "all", qs["search.semantic"]), [])
                elif "title.search" in f:
                    res = self.titles.get(f["title.search"], [])
                elif "openalex" in f:
                    res = [self.w[x] for x in f["openalex"].split("|") if x in self.w and x not in self.lag]
                elif "doi" in f:
                    ds = {"https://doi.org/" + x.lower() for x in f["doi"].split("|")}
                    res = [x for x in self.w.values() if x.get("doi", "").lower() in ds and wid(x) not in self.lag]
                elif "cites" in f:
                    ids, yrs = set(f["cites"].split("|")), {int(y) for y in f.get("publication_year", "").split("|") if y}
                    res = sorted((x for x in self.w.values() if ids & set(map(wid, x["referenced_works"]))
                                  and (not yrs or x["publication_year"] in yrs)), key=wid)
                else:
                    raise AssertionError(f"假 OpenAlex 不认得这个请求：{url}")
                off, per = 0 if qs.get("cursor", "*") == "*" else int(qs["cursor"]), int(qs.get("per-page", 25))
                return {"meta": {"count": len(res), "next_cursor": str(off + per) if off + per < len(res) else None},
                        "results": [cut(x) for x in res[off:off + per]]}
        # 1. 版本解析：arXiv 版单篇 + title.search 里规范化标题相同的记录；被引按全部版本查；参考文献、related 取并集
        A_T = "Automated Agents: A Study"
        wa = W("W11", A_T, ax="2601.00001", refs=("W1", "W2"), rel=("W5",))
        wb = W("W12", "Automated agents -- a study", doi="10.1145/9", refs=("W2", "W3"), rel=("W6",))
        wc = W("W13", A_T + " of Something Else", refs=("W9",))
        q1 = (A_T + ". abs")[:OA_SEM_CHARS]
        fake = FakeOA([wa, wb, wc, W("W21", "P1", refs=("W11",)), W("W22", "P2", ax="2602.00002", refs=("W12",), year=Y - 1),
                       W("W23", "P3", refs=("W13",)), W("W31", "S1"), W("W32", "S2", ax="2603.00003")],
                      titles={"Automated Agents A Study": [wc, wb, wa]}, sem={("all", q1): [W("W31", "S1")],
                                                                              ("recent", q1): [W("W32", "S2", ax="2603.00003")]})
        slept = []
        g["_sleep"], _oa_state["t_sem"] = slept.append, 0.0
        row = expand_seed({"key": "arxiv:2601.00001", "title": A_T, "text": "abs"}, Y)
        assert row["versions"] == ["W11", "W12"], row["versions"]  # 同名的发表版算版本，标题不同的不算
        assert (row["primary_refs"], row["refs"], row["related"]) == (["W1", "W2"], ["W1", "W2", "W2", "W3"], ["W5", "W6"]), row
        assert sorted(c["key"] for c in row["citedby"]) == ["arxiv:2602.00002", "oa:W21"], row["citedby"]  # 两个版本的被引合起来
        assert [x["key"] for x in row["sem"]] == ["oa:W31"] and [x["key"] for x in row["sem_recent"]] == ["arxiv:2603.00003"]
        assert all(c["citations"] is None for c in row["citedby"])  # 取数时没带引用数：缺元数据，expand 最后补
        qq = urllib.parse.quote(q1)
        assert fake.urls == [  # 请求的 URL 逐字核对
            f"{OA}/works/doi:10.48550/arXiv.2601.00001?select={OA_VER_SEL}",
            f"{OA}/works?filter=title.search:Automated%20Agents%20A%20Study&per-page=10&select={OA_VER_SEL}",
            f"{OA}/works?filter=cites:W11|W12&per-page=100&cursor=%2A&select={OA_SEL}&sort=publication_date:desc",
            f"{OA}/works?search.semantic={qq}&per-page=50&select={OA_SEL}",
            f"{OA}/works?search.semantic={qq}&per-page=50&select={OA_SEL}&filter=publication_year:{Y - 1}|{Y}"], fake.urls
        assert max(slept) >= 1.0, slept  # 两次语义检索之间至少隔 1 秒
        assert expand_seed({"key": "arxiv:2601.00099", "title": "x"}, Y) == \
            {"page": "arxiv:2601.00099", "dir": "oa_seed", "not_in_oa": True}
        n = len(fake.urls)
        assert expand_seed({"key": "web:https://x.org/p", "title": "y"}, Y)["not_in_oa"] and len(fake.urls) == n  # 没编号：不请求
        g["_sleep"] = lambda s: None
        # 2. 列表查不到时单篇兜底（新记录 W69… 列表过滤查不到、单篇查得到）；哪儿都没有的跳过；不是 W 号的不拼进 URL
        fake = FakeOA([W("W1", "R1"), W("W2", "R2"), W("W3", "R3")], lag=("W2",))
        assert sorted(oa_resolve(["W3", "W2", "W1", "W1", "W4", "W5&x=1"])) == ["W1", "W2", "W3"]
        assert fake.urls == [f"{OA}/works?filter=openalex:W1|W2|W3|W4&per-page=100&select={OA_SEL}",
                             f"{OA}/works/W2?select={OA_SEL}", f"{OA}/works/W4?select={OA_SEL}"], fake.urls
        got = {}
        fake = FakeOA([W("W7", "D7", doi="10.5/ab", cbc=3)], lag=("W7",))
        oa_lookup([("doi", "10.5/ab"), ("doi", "10.5/none"), ("wid", "W7")], got)
        assert got[("doi", "10.5/ab")]["cited_by_count"] == 3 and got[("doi", "10.5/none")] is None and got[("wid", "W7")]
        assert sum("filter=" not in u for u in fake.urls) == 3, fake.urls  # 三个都是列表没返回、逐个查单篇
        # 3. 全库身份去重：key、arXiv 号、DOI（不分大小写）、规范化标题任一相同就是同一篇；旧目录的 s2: 键同样比对
        with tempfile.TemporaryDirectory() as d:
            s2k = "s2:" + "a" * 40
            jl_append(Path(d, "items.jsonl"), [{"key": s2k, "title": "Old Paper One", "doi": "10.1/ABC"},
                                               {"key": "arxiv:2601.00005", "title": "Known Arxiv"}])
            batch = [{"key": "doi:10.1/abc", "title": "Different", "doi": "10.1/abc"},          # 和 s2: 条目同 DOI
                     {"key": "oa:W1", "title": "Old paper one!", "doi": None},                 # 和 s2: 条目同规范化标题
                     {"key": "doi:10.2/pub", "title": "New Shared Title", "doi": "10.2/pub"},  # 发表版排在前面
                     {"key": "arxiv:2601.00007", "title": "New shared title.", "doi": "10.48550/arxiv.2601.00007"},
                     {"key": "arxiv:2601.00005", "title": "x"},
                     {"key": "oa:W2", "title": "Інтелектуальні"}, {"key": "oa:W3", "title": "Адаптивні"}]  # 规范化为空：不按标题并
            ret, new, keys = record(d, "p", "q", batch)
            assert keys == [s2k, s2k, "arxiv:2601.00007", "arxiv:2601.00007", "arxiv:2601.00005", "oa:W2", "oa:W3"], keys
            assert (ret, new) == (7, 3), (ret, new)
            assert [i["key"] for i in jl_read(Path(d, "items.jsonl"))][2:] == ["arxiv:2601.00007", "oa:W2", "oa:W3"]
            assert record(d, "p", "q", [batch[2]])[1:] == (0, ["arxiv:2601.00007"])  # 发表版后到：不另入一条
        assert canon({"key": "arxiv:1", "doi": "10.1/X"}) == "ax:1" and canon({"key": "doi:10.1/X", "doi": "10.1/X"}) == "doi:10.1/x"
        assert canon({"key": "oa:W1", "title": "A-b"}) == "t:ab" and canon({"key": "oa:W1", "title": "Ж"}) is None
        # 4. 书目耦合：总被引 >500 的不进查询池；k 对完整池数；每组落盘，续跑不重查已做的组；种子变了从头重跑
        rows_c = [{"primary_refs": ["W1", "W2", "W3"]}, {"primary_refs": ["W3", "W4"]}]
        world_c = [W("W1", "R1", cbc=600), W("W2", "R2", cbc=10), W("W3", "R3", cbc=0), W("W4", "R4", cbc=5),
                   W("W51", "C1", refs=("W1", "W2"), abstract="coupled one"),     # 经 W2 查到；W1 不在查询池、在完整池：k=2
                   W("W52", "C2", refs=("W4", "W99"), year=Y - 1, abstract="only one"),  # k=1：不留摘要
                   W("W53", "C3", refs=("W1", "W98")),                            # 只引了被排除的 W1：查不到
                   W("W54", "C4", refs=("W2", "W3"), year=Y - 5),                 # 太老
                   W("W55", "C5", refs=("W2", "W3", "W4"))]                       # 两组都返回：只记一次
        g["OA_COUP_CHUNK"] = 2
        with tempfile.TemporaryDirectory() as d:
            fake = FakeOA(world_c, lag=("W3",))  # W3 列表查不到被引数：按 0 算、留下
            st = oa_coupling(d, rows_c, Y)
            cq = [u for u in fake.urls if "filter=cites:" in u]
            assert st["query_pool"] == ["W2", "W3", "W4"] and st["pool"] == 4 and st["done"] and st["chunks_done"] == 2, st
            assert len(cq) == 2 and f"cites:W2|W3,publication_year:{Y - 1}|{Y}&" in cq[0] and "cites:W4," in cq[1], cq
            got = {r["oa_id"]: r for r in jl_read(Path(d, "coupling_cands.jsonl"))}
            assert {k: v["k"] for k, v in got.items()} == {"W51": 2, "W52": 1, "W55": 3}, got
            assert got["W51"]["text"] == "coupled one" and got["W52"]["text"] == "" and (st["cands"], st["k2"]) == (3, 2), st
            n = len(fake.urls)
            assert oa_coupling(d, rows_c, Y)["done"] and len(fake.urls) == n  # 已跑完：不再请求
        with tempfile.TemporaryDirectory() as d:
            fake = FakeOA(world_c, lag=("W3",), fail={3: err(500, {"error": "x"})})  # 第二组请求失败（500 不重试）
            try:
                oa_coupling(d, rows_c, Y); raise AssertionError("第二组失败应抛出")
            except OAError as e:
                assert not e.daily
            st = json.loads(Path(d, "coupling_state.json").read_text())
            assert st["chunks_done"] == 1 and not st["done"], st
            fake = FakeOA(world_c, lag=("W3",))
            assert oa_coupling(d, rows_c, Y)["done"] and fake.urls == [cq[1]], fake.urls  # 只查第二组，不重查被引数和第一组
            assert sorted(r["oa_id"] for r in jl_read(Path(d, "coupling_cands.jsonl"))) == ["W51", "W52", "W55"]
            fake = FakeOA(world_c)
            st = oa_coupling(d, rows_c + [{"primary_refs": ["W7"]}], Y)  # 种子变了：签名变，从头重跑
            assert "filter=openalex:" in fake.urls[0] and st["pool"] == 5 and st["done"], (fake.urls, st)
        g["OA_COUP_CHUNK"] = saved["OA_COUP_CHUNK"]
        # expand 用的小世界：A、B、C 三个 arXiv 种子（OpenAlex 文本和库里的旧文本不同）、一个 web: 种子、一个 OpenAlex 没收录的 Exa 种子
        world = [W("W11", "Seed Alpha", ax="2601.00001", refs=("W1", "W2"), rel=("W5",), cbc=3, abstract="oa alpha", year=Y - 3),
                 W("W12", "Seed Beta", ax="2601.00002", refs=("W1", "W3"), cbc=2, year=Y - 3),  # 种子发表得早：不落进近两年的耦合结果
                 W("W13", "Seed Gamma", ax="2601.00003", refs=("W2",), cbc=1, year=Y - 3),
                 W("W1", "Ref X", cbc=1), W("W2", "Ref Y", cbc=1), W("W3", "Ref Z", cbc=1), W("W5", "Rel L", cbc=1),
                 W("W21", "Citer P", refs=("W11",), cbc=4), W("W41", "Coupled K", refs=("W1", "W2"), cbc=0)]
        sem_w = {("all", "Seed Alpha. oa alpha"): [W("W31", "Sem S", cbc=0)],
                 ("recent", "Seed Beta. old beta"): [W("W32", "Recent T", ax="2604.00001", cbc=0)]}
        world += [W("W31", "Sem S", cbc=0), W("W32", "Recent T", ax="2604.00001", cbc=0)]
        def mk_dir(d, ks="ABCDE"):
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            rows_ = {"A": {"key": "arxiv:2601.00001", "first_path": "seed", "title": "S2 Alpha", "text": "old alpha"},
                     "B": {"key": "arxiv:2601.00002", "first_path": "seed", "title": "S2 Beta", "text": "old beta"},
                     "C": {"key": "arxiv:2601.00003", "first_path": "seed", "title": "S2 Gamma", "text": ""},
                     "D": {"key": "web:https://dl.acm.org/doi/10.1/x", "first_path": "exa", "title": "Web Seed"},
                     "E": {"key": "arxiv:2609.00009", "first_path": "exa", "title": "Not In OA", "text": "hl"}}
            jl_append(Path(d, "items.jsonl"), [rows_[k] for k in ks])
            jl_append(Path(d, "marks.jsonl"), [{"key": rows_[k]["key"], "relevance": 3} for k in ks])
        def ns_x(d, **kw):
            return argparse.Namespace(**{**dict(dir=d, fn=cmd_expand, min_rel=3, top=None, min_co=2, allow_derived=False), **kw})
        def last_json(out):
            return json.loads(out.getvalue().splitlines()[-1])
        # 5. expand 全流程：先换成 OpenAlex 文本再扩（语义检索用新文本）；共同引用 ≥2 留；耦合在最后；新候选补引用数
        with tempfile.TemporaryDirectory() as d:
            mk_dir(d)
            fake, out = FakeOA(world, sem=sem_w), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                run(ns_x(d))
            summ = last_json(out)
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            paths = {k: i["first_path"] for k, i in its.items()}
            assert (paths.get("oa:W1"), paths.get("oa:W2"), paths.get("oa:W5"), paths.get("oa:W21")) == \
                ("ref", "ref", "related", "citedby"), paths  # X、Y 各被两个种子引用，留
            assert "oa:W3" not in paths and "oa:W41" not in paths, paths  # Z 只被 B 引用；耦合候选不进 items
            assert (paths.get("oa:W31"), paths.get("arxiv:2604.00001")) == ("sem", "sem_recent"), paths
            assert its["arxiv:2601.00001"]["title"] == "Seed Alpha" and its["oa:W21"]["citations"] == 4, its
            assert summ["not_in_oa"] == ["web:https://dl.acm.org/doi/10.1/x", "arxiv:2609.00009"], summ
            assert summ["pending_seeds"] == [] and summ["coupling_done"] is True and summ["coupling"]["k2"] == 1, summ
            pl = jl_read(Path(d, "paper_links.jsonl"))
            glob = [r for r in pl if r["dir"] == "oa_global"]
            assert len(glob) == 1 and sorted(x["key"] for x in glob[0]["ref"]) == ["oa:W1", "oa:W2"], glob
            assert [x["key"] for x in glob[0]["related"]] == ["oa:W5"], glob
            ra = seed_rows(pl)["arxiv:2601.00001"]
            assert [x["key"] for x in ra["citedby"]] == ["oa:W21"] and set(ra["citedby"][0]) == {"key", "doi", "title", "oa_id"}, ra
            assert [x["key"] for x in seed_rows(pl)["arxiv:2601.00002"]["sem_recent"]] == ["arxiv:2604.00001"]
            assert [json.loads(l)["oa_id"] for l in Path(d, "coupling_cands.jsonl").read_text().splitlines()] == ["W41"]
            jl_append(Path(d, "marks.jsonl"), [{"key": "oa:W1", "relevance": 3}])  # 找来的 X 打 3 分也不扩第二层
            fake, out = FakeOA(world, sem=sem_w), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                run(ns_x(d))
            assert not any(s in u for u in fake.urls for s in ("search.semantic", "title.search", "cites:", "select=id,cited_by_count")), \
                fake.urls  # 第二次：种子、共同引用、耦合都不重做（只重试 OpenAlex 没收录的条目的元数据）
            assert len(jl_read(Path(d, "paper_links.jsonl"))) == len(pl) and last_json(out)["coupling_done"] is True
        # 6. 种子多于 --top：留下的报在 deferred_seeds，耦合等全部种子扩完才跑
        with tempfile.TemporaryDirectory() as d:
            mk_dir(d, "ABC")
            fake, out = FakeOA(world, sem=sem_w), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                run(ns_x(d, top=2))
            summ = last_json(out)
            assert summ["deferred_seeds"] == ["arxiv:2601.00003"] and summ["pending_seeds"] == ["arxiv:2601.00003"], summ
            assert "coupling" not in summ and not Path(d, "coupling_state.json").exists() and not summ["coupling_done"], summ
            fake, out = FakeOA(world, sem=sem_w), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                run(ns_x(d, top=2))
            summ = last_json(out)
            assert summ["deferred_seeds"] == [] and summ["coupling_done"] is True, summ
            assert any("2601.00003" in u for u in fake.urls) and not any("arXiv.2601.00001" in u for u in fake.urls), fake.urls
        # 7. 429。当日额度、Retry-After 太长：不重试，已做的种子落盘、非 0 退出、报能重跑的时刻。其他：按重试表和 Retry-After 里
        #    较长的等；中途成功就接着做（fail_n=1），用完才落盘退出、不报时刻。续跑只做剩下的
        u2, all_n = "arXiv.2601.00002?", 1 + len(OA_RETRY_WAITS)
        heavy = {"error": "Rate limit exceeded", "message": "Semantic search is under heavy load, so free and anonymous "
                 "semantic searches are rationed while it recovers."}  # 真实回包：没有 reason
        # (响应体, 响应头, 失败次数, 直接退出时预计等的秒数, 第一次重试等的秒数)
        for body, hdr, fail_n, until, first in (
                ({"reason": "daily_budget"}, {"Retry-After": "9000"}, 1, 9000, None),
                ({"reason": "daily_budget"}, {"X-RateLimit-Reset": "30000"}, 1, 30000, None),
                ({"reason": "daily_budget"}, {}, 1, "openalex.org/settings/usage", None),
                ({"message": "one client"}, {"Retry-After": "301"}, 1, 301, None),
                ({"message": "one client"}, {"Retry-After": "300"}, 1, None, 301),
                (heavy, {"Retry-After": "39", "X-RateLimit-Reset": "30000"}, 1, None, 40),
                ({"reason": "x"}, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT", "X-RateLimit-Reset": "30000"}, 1, None, 3),
                ({"reason": "semantic_search"}, {"Retry-After": "1"}, 1, None, 3),
                ({"reason": "semantic_search"}, {}, all_n, None, 3)):
            daily = body.get("reason") == "daily_budget"
            with tempfile.TemporaryDirectory() as d:
                mk_dir(d, "AB")
                slept.clear(); g["_sleep"] = slept.append  # 记下重试的等待（前面第 2 段之后 _sleep 换成了空函数）
                # fail 的键各触发一次：用同一 URL 的不同片段，让第 2 个种子的版本请求连续失败 fail_n 次
                fake = FakeOA(world, sem=sem_w, fail={"search.semantic": err(429, body, hdr)} if body is heavy else
                              {u2[k:]: err(429, body, hdr) for k in range(fail_n)})
                err_out = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_out):
                    try:
                        run(ns_x(d)); msg = None
                    except SystemExit as e:
                        msg = e.code
                n_req = sum(("search.semantic" if body is heavy else u2) in u for u in fake.urls)
                if until or fail_n == all_n:  # 退出：非 0、提示续跑
                    assert isinstance(msg, str) and "再跑同一条命令" in msg and ("当日额度用完" in msg) is daily, msg
                    now = time.time()  # 时刻精确到分：前后一分钟都算对
                    ok = [until] if isinstance(until, str) else [f"本地 {dt.datetime.fromtimestamp(now + until + 60 + k):%m-%d %H:%M}之后"
                                                                 for k in (-60, 0)] if until else ["已重试 5 次"]
                    assert any(x in msg for x in ok) and "零点" not in msg and "限量放行" not in msg, (msg, ok)
                    assert u2 in fake.urls[-1] and n_req == (1 if until else all_n), fake.urls
                    assert [s for s in slept if s >= 3] == ([] if until else [3, 10, 30, 60, 60]), slept
                    assert list(seed_rows(jl_read(Path(d, "paper_links.jsonl")))) == ["arxiv:2601.00001"]  # 第一个种子已落盘
                    assert "oa:W21" in {i["key"] for i in jl_read(Path(d, "items.jsonl"))}
                    assert not expand_status(d)["meta_done"]  # 中途退出：没走完末轮补元数据，rank 不认
                    fake = FakeOA(world, sem=sem_w)
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        run(ns_x(d))
                    assert not any("arXiv.2601.00001" in u for u in fake.urls), fake.urls  # 续跑：做过的种子不再请求
                else:  # 429 一次：等够了重试成功，不退出
                    assert msg is None and n_req == (5 if body is heavy else 2) and [s for s in slept if s >= 3] == [first], (msg, n_req, slept)
                    assert f"第 1/5 次重试，等 {first} 秒" in err_out.getvalue(), err_out.getvalue()
                    assert ("限量放行" in err_out.getvalue()) is (body is heavy), err_out.getvalue()
                assert list(seed_rows(jl_read(Path(d, "paper_links.jsonl")))) == ["arxiv:2601.00001", "arxiv:2601.00002"]
                assert expand_status(d)["meta_done"]  # 走完了（续跑或一次成功）
        g["_sleep"] = lambda s: None
        # 8. 补元数据：没有 OpenAlex 元数据的、citations 为空的才请求；空值不覆盖；key、来源字段、已有 DOI 不改
        with tempfile.TemporaryDirectory() as d:
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            B = {"key": "arxiv:2601.00002", "first_path": "citedby", "citations": 5, "text": "abs", "oa_id": "W2"}
            s2b = "s2:" + "b" * 40
            jl_append(Path(d, "items.jsonl"), [
                {"key": "arxiv:2601.00001", "first_path": "exa", "first_query": "q", "title": "E", "created": None, "text": "hl"},
                B, {"key": "arxiv:2601.00003", "first_path": "seed", "title": "", "created": "", "text": ""},
                {"key": "web:https://openreview.net/forum?id=q", "first_path": "exa"},
                {"key": s2b, "first_path": "ref", "title": "S2 title", "text": "s2 abstract", "citations": 3, "doi": "10.9999/OLD"},
                {"key": "oa:W6", "first_path": "sem", "title": "F", "text": "", "citations": None, "oa_id": "W6"}])
            world_m = [W("W1", "OA" + chr(0x202e), ax="2601.00001", cbc=7, year=2026, abstract="OA abstract"),
                       W("W5", "OA title E", doi="10.9999/old", cbc=4), W("W6", "F full", cbc=0, abstract="f text")]
            fake = FakeOA(world_m, lag=("W6",))
            assert fill_meta(d) == (4, 3), fake.urls
            it = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            a1, e5 = it["arxiv:2601.00001"], it[s2b]
            assert (a1["citations"], a1["created"], a1["text"], a1["title"], a1["first_path"], a1["first_query"], a1["oa_id"]) == \
                (7, "2026", "OA abstract", "OA", "exa", "q", "W1"), a1  # OpenAlex 字段覆盖、隐形字符去掉，来源字段保留
            assert (e5["title"], e5["text"], e5["doi"], e5["citations"], e5["oa_id"]) == \
                ("OA title E", "s2 abstract", "10.9999/OLD", 4, "W5"), e5  # 旧 s2: 条目：换 OpenAlex 标题；摘要为空不覆盖；DOI 不改
            assert (it["oa:W6"]["citations"], it["oa:W6"]["text"]) == (0, "f text") and it["arxiv:2601.00002"] == B and len(it) == 6
            assert fill_meta(d) == (1, 0)  # 只剩 OpenAlex 没收录的 seed 占位
            before = Path(d, "items.jsonl").read_text()
            fake = FakeOA(world_m, fail={1: err(500, {})})
            try:
                fill_meta(d); raise AssertionError("请求失败应抛出")
            except OAError:
                pass
            assert Path(d, "items.jsonl").read_text() == before
        # 9. seed：arXiv、DOI、W 号、标题；查不到的报出来；S2 paperId 不再收；文件里认不出的行只报行号、不发给 OpenAlex
        with tempfile.TemporaryDirectory() as d:
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            Path(d, "h.txt").write_text("# 交接清单\n2601.00001  # A\n\n2601.00009\n")
            assert seed_tokens(["10.1234/x"], Path(d, "h.txt")) == [("10.1234/x", "10.1234/x"), ("2601.00001", "h.txt:2"),
                                                                    ("2601.00009", "h.txt:4")]
            Path(d, "secret.txt").write_text("sk-SECRET-1\nmy secret words\n")
            fake = FakeOA([])
            try:
                cmd_seed(argparse.Namespace(dir=d, ids=[], file=str(Path(d, "secret.txt")), no_mark=False)); raise AssertionError
            except SystemExit as e:
                assert "sk-SECRET" not in str(e) and "secret.txt:1" in str(e) and "secret.txt:2" in str(e), e
            assert fake.urls == []
            att = "Attention Is All You Need"
            fake, out = FakeOA([W("W1", "A", ax="2601.00001", cbc=5, abstract="alpha"), W("W77", "Pub Only", doi="10.7777/pub", cbc=2)],
                               titles={att: [W("W81", att + ".", doi="10.5555/nips", cbc=99), W("W80", att, ax="1706.03762", cbc=9)],
                                       "Nothing Matches Here": [W("W82", "Nothing Matches Here Either")]}), io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_seed(argparse.Namespace(dir=d, ids=["10.1234/x", "junk", "W77", att, "Nothing Matches Here", "s2:" + "a" * 40],
                                            file=str(Path(d, "h.txt")), no_mark=False))
            r = json.loads(out.getvalue())
            assert r["not_in_oa"] == ["doi:10.1234/x", "arxiv:2601.00009"] and r["title_not_found"] == ["Nothing Matches Here"], r
            assert r["unrecognized"] == ["junk", "s2:" + "a" * 40] and r["retry_needed"] == [] and r["new"] == 4, r
            assert r["title_ambiguous"] == [] and r["not_used_as_seed"] == [], r
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            assert sorted(its) == ["arxiv:1706.03762", "arxiv:2601.00001", "arxiv:2601.00009", "doi:10.7777/pub"], its  # 同名留 arXiv 版
            assert (its["arxiv:2601.00001"]["text"], its["arxiv:2601.00001"]["citations"]) == ("alpha", 5)
            assert its["arxiv:2601.00009"]["citations"] is None and sorted(marks_of(d)) == sorted(its)
        with tempfile.TemporaryDirectory() as d:  # seed 报出猜不准的短标题和不会当种子扩的论文
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            record(d, "exa", "q", [{"key": "arxiv:2601.00009", "title": "Low"}])
            # 通用短标题下有两篇不同的论文：不猜、不入库；已打 1 分的、expand 找来的再当种子输入：保留原样并报出来
            record(d, "citedby", "q", [{"key": "arxiv:2601.00077", "title": "Derived"}])
            jl_append(Path(d, "marks.jsonl"), [{"key": "arxiv:2601.00009", "relevance": 1}])
            fake, out = FakeOA([], titles={"Deep Topic": [W("W91", "Deep Topic", doi="10.1234/dt1"), W("W92", "Deep Topic", doi="10.1234/dt2")]}), io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_seed(argparse.Namespace(dir=d, ids=["Deep Topic", "2601.00009", "2601.00077"], file=None, no_mark=False))
            r = json.loads(out.getvalue())
            assert r["title_ambiguous"] == ["Deep Topic"], r
            assert r["not_used_as_seed"] == ["arxiv:2601.00009", "arxiv:2601.00077"] and r["new"] == 0, r
            assert marks_of(d)["arxiv:2601.00009"] == 1
        with tempfile.TemporaryDirectory() as d:  # seed 中途当日额度用完：取到的写入，没查完的报 retry_needed、非 0 退出；重跑补齐
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            axs = [f"2601.{n:05d}" for n in range(1, 151)]
            Path(d, "s.txt").write_text("\n".join(axs) + "\n")
            world_s = [W(f"W{n}", f"T{n}", ax=x, cbc=1) for n, x in enumerate(axs, 100)]
            sn = argparse.Namespace(dir=d, fn=cmd_seed, ids=[], file=str(Path(d, "s.txt")), no_mark=False)
            fake, out = FakeOA(world_s, fail={2: err(429, {"reason": "daily_budget"}, {"Retry-After": "60"})}), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    run(sn); raise AssertionError("额度用完应非 0 退出")
                except SystemExit as e:
                    assert "当日额度用完" in e.code and "本地 " in e.code, e.code
            r = json.loads(out.getvalue())
            assert r["retry_needed"] == ["arxiv:" + x for x in axs[100:]] and r["new"] == 100, r
            fake, out = FakeOA(world_s), io.StringIO()
            with contextlib.redirect_stdout(out):
                run(sn)
            r = json.loads(out.getvalue())
            assert r["retry_needed"] == [] and r["new"] == 50, r
            keys = [i["key"] for i in jl_read(Path(d, "items.jsonl"))]
            assert sorted(keys) == sorted(m["key"] for m in jl_read(Path(d, "marks.jsonl"))) == ["arxiv:" + x for x in axs]
        # 10. 密钥不出现在任何输出里：key 只在 Authorization 头里；错误响应体、网络错误里回显的 key（含 JSON 转义写法）一律脱敏
        esc = "".join(chr(92) + f"u{ord(c):04x}" for c in FK)
        fails = [lambda: err(429, {"reason": "daily_budget", "echo": "Bearer " + FK}),
                 lambda: urllib.error.HTTPError(f"{OA}/x", 500, "e", {}, io.BytesIO(('{"k": "' + esc + '"}').encode())),
                 lambda: urllib.error.HTTPError(f"{OA}/x", 403, "e", {}, io.BytesIO(f"bad key {FK}".encode())),
                 lambda: urllib.error.URLError(OSError(errno.EHOSTUNREACH, f"No route {FK}")), lambda: ValueError(f"Invalid header {FK}")]
        out, errs, msgs = io.StringIO(), io.StringIO(), []
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out), contextlib.redirect_stderr(errs):
            mk_dir(d, "A")
            for mkf in fails:
                for ns_ in (argparse.Namespace(dir=d, fn=cmd_seed, ids=["2601.00001"], file=None, no_mark=False), ns_x(d)):
                    fake = FakeOA(world, fail={1: mkf()})
                    try:
                        run(ns_); raise AssertionError("请求失败应非 0 退出")
                    except SystemExit as e:
                        msgs.append(str(e.code))
                    assert fake.auth[:1] == [f"Bearer {FK}"] and not any(FK in u for u in fake.urls), fake.urls  # key 只在请求头里
            g["get_json"] = lambda url, headers, redact, data: {"results": [{"url": "https://arxiv.org/abs/2601.00002"}]}
            g["secret"] = lambda s, f: "k123"
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 9, "topic": "t"}))
            fake = FakeOA(world, fail={1: fails[0]()})
            cmd_exa(argparse.Namespace(dir=d, query="q", num=5, since=None, path="exa"))  # Exa 补元数据失败：照常入库、退出码 0
        # OpenAlex 报错只剩固定文字（状态码、路径、固定 reason 标签、errno 的系统文本），key 进不了消息
        assert FK not in out.getvalue() + errs.getvalue() + "".join(msgs), msgs
        assert "没补全 OpenAlex 元数据" in errs.getvalue() and "当日额度已用完，等额度重置" in errs.getvalue(), errs.getvalue()
        with tempfile.TemporaryDirectory() as d:  # 钥匙串里没有 OpenAlex key：exa 在花 Exa 之前就退出
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 9, "topic": "t"}))
            spent = []
            g["oa_key"], g["get_json"] = (lambda: sys.exit("没有 key")), (lambda *x, **k: spent.append(1))
            try:
                cmd_exa(argparse.Namespace(dir=d, query="q", num=5, since=None, path="exa")); raise AssertionError("应退出")
            except SystemExit:
                pass
            assert spent == [] and ledger_spent(d, "exa_ledger.jsonl") == 0, spent
            g["oa_key"] = lambda: FK
        OPENER.open = no_net
        with tempfile.TemporaryDirectory() as d:  # handoff：非 arXiv 条目列出 DOI 和 PDF 链接；字段里的换行不会多出一行编号
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            jl_append(Path(d, "items.jsonl"), [
                {"key": "arxiv:2601.00001", "title": "A", "created": "2026"},
                {"key": "s2:p6", "url": "https://www.semanticscholar.org/paper/p6", "title": "B", "created": "2024",
                 "doi": "10.1109/EXAMPLE.2024.1", "pdf": "https://x.org/a.pdf"},
                {"key": "s2:p8", "url": "https://www.semanticscholar.org/paper/p8", "title": "C", "created": "2023",
                 "doi": "10.1/x\n2601.00009", "pdf": None}])
            jl_append(Path(d, "marks.jsonl"), [{"key": k, "relevance": 3} for k in ("arxiv:2601.00001", "s2:p6", "s2:p8")])
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_handoff(argparse.Namespace(dir=d, min_rel=3))
            lines = Path(d, "handoff.txt").read_text().splitlines()
            assert lines[-2].endswith("| B | DOI https://doi.org/10.1109/EXAMPLE.2024.1 | PDF https://x.org/a.pdf"), lines
            assert lines[-1].endswith("| C | DOI https://doi.org/10.1/x 2601.00009") and "PDF" not in lines[-1], lines
            assert [t for t, _ in seed_tokens([], Path(d, "handoff.txt"))] == ["2601.00001"]
        # 10b. 同名不同 DOI 不合并、查询串不进报错、mark 的文件和 key、seed 首个请求就失败也报待续跑
        A = {"key": "arxiv:2601.00077", "doi": "10.48550/arxiv.2601.00077", "title": "Same Title: A Study"}
        J = {"key": "doi:10.1145/1.2", "doi": "10.1145/1.2", "title": "same title a study"}
        I1, I2 = {"key": "doi:10.1/a", "doi": "10.1/a", "title": "Introduction"}, {"key": "doi:10.2/b", "doi": "10.2/b", "title": "Introduction"}
        assert LibIndex([A]).find(J) == A["key"] and LibIndex([J]).find(A) == J["key"]  # arXiv 版和期刊版：合并
        assert LibIndex([I1]).find(I2) is None and LibIndex([I1]).find({"key": "x", "title": "Introduction"}) == I1["key"]
        assert LibIndex([A]).find({"key": "arxiv:2601.00078", "title": "Same Title: A Study"}) is None  # 短标题、arXiv 号不同：不合并
        L1 = {"key": "doi:10.48448/x", "doi": "10.48448/x", "title": "A Long Enough Title About Sorting Library Books"}
        L2 = {"key": "doi:10.1145/y", "doi": "10.1145/y", "title": "A long enough title about sorting library books"}
        assert LibIndex([L1]).find(L2) == L1["key"]  # 长标题：同一篇的不同 DOI 版本照旧合并
        U1, U2 = {"key": "oa:W91", "title": "Штучний інтелект AI"}, {"key": "oa:W92", "title": "Освіта та AI"}
        assert norm(U1["title"]) == norm(U2["title"]) == "ai" and LibIndex([U1]).find(U2) is None  # 非拉丁文短标题：看原文
        assert LibIndex([{"key": "oa:W93", "title": "Old Paper One"}]).find({"key": "x", "title": "old paper one!"}) == "oa:W93"
        with tempfile.TemporaryDirectory() as d:
            assert record(d, "p", "q", [I1, I2])[:2] == (2, 2)
        class Echo:  # 服务端在错误响应里回显整个 URL
            def open(self, req, timeout=60):
                raise urllib.error.HTTPError(req.full_url, 500, "e", {}, io.BytesIO(json.dumps({"url": req.full_url}).encode()))
        OPENER.open = Echo().open
        try:
            oa_get(f"{OA}/works?search.semantic={urllib.parse.quote('an unpublished seed abstract about kitchens')}&per-page=50",
                   "semantic"); raise AssertionError("500 应抛出")
        except OAError as e:
            assert str(e) == "OpenAlex 500 /works", str(e)  # 响应体不进报错
        for why, tag in (("HiddenSeedXYZ%20Caf", "其他"), ("semantic_search", "semantic_search"), ("daily_budget", "当日额度")):
            OPENER.open = lambda req, timeout=60, w=why: (_ for _ in ()).throw(urllib.error.HTTPError(
                req.full_url, 429, "e", {}, io.BytesIO(json.dumps({"reason": w}).encode())))
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    oa_get(f"{OA}/works?search.semantic=x")
                raise AssertionError("429 应抛出")
            except OAError as e:
                assert f"reason: {tag}）" in str(e) and "Hidden" not in str(e), str(e)
        for ra, tag in (("39", "没给，多半是"), ("7200", "响应里没有")):  # 语义检索没给 reason：等很久的是账号级限制，不标限量放行
            OPENER.open = lambda req, timeout=60, h=ra: (_ for _ in ()).throw(
                urllib.error.HTTPError(req.full_url, 429, "e", {"Retry-After": h}, io.BytesIO(b"{}")))
            try:
                with contextlib.redirect_stderr(io.StringIO()):
                    oa_get(f"{OA}/works?search.semantic=x", "semantic")
                raise AssertionError("429 应抛出")
            except OAError as e:
                assert tag in str(e), (ra, str(e))
        class EchoNet:  # 网络错误的 strerror 回显查询值：脱敏
            def open(self, req, timeout=60):
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)["search.semantic"][0]
                raise urllib.error.URLError(OSError(errno.EHOSTUNREACH, f"No route {urllib.parse.quote_plus(q)}"))
        OPENER.open = EchoNet().open
        try:
            oa_get(f"{OA}/works?search.semantic={urllib.parse.quote('an unpublished seed abstract about kitchens')}", "semantic")
            raise AssertionError("断网应抛出")
        except OAError as e:
            assert "unpublished" not in str(e) and "kitchens" not in str(e) and "No route" in str(e), str(e)
        # 种子标题短（通用标题）：不收同名记录当版本；长标题照收
        for title, sibs in (("Introduction", ["W33"]), ("A Long Enough Seed Paper Title", ["W35"])):
            fake = FakeOA([W("W31", title, doi="10.48550/arxiv.2601.00031"), W(sibs[0], title, doi="10.9/other")],
                          titles={title: [W(sibs[0], title, doi="10.9/other")]})
            row = expand_seed({"key": "arxiv:2601.00031", "title": title}, Y)
            short = len(norm(title)) < GENERIC_TITLE
            assert any("title.search" in u for u in fake.urls) is not short and row["versions"] == ["W31"] + ([] if short else sibs), \
                (title, row["versions"], fake.urls)
        with tempfile.TemporaryDirectory() as d:
            Path(d, "items.jsonl").write_text(json.dumps({"key": "arxiv:1"}) + "\n")
            for target, rel in ((str(Path(d, "nope.jsonl")), None), (str(Path(d, "bad.jsonl")), None)):
                Path(d, "bad.jsonl").write_text('{"key": "arxiv:1", "relevance": 2}\n{"key": [], "relevance": 2}\n')
                try:
                    cmd_mark(argparse.Namespace(dir=d, target=target, relevance=rel, note="")); raise AssertionError(target)
                except SystemExit as e:
                    assert ("不存在" if "nope" in target else "第 [2] 条") in str(e.code), e.code
            assert not Path(d, "marks.jsonl").exists() or Path(d, "marks.jsonl").read_text() == ""
        with tempfile.TemporaryDirectory() as d:  # mark 的读完证明：按文件入库的每一行都要交摘要末尾的 tail
            long_ = "Alpha beta, gamma. Delta epsilon zeta eta theta iota kappa lambda mu."
            Path(d, "items.jsonl").write_text("".join(json.dumps({"key": k, "text": t, "first_path": fp, "citations": 1}) + "\n" for k, t, fp in (
                ("r:1", long_, "citedby"), ("r:2", "Short one here", "citedby"), ("r:3", "", "citedby"),
                ("b:1", "Base paper abstract " + "long enough " * 25 + "that the scorer has to read until the very end.", "exa"),  # 合并过、>300 字符：是摘要
                ("s:1", "Seed abstract text that is long enough to be sampled if seeds were allowed.", "seed"))))
            def mk(rows, rel=None, target=None, note="", audit=False):
                Path(d, "m.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
                with contextlib.redirect_stdout(io.StringIO()):
                    cmd_mark(argparse.Namespace(dir=d, target=target or str(Path(d, "m.jsonl")), relevance=rel, note=note, audit=audit))
            def rejected(rows, line, word="tail", **kw):
                n0 = len(jl_read(Path(d, "marks.jsonl")))
                try:
                    mk(rows, **kw); raise AssertionError(rows)
                except SystemExit as e:
                    assert (line is None or f"第 [{line}] 条" in str(e.code)) and word in str(e.code), e.code
                assert len(jl_read(Path(d, "marks.jsonl"))) == n0  # 整批不写
            ok1 = {"key": "r:1", "relevance": 2, "tail": "lambda mu."}  # 不到 30 个字母数字
            rejected([ok1], 1)
            ok1["tail"] = "iota kappa lambda mu."  # 门槛边界：17 个，差一点也拒
            rejected([ok1], 1)
            assert not tail_ok("x" * 40, "x" * 29) and tail_ok("x" * 40, "x" * 30)
            ok1["tail"] = "Epsilon zeta  eta-theta iota kappa LAMBDA mu"  # 大小写、空白、连字符、句号不同也认
            for bad_tail, why in (("Alpha beta gamma Delta epsilon zeta eta theta", "截短：只有开头"), (None, "没交 tail"),
                                  (7, "不是字符串"), ("zeta eta theta iota kappa lambda mu nu", "末尾不对"),
                                  ("x " + long_, "比摘要还长"), ("epsilon zeta eta theta iota kappa lamb", "丢了末尾残词")):
                rejected([ok1, {"key": "r:1", "relevance": 1, **({} if bad_tail is None else {"tail": bad_tail})}], 2)
            rejected([{"key": "r:2", "relevance": 0, "tail": "one here"}], 1)  # 摘要不到 30 个字母数字：要整段
            rejected([ok1, {"key": "r:3", "relevance": 0, "tail": ""}], 2, word="没有摘要")  # 没有摘要：不能按文件入库
            rejected([ok1, {"key": "b:1", "relevance": 3}], 2)  # base 也要 tail（旧版只查 rank.jsonl 里的）
            rejected([], None, word="[仅标题]", rel=0, target="r:3")  # 没有摘要的单条：note 要标 [仅标题]
            for text, tail in (("Finally we evaluate the method with $α_{0.5}$ and setting N1.5", "evaluate the method with α0.5 and setting N1.5"),  # LaTeX 下标
                               ("Évaluation sur le benchmark réel de Bédier", "Evaluation sur le benchmark reel de Bedier"),  # 丢重音
                               ("本文提出一种排序方法，在公开数据集上将检索结果准确率提升了百分之二十三，并分析了出错原因。",
                                "在公开数据集上将检索结果准确率提升了百分之二十三，并分析了出错原因。"),  # 中文按字
                               ("ﬁnal ﬁgure", "final figure")):  # NFKD 拆连字
                assert tail_ok(text, tail), (text, tail)
            assert not tail_ok("本文提出一种排序方法，在公开数据集上将检索结果准确率提升了百分之二十三，并分析了出错原因。",
                               "本文提出一种排序方法，在公开数据集上将检索结果准确率")  # 中文截短
            mk([ok1, {"key": "r:2", "relevance": 0, "tail": "short one here."},
                {"key": "b:1", "relevance": 3, "tail": "long enough that the scorer has to read until the very end."}])
            mk([], rel=1, target="r:1")  # 单条手工改分不查 tail
            mk([], rel=1, target="r:3", note="[仅标题] 标题看是背景")
            assert [m["key"] for m in jl_read(Path(d, "marks.jsonl"))] == ["r:1", "r:2", "b:1", "r:1", "r:3"]
            assert all("tail" not in m for m in jl_read(Path(d, "marks.jsonl")))
            # 双盲复打：抽样只从已打分、有摘要、不是种子的里抽；--audit 记当时的主分数，不改 marks.jsonl
            jl_append(Path(d, "marks.jsonl"), [{"key": "s:1", "relevance": 3}])
            with contextlib.redirect_stdout(io.StringIO()) as o:
                cmd_audit(argparse.Namespace(dir=d, frac=0.05, min=30))
            assert json.loads(o.getvalue())["pool"] == 3 and sorted(json.loads(l)["key"] for l in open(Path(d, "audit.jsonl"))) == ["b:1", "r:1", "r:2"]
            assert all("rel" not in l and "relevance" not in l for l in open(Path(d, "audit.jsonl")))  # 盲：不带分数
            before = Path(d, "marks.jsonl").read_text()
            mk([{"key": "r:1", "relevance": 3, "tail": "Delta epsilon zeta eta theta iota kappa lambda mu."},
                {"key": "r:2", "relevance": 0, "tail": "Short one here"},
                {"key": "b:1", "relevance": 1, "tail": "that the scorer has to read until the very end."}], audit=True)
            try:  # 复打一样查 tail
                mk([{"key": "r:1", "relevance": 3, "tail": "lambda mu."}], audit=True); raise AssertionError("复打没查 tail")
            except SystemExit as e:
                assert "tail" in str(e.code)
            rejected([], None, word="--audit", rel=2, target="r:1", audit=True)
            assert Path(d, "marks.jsonl").read_text() == before
            st = audit_stats(d)  # 复打时的主分：r:1 1（最后一次单条）、r:2 0、b:1 3；复打 3、0、1
            assert (st["n"], st["agree"], st["cross_2"], st["review"]) == (3, 0.333, 2, ["b:1", "r:1"]), st
            assert st["matrix_primary_by_audit"][1][3] == st["matrix_primary_by_audit"][0][0] == st["matrix_primary_by_audit"][3][1] == 1
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            with contextlib.redirect_stdout(io.StringIO()) as o:  # stats：r:3 是按 [仅标题] 打的，不算；再塞一条旧式的
                cmd_stats(argparse.Namespace(dir=d))
            assert json.loads(o.getvalue())["no_text_marked_unflagged"] == 0 and json.loads(o.getvalue())["audit"]["n"] == 3
            jl_append(Path(d, "marks.jsonl"), [{"key": "r:3", "relevance": 0, "note": "无摘要"}])
            with contextlib.redirect_stdout(io.StringIO()) as o:
                cmd_stats(argparse.Namespace(dir=d))
            assert json.loads(o.getvalue())["no_text_marked_unflagged"] == 1
            with contextlib.redirect_stdout(io.StringIO()) as o:  # list：--text no 只列没摘要的，--chars 0 给整段
                cmd_list(argparse.Namespace(dir=d, unmarked=False, min_rel=None, path=None, chars=0, text="no"))
            assert [json.loads(l)["key"] for l in o.getvalue().splitlines()] == ["r:3"]
            with contextlib.redirect_stdout(io.StringIO()) as o:
                cmd_list(argparse.Namespace(dir=d, unmarked=False, min_rel=None, path="exa", chars=0, text="yes"))
            assert json.loads(o.getvalue())["text"].endswith("until the very end.")
        class FakeAbs:  # 假 arXiv API 和 Crossref：fail 里的 URL 片段命中时抛一次
            def __init__(self, fail=()):
                self.urls, self.fail = [], list(fail)
                OPENER.open = self.open
            def open(self, req, timeout=60):
                u = req.full_url
                self.urls.append(u)
                if any(f in u for f in self.fail):
                    self.fail = [f for f in self.fail if f not in u]
                    raise urllib.error.HTTPError(u, 500, "x", {}, io.BytesIO(b""))
                if u.startswith(ARXIV_API):
                    return io.BytesIO(b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2601.00001v2</id>'
                                      b'<summary> We study  retries. </summary></entry></feed>')
                doi = urllib.parse.unquote(u[len(CROSSREF):])
                if doi == "10.1234/a":
                    return io.BytesIO(json.dumps({"message": {"abstract": "<jats:title>Abstract</jats:title><jats:p>We test &amp; show.</jats:p>"}}).encode())
                if doi == "10.1234/c":
                    return io.BytesIO(json.dumps({"message": {"title": ["c"]}}).encode())
                raise urllib.error.HTTPError(u, 404, "nf", {}, io.BytesIO(b""))
        def abs_dir(d):
            Path(d, "items.jsonl").write_text("".join(json.dumps(x) + "\n" for x in (
                {"key": "arxiv:2601.00001", "text": ""}, {"key": "arxiv:2601.00002"}, {"key": "doi:10.1234/a", "doi": "10.1234/a", "text": " "},
                {"key": "doi:10.1234/b", "doi": "10.1234/b"}, {"key": "doi:10.1234/c", "doi": "10.1234/c"}, {"key": "oa:W1"},
                {"key": "arxiv:2601.00003", "text": "already here"})))
        def abs_run(d):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_abstracts(argparse.Namespace(dir=d))
            return json.loads(out.getvalue())
        with tempfile.TemporaryDirectory() as d:  # 补摘要：arXiv 去版本号对上、Crossref 去 JATS 标签；查过没补到的记 abs_tried，下次不再查
            abs_dir(d); fa = FakeAbs()
            assert abs_run(d) == {"to_ask": 6, "arxiv_asked": 2, "crossref_asked": 3, "pmlr_asked": 0, "filled": 2, "still_empty": 4, "not_asked": 1, "item_errors": 0}
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            assert (its["arxiv:2601.00001"]["text"], its["arxiv:2601.00001"]["text_src"]) == ("We study retries.", "arxiv")
            assert (its["doi:10.1234/a"]["text"], its["doi:10.1234/a"]["text_src"]) == ("We test & show.", "crossref")
            assert all(its[k].get("abs_tried") for k in ("arxiv:2601.00002", "doi:10.1234/b", "doi:10.1234/c"))
            assert "abs_tried" not in its["oa:W1"] and its["arxiv:2601.00003"] == {"key": "arxiv:2601.00003", "text": "already here"}
            n = len(fa.urls)
            assert abs_run(d)["to_ask"] == 1 and len(fa.urls) == n  # 再跑：查过的不再查，W1 没有编号也不查
        with tempfile.TemporaryDirectory() as d:  # 补摘要中途失败：已查完的写进去，非 0 退出；再跑只查剩下的
            abs_dir(d); fa = FakeAbs(fail=["10.1234%2Fb", "10.1234/b"])
            try:
                abs_run(d); raise AssertionError("应退出")
            except SystemExit as e:
                assert "再跑同一条" in str(e.code), e.code
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            assert its["arxiv:2601.00001"]["text"] and its["doi:10.1234/a"]["text"] and "abs_tried" not in its["doi:10.1234/b"]
            assert abs_run(d) == {"to_ask": 3, "arxiv_asked": 0, "crossref_asked": 2, "pmlr_asked": 0, "filled": 0, "still_empty": 3, "not_asked": 1, "item_errors": 0}
        with tempfile.TemporaryDirectory() as d:  # arXiv 整批空响应、Crossref 不是 JSON 都当失败，不记 abs_tried
            abs_dir(d); fa = FakeAbs()
            orig = fa.open
            def bad(req, timeout=60):
                if req.full_url.startswith(ARXIV_API):
                    return io.BytesIO(b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>')
                return io.BytesIO(b"<html>login</html>")
            OPENER.open = bad
            for rnd in range(2):
                try:
                    abs_run(d); raise AssertionError("应退出")
                except SystemExit as e:
                    assert "再跑同一条" in str(e.code), e.code
                assert not any(i.get("abs_tried") for i in jl_read(Path(d, "items.jsonl")) if rnd == 0 or i["key"].startswith("doi:"))
                OPENER.open = lambda req, timeout=60: orig(req) if req.full_url.startswith(ARXIV_API) else bad(req)
        for code, stops in ((400, False), (301, False), (403, True), (503, True)):  # 只和这一篇有关的状态码不挡后面；其余中断
            def bad_code(req, timeout=60, code=code):
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(b""))
            OPENER.open = bad_code
            try:
                get_item_text("https://api.crossref.org/works/10.1/x"); raise AssertionError(code)
            except ItemSkip:
                assert not stops, code
            except OAError:
                assert stops, code
        with tempfile.TemporaryDirectory() as d:  # 中间一篇出错：后面的照常补上；出错的不记查过
            urls = {k: f"https://proceedings.mlr.press/v1/{k}.html" for k in "abc"}
            Path(d, "items.jsonl").write_text("".join(json.dumps(i) + "\n" for i in
                [{"key": f"doi:10.1234/{k}", "doi": f"10.1234/{k}", "text": ""} for k in "abc"]
                + [{"key": f"web:{u}", "url": u, "text": ""} for u in urls.values()]))
            def mid_bad(req, timeout=60):
                u = req.full_url
                if u.endswith(("/b", "/b.html")):
                    raise urllib.error.HTTPError(u, 302, "x", {}, io.BytesIO(b""))
                return io.BytesIO(b'<div id="abstract">ok text</div>' if "mlr.press" in u else
                                  json.dumps({"message": {"abstract": "ok text"}}).encode())
            OPENER.open = mid_bad
            with contextlib.redirect_stderr(io.StringIO()):
                r = abs_run(d)
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            assert (r["filled"], r["item_errors"]) == (4, 2) and not any(i.get("abs_tried") for i in its.values()), (r, its)
        with tempfile.TemporaryDirectory() as d:  # arXiv 空批不挡后面的 Crossref，最后仍非 0 退出
            abs_dir(d); fa = FakeAbs()
            orig2 = fa.open
            OPENER.open = lambda req, timeout=60: (io.BytesIO(b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>')
                                                   if req.full_url.startswith(ARXIV_API) else orig2(req))
            try:
                abs_run(d); raise AssertionError("应退出")
            except SystemExit as e:
                assert "arXiv" in str(e.code), e.code
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            assert its["doi:10.1234/a"]["text"] and its["doi:10.1234/c"].get("abs_tried") and not its["arxiv:2601.00002"].get("abs_tried")
        # Exa 摘录不当摘要：判定、PMLR 链接
        X = lambda **k: {"key": "web:x", "first_path": "exa", "text": "snippet ... text", **k}
        assert exa_text(X()) and exa_text(X(citations=3)) and exa_text(X(text="y" * 2000))  # 没合并过元数据：多长都是 Exa 的
        assert not exa_text(X(citations=3, text="y" * 301)) and exa_text(X(citations=3, text="y" * 300))  # 合并过：≤300 才算
        assert not exa_text(X(text_src="arxiv")) and not exa_text(X(first_path="sem")) and not exa_text(X(text=" "))
        assert pmlr_url({"url": "https://proceedings.mlr.press/v1/sample23a/sample23a.pdf"}) == "https://proceedings.mlr.press/v1/sample23a.html"
        assert pmlr_url({"url": "https://proceedings.mlr.press/v2/sample25b.html"}) == "https://proceedings.mlr.press/v2/sample25b.html"
        assert pmlr_url({"url": "https://proceedings.mlr.press/v3/sample25c"}) == "https://proceedings.mlr.press/v3/sample25c.html"
        assert pmlr_url({"url": "https://proceedings.mlr.press/v1/sample23a/other.pdf"}) is None
        assert pmlr_url({"url": "https://evil.com/v2/sample25b.html"}) is None and pmlr_url({}) is None
        with tempfile.TemporaryDirectory() as d:  # 旧目录：Exa 摘录占着 text → list/mark/audit 当没摘要；abstracts 去补，补不到的不清空
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            AUTH = "Ann Sample, Robert Example, Jo Doe"
            E = lambda k, t, **kw: {"key": k, "first_path": "exa", "text": t, **kw}
            Path(d, "items.jsonl").write_text("".join(json.dumps(x) + "\n" for x in (
                E("web:https://proceedings.mlr.press/v2/sample25b.html", "First snippet of a page ... second snippet",
                  url="https://proceedings.mlr.press/v2/sample25b.html"),
                E("web:https://ieeexplore.ieee.org/document/1", "Another page snippet ... and its end part",
                  url="https://ieeexplore.ieee.org/document/1"),
                E("arxiv:2601.90007", AUTH, citations=0, oa_id="W1"),
                E("arxiv:2601.90008", "The opening words of some abstract ... the last words of it all"),
                E("arxiv:2601.00005", "Real OpenAlex abstract " * 20, citations=5),
                E("arxiv:2601.00006", "Short arXiv abstract.", citations=5, text_src="arxiv"),
                {"key": "oa:W7", "first_path": "citedby", "text": "Short real abstract."},
                E("web:https://proceedings.mlr.press/v1/sample23a/sample23a.pdf", "page chunk " * 150,
                  url="https://proceedings.mlr.press/v1/sample23a/sample23a.pdf"),
                E("arxiv:2601.00009", "Short OpenAlex abstract.", citations=3, hl="exa hl"))))  # 新格式：合并过、≤300
            jl_append(Path(d, "marks.jsonl"), [{"key": k, "relevance": 0, "note": "旧规则按文件打"}
                                               for k in ("web:https://proceedings.mlr.press/v2/sample25b.html", "arxiv:2601.90007", "arxiv:2601.90008")])
            def st_():
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_stats(argparse.Namespace(dir=d))
                return json.loads(o.getvalue())
            def ls_(text):
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_list(argparse.Namespace(dir=d, unmarked=False, min_rel=None, path=None, chars=0, text=text))
                return {r["key"]: r for r in map(json.loads, o.getvalue().splitlines())}
            assert (st_()["exa_text_in_text"], st_()["no_text_marked_unflagged"]) == (6, 3)  # 摘录按没摘要数
            assert sorted(ls_("yes")) == ["arxiv:2601.00005", "arxiv:2601.00006", "oa:W7"]
            with contextlib.redirect_stdout(io.StringIO()) as o:  # 复打不抽摘录：打过分的 3 篇都是摘录
                cmd_audit(argparse.Namespace(dir=d, frac=0.05, min=30))
            assert json.loads(o.getvalue())["pool"] == 0
            no = ls_("no")
            assert no["arxiv:2601.90007"]["text"] == "" and no["arxiv:2601.90007"]["hl"] == AUTH and len(no) == 6
            assert no["arxiv:2601.00009"]["hl"] == "Short OpenAlex abstract. … exa hl" and "notabs" not in no["arxiv:2601.00009"]  # 原文本和摘录都给
            Path(d, "m.jsonl").write_text(json.dumps({"key": "arxiv:2601.90008", "relevance": 2, "tail": "some abstract the last words of it all"}) + "\n")
            for tgt, rel, note, word in ((str(Path(d, "m.jsonl")), None, "", "没有摘要"), ("arxiv:2601.90008", 2, "x", "[仅标题]")):
                try:  # 摘录的末尾能抄出来，tail 门挡不住；按没摘要拒收
                    cmd_mark(argparse.Namespace(dir=d, target=tgt, relevance=rel, note=note, audit=False)); raise AssertionError(tgt)
                except SystemExit as e:
                    assert word in str(e.code), e.code
            def op(req, timeout=60):
                u = req.full_url
                if u.startswith(ARXIV_API):
                    return io.BytesIO(('<feed xmlns="http://www.w3.org/2005/Atom">'
                        '<entry><id>http://arxiv.org/abs/2601.90007v1</id><summary>' + AUTH + '</summary>'
                        + "".join(f"<author><name>{n.strip()}</name></author>" for n in AUTH.split(",")) + '</entry>'
                        '<entry><id>http://arxiv.org/abs/2601.90008v1</id><summary>A small controller may reach several goals.</summary>'
                        '<author><name>Sam Placeholder</name></author></entry></feed>').encode())
                if "sample25b" in u:
                    return io.BytesIO(b'<html><div id="abstract" class="abstract">\n Ranking &amp; <b>long</b> lists.\n</div></html>')
                if "sample23a.html" in u:
                    return io.BytesIO(b"<html>no abstract block</html>")
                raise AssertionError(u)
            OPENER.open = op
            assert abs_run(d) == {"to_ask": 6, "arxiv_asked": 3, "crossref_asked": 0, "pmlr_asked": 2, "filled": 2,
                                  "still_empty": 4, "not_asked": 1, "item_errors": 0}
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            f = its["web:https://proceedings.mlr.press/v2/sample25b.html"]
            assert (f["text"], f["text_src"]) == ("Ranking & long lists.", "pmlr") and not exa_text(f)
            assert (its["arxiv:2601.90008"]["text"], its["arxiv:2601.90008"]["text_src"]) == ("A small controller may reach several goals.", "arxiv")
            a9 = its["arxiv:2601.90007"]  # arXiv 也只给作者名：不收，记查过
            assert (a9["text"], bool(a9.get("abs_tried")), "text_src" in a9, abstract_of(a9)) == (AUTH, True, False, "")  # 留着，照样当没摘要
            assert its["arxiv:2601.00009"]["text"] == "Short OpenAlex abstract." and its["arxiv:2601.00009"].get("abs_tried")  # 没补到也不清空
            assert "abs_tried" not in its["web:https://ieeexplore.ieee.org/document/1"]
            assert its["web:https://proceedings.mlr.press/v1/sample23a/sample23a.pdf"].get("abs_tried")
            assert [its[k]["text"] for k in ("arxiv:2601.00005", "arxiv:2601.00006", "oa:W7")] == \
                ["Real OpenAlex abstract " * 20, "Short arXiv abstract.", "Short real abstract."]  # 不是 Exa 摘录的不动
            st = st_()
            assert (st["exa_text_in_text"], st["no_text_marked_unflagged"], st["refill_to_score"]) == (4, 1, 2), st  # 补到的 2 篇不再算
            assert abs_run(d)["to_ask"] == 1  # 再跑：只剩没编号的 IEEE；查过的不再查
        with tempfile.TemporaryDirectory() as d:  # 打分者报 notabs：不写分数、记指纹、按没摘要走；补到新文本（含同一段）后失效
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            AUTHS = "Ann Sample, Robert Example, Jo Doe, Sam Placeholder, Kim Nobody, Lee Someone"
            REAL = "We study how readers find related papers and show that our method works well until the very end."
            Path(d, "items.jsonl").write_text("".join(json.dumps(x) + "\n" for x in (
                {"key": "arxiv:2501.90003", "first_path": "coupling", "citations": 1, "text": AUTHS},
                {"key": "oa:W2", "first_path": "sem", "citations": 1, "text": "Second " + REAL},
                {"key": "doi:10.1234/p", "first_path": "ref", "citations": 1, "text": " , ", "doi": "10.1234/p"},
                {"key": "arxiv:2601.00031", "first_path": "citedby", "citations": 1, "text": REAL},
                {"key": "arxiv:2601.00032", "first_path": "citedby", "citations": 1, "text": "Filled " + REAL, "text_src": "arxiv"})))
            its_ = lambda: {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            def mkf(rows, **kw):
                Path(d, "m.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_mark(argparse.Namespace(dir=d, target=str(Path(d, "m.jsonl")), relevance=None, note="", **{"audit": False, **kw}))
                return json.loads(o.getvalue())
            def rej(rows, word):
                try:
                    mkf(rows); raise AssertionError(rows)
                except SystemExit as e:
                    assert word in str(e.code), e.code
            def st_():
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_stats(argparse.Namespace(dir=d))
                return json.loads(o.getvalue())
            def ls_(**kw):
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_list(argparse.Namespace(**{**dict(dir=d, unmarked=False, min_rel=None, path=None, chars=0, text="any"), **kw}))
                return {r["key"]: r for r in map(json.loads, o.getvalue().splitlines())}
            assert abstract_of(its_()["doi:10.1234/p"]) == "" and not tail_ok(abstract_of(its_()["doi:10.1234/p"]) or "x", "")  # 只有标点：当没摘要
            assert st_()["notabs"] == 0
            T = lambda k: " ".join(clean(its_()[k]["text"]).split()[-12:])
            NA = [{"key": "arxiv:2501.90003", "relevance": 0, "notabs": True, "tail": T("arxiv:2501.90003")},
                  {"key": "oa:W2", "relevance": 2, "tail": T("oa:W2")},
                  {"key": "arxiv:2601.00031", "relevance": 1, "notabs": True, "tail": T("arxiv:2601.00031")},
                  {"key": "arxiv:2601.00032", "relevance": 1, "notabs": True, "tail": T("arxiv:2601.00032")}]
            assert mkf(NA) == {"marked": 1, "changed": 0, "notabs": 3}
            assert [m["key"] for m in jl_read(Path(d, "marks.jsonl"))] == ["oa:W2"]  # notabs 行不写分数
            it = its_()
            assert it["arxiv:2501.90003"]["notabs"] == text_fp(AUTHS) and "abs_tried" not in it["arxiv:2501.90003"]
            assert it["arxiv:2601.00032"].get("abs_tried")  # 补来的那段被报：不再去取同一段
            assert mkf(NA) == {"marked": 1, "changed": 0, "notabs": 3}  # 同一文件重跑不被已写的标记挡住
            assert st_()["notabs"] == 3
            assert sorted(ls_(text="yes")) == ["oa:W2"]
            no = ls_(text="no")
            assert sorted(no) == ["arxiv:2501.90003", "arxiv:2601.00031", "arxiv:2601.00032", "doi:10.1234/p"]
            assert no["arxiv:2501.90003"]["notabs"] is True and no["arxiv:2501.90003"]["hl"] == AUTHS and "notabs" not in no["doi:10.1234/p"]
            rej([{"key": "doi:10.1234/p", "relevance": 0, "notabs": True, "tail": ""}], "没有摘要")  # 只有标点：报 notabs 也拒
            rej([{"key": "arxiv:2501.90003", "relevance": 0, "tail": T("arxiv:2501.90003")}], "没有摘要")  # 已报过、不带 notabs：按没摘要拒
            rej([{"key": "oa:W2", "relevance": 0, "notabs": True, "tail": "until the end"}], "tail")  # notabs 行也要读完
            for v in ("true", 1):  # 写错的 notabs 整批拒收，不当普通行把按标题给的分写进去
                rej([{"key": "arxiv:2501.90003", "relevance": 3, "notabs": v, "tail": T("arxiv:2501.90003")}], "不合法")
            NEW = "ExampleBench is a benchmark for text summaries that we evaluate across many models in this paper."
            def op(req, timeout=60):
                u = req.full_url
                if u.startswith(ARXIV_API):
                    return io.BytesIO(('<feed xmlns="http://www.w3.org/2005/Atom">'
                        f'<entry><id>http://arxiv.org/abs/2501.90003v1</id><summary>{NEW}</summary></entry>'
                        f'<entry><id>http://arxiv.org/abs/2601.00031v1</id><summary>{REAL}</summary></entry></feed>').encode())
                raise urllib.error.HTTPError(u, 404, "nf", {}, io.BytesIO(b""))
            OPENER.open = op
            assert abs_run(d) == {"to_ask": 3, "arxiv_asked": 2, "crossref_asked": 1, "pmlr_asked": 0, "filled": 2,
                                  "still_empty": 1, "not_asked": 0, "item_errors": 0}  # 00032 记过 abs_tried，不再问
            it = its_()
            assert (it["arxiv:2501.90003"]["text"], it["arxiv:2501.90003"]["notabs"]) == (NEW, "refilled")
            assert it["arxiv:2601.00031"]["text"] == REAL and abstract_of(it["arxiv:2601.00031"]) == REAL  # 补回同一段：标记也失效
            assert sorted(refill_keys(d)) == ["arxiv:2501.90003", "arxiv:2601.00031"] and st_()["notabs"] == 1
            assert st_()["notabs_reported"] == 3 and "notabs" not in ls_(refill=True)["arxiv:2501.90003"]  # 只标当前有效的
            assert mkf([{"key": "arxiv:2601.00031", "relevance": 1, "notabs": True, "tail": T("arxiv:2601.00031")}])["notabs"] == 1
            it = its_()  # 补来的又被报：新指纹加 abs_tried，不再列、不再问
            assert it["arxiv:2601.00031"].get("abs_tried") and sorted(refill_keys(d)) == ["arxiv:2501.90003"]
            assert abs_run(d)["to_ask"] == 0
            Path(d, "audit.jsonl").write_text(json.dumps({"key": "oa:W2"}) + "\n")  # 复打里报 notabs：记指纹，不进 audit_marks
            try:  # 不在 audit.jsonl 里的 notabs 行，--audit 也拒收
                mkf([{"key": "arxiv:2601.00032", "relevance": 0, "notabs": True, "tail": T("arxiv:2601.00032")}], audit=True); raise AssertionError
            except SystemExit as e:
                assert "audit.jsonl" in str(e.code), e.code
            assert mkf([{"key": "oa:W2", "relevance": 3, "notabs": True, "tail": T("oa:W2")}], audit=True) == {"audit_marked": 0, "notabs": 1}
            assert jl_read(Path(d, "audit_marks.jsonl")) == [] and notabs_now(its_()["oa:W2"])
            patch_items(d, {"oa:W2": lambda i: {**i, "text": "Merged " + REAL}})  # expand 的 merge_meta 换了 text：指纹对不上，标记失效
            assert abstract_of(its_()["oa:W2"]) == "Merged " + REAL and its_()["oa:W2"]["notabs"] != "refilled"
        with tempfile.TemporaryDirectory() as d:  # 补到摘要前凭标题打过分的，lx list --refill 列出来；按文件重打后不再列
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            abs_dir(d)
            jl_append(Path(d, "marks.jsonl"), [{"key": "arxiv:2601.00001", "relevance": 0, "note": "无摘要"},
                                               {"key": "doi:10.1234/b", "relevance": 1, "note": "无摘要"}])
            def stats_():
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_stats(argparse.Namespace(dir=d))
                return json.loads(o.getvalue())
            assert stats_()["no_text_marked_unflagged"] == 2 and stats_()["refill_to_score"] == 0
            FakeAbs(); abs_run(d)
            st2 = stats_()
            assert (st2["no_text_marked_unflagged"], st2["refill_to_score"]) == (1, 1), st2  # 00001 补到了：不再算无摘要，但要重打
            def lst(**kw):
                with contextlib.redirect_stdout(io.StringIO()) as o:
                    cmd_list(argparse.Namespace(**{**dict(dir=d, unmarked=False, min_rel=None, path=None, chars=0, text="any"), **kw}))
                return [json.loads(l) for l in o.getvalue().splitlines()]
            assert [r["key"] for r in lst(refill=True)] == ["arxiv:2601.00001"] and lst(refill=True)[0]["text"] == "We study retries."
            patch_items(d, {"arxiv:2601.00001": lambda i: {**i, "first_path": "seed"}})  # 种子补到摘要也不重打
            assert lst(refill=True) == []
            patch_items(d, {"arxiv:2601.00001": lambda i: {k: v for k, v in i.items() if k != "first_path"}})
            Path(d, "m.jsonl").write_text(json.dumps({"key": "arxiv:2601.00001", "relevance": 2, "note": "x", "tail": "We study retries."}) + "\n")
            with contextlib.redirect_stdout(io.StringIO()) as o:
                cmd_mark(argparse.Namespace(dir=d, target=str(Path(d, "m.jsonl")), relevance=None, note="", audit=False))
            assert json.loads(o.getvalue()) == {"marked": 1, "changed": 1} and stats_()["refill_to_score"] == 0
            with contextlib.redirect_stdout(io.StringIO()):  # [仅标题] 的计数；种子不算「没标 [仅标题]」
                cmd_mark(argparse.Namespace(dir=d, target="doi:10.1234/b", relevance=1, note="[仅标题] 背景", audit=False))
            jl_append(Path(d, "items.jsonl"), [{"key": "doi:10.9999/s", "first_path": "seed"}])
            jl_append(Path(d, "marks.jsonl"), [{"key": "doi:10.9999/s", "relevance": 3, "note": "种子"}])
            st3 = stats_()
            assert (st3["no_text_marked_unflagged"], st3["title_only_marked"]) == (0, 1), st3
        with tempfile.TemporaryDirectory() as d:  # 复打抽样：100 篇抽 5 篇，和分数无关；全分歧进 review；主分按复打入库时记；防呆
            Path(d, "items.jsonl").write_text("".join(json.dumps({"key": f"p:{n}", "first_path": "exa" if n % 2 else "citedby", "citations": 1,
                                                                  "text": f"paper number {n} " + "filler " * 45 + "studies a long enough abstract text"}) + "\n"
                                                      for n in range(100)))
            Path(d, "marks.jsonl").write_text("".join(json.dumps({"key": f"p:{n}", "relevance": n % 4}) + "\n" for n in range(100)))
            def pick():
                with contextlib.redirect_stdout(io.StringIO()):
                    cmd_audit(argparse.Namespace(dir=d, frac=0.05, min=2))
                return [json.loads(l)["key"] for l in open(Path(d, "audit.jsonl"))]
            k1 = pick()
            jl_append(Path(d, "marks.jsonl"), [{"key": f"p:{n}", "relevance": 3 - n % 4} for n in range(100)])
            assert len(k1) == 5 and pick() == k1  # 盲：改了分数，抽到的不变
            jl_append(Path(d, "marks.jsonl"), [{"key": k1[0], "relevance": 0}])  # 第一篇主分 0、复打给 1：0↔1 也要进复核
            prim = marks_of(d)
            rows_ = [{"key": k, "relevance": (prim[k] + (1 if i == 0 else 0)) % 4, "tail": "studies a long enough abstract text"} for i, k in enumerate(k1)]
            Path(d, "a.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows_))
            try:  # 忘了 --audit：整批都在 audit.jsonl 里，拒收
                with contextlib.redirect_stdout(io.StringIO()):
                    cmd_mark(argparse.Namespace(dir=d, target=str(Path(d, "a.jsonl")), relevance=None, note="", audit=False))
                raise AssertionError("应拒收")
            except SystemExit as e:
                assert "--audit" in str(e.code), e.code
            stray = [k for k in prim if k not in k1][0]
            Path(d, "b.jsonl").write_text(json.dumps({"key": stray, "relevance": 1, "tail": "studies a long enough abstract text"}) + "\n")
            try:  # 复打只收抽到的样本
                with contextlib.redirect_stdout(io.StringIO()):
                    cmd_mark(argparse.Namespace(dir=d, target=str(Path(d, "b.jsonl")), relevance=None, note="", audit=True))
                raise AssertionError("应拒收")
            except SystemExit as e:
                assert "audit.jsonl" in str(e.code), e.code
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_mark(argparse.Namespace(dir=d, target=str(Path(d, "a.jsonl")), relevance=None, note="", audit=True))
            st = audit_stats(d)
            assert (st["n"], st["agree"], st["review"]) == (5, 0.8, [k1[0]]), st  # 差 1 分（含 0↔1）也进复核
            jl_append(Path(d, "marks.jsonl"), [{"key": k1[0], "relevance": rows_[0]["relevance"]}])  # 复核改了主分
            assert audit_stats(d) == st  # 一致率按复打入库那一刻的主分算，复核后不变
            jl_append(Path(d, "items.jsonl"), [{"key": "seed:1", "first_path": "seed", "text": "seed text"}])
            with contextlib.redirect_stdout(io.StringIO()) as o:  # --base 只列 base、不列种子
                cmd_list(argparse.Namespace(dir=d, unmarked=False, min_rel=None, path=None, chars=10, text="any", base=True))
            assert len(o.getvalue().splitlines()) == 50 and all(len(json.loads(l)["text"]) == 10 for l in o.getvalue().splitlines())
        with tempfile.TemporaryDirectory() as d:  # seed：第一个请求就失败，stdout 照样报 retry_needed
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            FakeOA([], fail={1: err(500, {"error": "x"})})
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                try:
                    cmd_seed(argparse.Namespace(dir=d, ids=["2601.00031", "W123"], file=None, no_mark=False))
                    raise AssertionError("应抛出")
                except OAError:
                    pass
            assert json.loads(out.getvalue())["retry_needed"], out.getvalue()
            assert not Path(d, "items.jsonl").exists() or Path(d, "items.jsonl").read_text() == ""
        # 11. lx rank：U（base 不进；core 或「耦合 k≥2 且命中关键词」）、特征（手算）、逻辑回归、前 N + 抽检、两个输出文件、冻结与重排
        mm = {"features": list(FEATS), "mean": [0.5] * 14, "scale": [2.0] * 14, "coef": [0.0] * 14, "intercept": 0.25}
        mm["coef"][FEATS.index("kw")], mm["coef"][FEATS.index("semcnt")] = 1.5, -0.5
        xx = [0.5] * 14
        xx[FEATS.index("kw")], xx[FEATS.index("semcnt")] = 1.0, 4.5
        assert abs(lr_logit(mm, xx) + 0.375) < 1e-12, lr_logit(mm, xx)  # 0.25 + 1.5 ×（1 − 0.5）/ 2 − 0.5 ×（4.5 − 0.5）/ 2
        assert abs(sigmoid(-0.375) - 0.40733340004) < 1e-9 and abs(sigmoid(2) - 0.88079707798) < 1e-9
        assert sigmoid(-1000) == 0.0 and sigmoid(1000) == 1.0  # 两端不溢出
        good = rank_model()
        assert good["features"] == list(FEATS)  # 随 skill 发的模型：特征名和顺序对得上
        with tempfile.TemporaryDirectory() as d:  # 模型文件和特征列表对不上、系数少一个、标准差为 0：拒绝排序
            g["SCRIPTS"] = Path(d)
            for bad in ({**good, "features": good["features"][::-1]}, {**good, "coef": good["coef"][:-1]},
                        {**good, "scale": [0.0] * 14}, {**good, "intercept": float("nan")}):
                Path(d, "rank_model.json").write_text(json.dumps(bad))
                try:
                    rank_model(); raise AssertionError(f"应拒绝坏模型 {list(bad)}")
                except SystemExit:
                    pass
            g["SCRIPTS"] = saved["SCRIPTS"]
        g["rank_model"] = lambda: {**mm, "mean": [0.0] * 14, "scale": [1.0] * 14, "intercept": 0.0,
                                   "coef": [float(n == "maxsim") for n in FEATS]}  # 线性分 = maxsim：名次由下面的假向量特征定
        RX_, NF = "automated", 12
        I = lambda k, t, x="plain filler abstract", p="citedby", **kw: {"key": k, "title": t, "text": x, "first_path": p, **kw}
        idr = lambda k, t, doi=None, oid=None: {"key": k, "doi": doi, "title": t, "oa_id": oid}
        U_ORDER = ["arxiv:2602.00001", "doi:10.1/c2", "arxiv:2602.00003", "arxiv:2602.00004", "oa:W501", "oa:W502", "oa:W900"] + \
            [f"arxiv:2603.{n:05d}" for n in range(NF)] + ["arxiv:2604.00001"]
        def mk_rank(d, marks_=()):
            Path(d, "budget.json").write_text(json.dumps({"exa_max_calls": 0, "topic": "t"}))
            jl_append(Path(d, "items.jsonl"), [
                I("arxiv:2601.00001", "Seed One", "automated assistant", "seed"), I("arxiv:2601.00002", "Seed Two", "", "seed"),
                I("web:https://dl.acm.org/x", "Exa Web", "exa snip", "exa"),  # 3 分、OpenAlex 没收录：照样是锚点；种子行 not_in_oa；text 是旧式 Exa 摘录
                I("arxiv:2601.00004", "Exa Low", "automated", "myexa"),     # lx exa --path myexa 带回的：也是 base（1 分，不当锚点）
                I("arxiv:2602.00001", "C1 cited", "x"), I("doi:10.1/c2", "C2 sem hit", "automated agent", "sem", doi="10.1/c2"),
                I("arxiv:2602.00003", "C3 everywhere", " , ", "sem"), I("arxiv:2602.00004", "C4 recent", " . ", "sem_recent"),  # 只有标点：当没摘要
                I("oa:W501", "R1 ref", "", "ref"), I("oa:W502", "L1 related", "", "related"),
                I("s2:" + "e" * 40, "Old unreached", "automated", "similar"),  # 旧目录的条目，新来源都没碰到：不进 U（关键词命中也不进）
                I("oa:W900", "Ж", "", "citedby")] +                            # 身份键为空：靠 key 和被引对上，进 U
                [I(f"arxiv:2603.{n:05d}", f"Filler {n}") for n in range(NF)])
            jl_append(Path(d, "queries.jsonl"), [{"source": "exa", "path": "myexa", "query": "q", "returned": 1, "new": 1}])
            jl_append(Path(d, "marks.jsonl"), [{"key": k, "relevance": v} for k, v in
                                               [("arxiv:2601.00001", 3), ("arxiv:2601.00002", 3), ("web:https://dl.acm.org/x", 3),
                                                ("arxiv:2601.00004", 1)] + list(marks_)])
            s1 = {"page": "arxiv:2601.00001", "dir": "oa_seed", "versions": ["W1"], "primary_refs": ["W501"],
                  "citedby": [idr("arxiv:2602.00001", "C1 cited"), idr("oa:W900", "Ж", oid="W900"),
                              idr("arxiv:2601.00004", "Exa Low")] +  # base 的条目被来源碰到也不进 U
                             [idr(f"arxiv:2603.{n:05d}", f"Filler {n}") for n in range(NF)],
                  "sem": [idr("oa:W777", "C2 sem hit", doi="10.1/C2"), idr("arxiv:2602.00003", "C3 everywhere")],  # key 不同、DOI 相同
                  "sem_recent": [idr("arxiv:2602.00003", "C3 everywhere")] * 2}  # 同一次查询里重复：只算 1
            s2 = {"page": "arxiv:2601.00002", "dir": "oa_seed", "versions": ["W2"], "primary_refs": ["W501", "W502"], "citedby": [],
                  "sem": [idr("arxiv:2602.00003", "C3 Everywhere!")],  # 标题写法不同、arXiv 号相同：同一身份
                  "sem_recent": [idr("arxiv:2602.00003", "C3 everywhere"), idr("arxiv:2602.00004", "C4 recent")]}
            s3 = {"page": "web:https://dl.acm.org/x", "dir": "oa_seed", "not_in_oa": True}
            jl_append(Path(d, "paper_links.jsonl"), [s1, s2, s3, {
                "page": "*", "dir": "oa_global", "seeds": [s1["page"], s2["page"], s3["page"]], "min_co": 2,
                "ref": [idr("oa:W501", "R1 ref", oid="W501")], "related": [idr("oa:W502", "L1 related", oid="W502")]}])
            C = lambda k, t, x, n: {"key": k, "title": t, "text": x, "doi": None, "oa_id": "W" + k[-3:], "citations": 0, "k": n}
            jl_append(Path(d, "coupling_cands.jsonl"), [
                C("arxiv:2604.00001", "K1 coupled", "about automated help", 3),  # k≥2、命中关键词：入库、进 U
                C("arxiv:2604.00002", "K2 coupled", "unrelated", 2),             # 没命中：不入库
                C("arxiv:2604.00003", "K3 automated", "", 1),                    # k=1：不入库
                C("arxiv:2602.00004", "C4 recent", "", 2), C("arxiv:2602.00001", "C1 cited", "", 1),  # 库内条目的 k
                C("arxiv:2602.00004", "C4 recent", "", 1)])                      # 同一身份取最大
            write_json(Path(d, "coupling_state.json"), {"sig": coupling_pool([s1, s2, s3], Y)[1], "done": True})
            write_json(Path(d, "meta_state.json"), {"done": True})
        VF = {k: [1 - n / 100, 0.5, 0.4, n] for n, k in enumerate(U_ORDER)}  # 假向量特征：maxsim 按 U 的顺序递减
        def fake_sp(d, anchors, urows):
            assert anchors == [("arxiv:2601.00001", "Seed One [SEP] automated assistant"), ("arxiv:2601.00002", "Seed Two [SEP] "),
                               ("web:https://dl.acm.org/x", "Exa Web [SEP] exa snip")], anchors  # 旧目录的摘录仍进锚点向量
            return [VF.get(k, [0.0, 0.0, 0.0, 99]) for k, _ in urows]  # 不该进 U 的条目也给个值：让 U 的断言来报
        g["specter2_feats"], g["specter2_cmd"] = fake_sp, (lambda: [])  # 装没装好的检查另测（本段最后）
        rk = lambda d, **kw: argparse.Namespace(**{**dict(dir=d, match=RX_, n=8, sample=3, rerank=False), **kw})
        def rank_out(d, **kw):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                cmd_rank(rk(d, **kw))
            return json.loads(out.getvalue()), json.loads(Path(d, "rank_meta.json").read_text()), \
                [json.loads(l) for l in Path(d, "rank.jsonl").read_text().splitlines()]
        def refused(d, why, **kw):
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    cmd_rank(rk(d, **kw)); raise AssertionError(f"应拒绝：{why}")
                except SystemExit as e:
                    return str(e.code)
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as d2:
            mk_rank(d)
            summ, meta, todo = rank_out(d)
            rows = {r["key"]: r for r in meta["rows"]}
            assert [r["key"] for r in meta["rows"]] == U_ORDER, [r["key"] for r in meta["rows"]]  # U 的成员和名次（base、没碰到的不进）
            assert [r["rank"] for r in meta["rows"]] == list(range(1, 21)) and summ["U"] == 20 and summ["coupling_new_items"] == 1
            its = {i["key"]: i for i in jl_read(Path(d, "items.jsonl"))}
            assert its["arxiv:2604.00001"]["first_path"] == "coupling" and "k" not in its["arxiv:2604.00001"]
            assert "arxiv:2604.00002" not in its and "arxiv:2604.00003" not in its  # 没命中、k=1 的不入库
            F = lambda k: dict(zip(FEATS, rows[k]["feat"]))
            z0 = dict.fromkeys(FEATS, 0.0)
            want = {"arxiv:2602.00003": {"oa_sem": 1, "sem_recent": 1, "core": 1, "semcnt": 4},  # 两个种子 × 两次查询
                    "arxiv:2602.00004": {"sem_recent": 1, "core": 1, "semcnt": 1, "coupling": 1, "logk": math.log1p(2)},
                    "arxiv:2604.00001": {"kw": 1, "coupling": 1, "logk": math.log1p(3)},  # 只靠耦合进 U：core 0
                    "doi:10.1/c2": {"oa_sem": 1, "core": 1, "semcnt": 1, "kw": 1},  # key 不同、DOI 大小写不同：同一身份
                    "arxiv:2602.00001": {"oa_cit200": 1, "core": 1, "logk": math.log1p(1)},  # k=1 也算进 logk，但不算耦合标记
                    "oa:W900": {"oa_cit200": 1, "core": 1}, "oa:W501": {"oa_ref": 1, "core": 1}, "oa:W502": {"oa_rel": 1, "core": 1}}
            for k, w in want.items():
                n = U_ORDER.index(k)
                exp = {**z0, **{f: float(v) for f, v in w.items()}, "maxsim": 1 - n / 100, "top3": 0.5, "top10": 0.4,
                       "logminrank": math.log1p(n)}
                assert all(abs(F(k)[f] - exp[f]) < 1e-12 for f in FEATS), (k, F(k), exp)
            assert abs(rows["arxiv:2602.00003"]["score"] - sigmoid(0.98)) < 1e-12  # 模型分 = sigmoid(线性分)
            top, smp = U_ORDER[:8], [r["key"] for r in meta["rows"] if r["sample"]]
            assert len(smp) == 3 and set(smp) <= set(U_ORDER[8:]) and meta["sample_population"] == 12, smp  # 只从名次 N 之后抽
            notext = [json.loads(l)["key"] for l in open(Path(d, "rank_notext.jsonl"))]  # 没有摘要的不进打分清单，单列给主代理
            assert {r["key"] for r in todo} | set(notext) == set(top + smp) and not {r["key"] for r in todo} & set(notext), (todo, notext)
            assert summ["to_score"] == len(todo) and summ["no_text_for_main"] == len(notext) > 0 and len(todo) + len(notext) == 11
            assert all(r["text"] for r in todo)
            assert all(set(r) == {"key", "title", "text", "year", "cites"} for r in todo), todo[0]  # 不带名次、分数、sim、nearest、抽检标记
            assert [r["key"] for r in todo] != [k for k in U_ORDER if k in {r["key"] for r in todo}], todo  # 打乱了，不按名次
            assert (meta["N"], meta["sample_n"], meta["regex"], meta["rerank"], meta["seeds"]) == (8, 3, RX_, False, RANK_SEEDS)
            assert meta["anchors"] == ["arxiv:2601.00001", "arxiv:2601.00002", "web:https://dl.acm.org/x"]
            assert summ["anchors_no_abstract"] == 2  # Seed Two 只凭标题；Exa Web 的 text 是摘录，也算没摘要
            assert meta["skipped_seeds"] == ["web:https://dl.acm.org/x"] and meta["scored_at_freeze"] == sorted(
                ["arxiv:2601.00001", "arxiv:2601.00002", "web:https://dl.acm.org/x", "arxiv:2601.00004"])
            mk_rank(d2)  # 种子固定：另一个目录同样的输入，名次、抽检、打乱后的清单都一样
            _, meta2, todo2 = rank_out(d2)
            assert [(r["key"], r["sample"]) for r in meta2["rows"]] == [(r["key"], r["sample"]) for r in meta["rows"]] and todo2 == todo
            # 第二次 rank：拒绝，已有排序一个字节都不变
            before = (Path(d, "rank_meta.json").read_bytes(), Path(d, "rank.jsonl").read_bytes())
            assert "--rerank" in refused(d, "已冻结")
            assert (Path(d, "rank_meta.json").read_bytes(), Path(d, "rank.jsonl").read_bytes()) == before
            # lx stats：名次段、抽检估计、冻结后才入库的候选、冻结时没分数后来 ≥2 分的
            jl_append(Path(d, "marks.jsonl"), [{"key": k, "relevance": v} for k, v in
                                               (("arxiv:2602.00003", 3), ("arxiv:2602.00004", 2), (U_ORDER[7], 2),
                                                (smp[0], 3), (smp[1], 1), (U_ORDER[9 if smp[0] != U_ORDER[9] else 10], 2))])
            record(d, "citedby", "q", [{"key": "arxiv:2605.00001", "title": "After freeze"}])  # 冻结后才入库
            record(d, "seed", "q", [{"key": "arxiv:2605.00002", "title": "New seed"}])         # base：不算候选
            g["RANK_SEG"] = 3
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_stats(argparse.Namespace(dir=d))
            g["RANK_SEG"] = 1000
            rs = json.loads(out.getvalue())["rank"]
            sg = rs["segments"]
            assert list(sg) == ["1-3", "4-6", "7-8", "sample", "rest"], list(sg)
            assert (sg["1-3"]["rel3"], sg["1-3"]["rel2"], sg["4-6"]["rel2"], sg["7-8"]["rel2"], sg["7-8"]["unscored"]) == (1, 0, 1, 1, 1), sg
            assert sg["1-3"]["new_rel2plus"] == 1 and sg["sample"]["new_rel2plus"] == 1 and sg["rest"]["rel2"] == 1, sg
            assert rs["sample"] == {"drawn": 3, "scored": 2, "rel2plus": 1, "rel3": 1, "population": 12, "remaining": 9,
                                    "est_rel2plus_remaining": 4.5, "est_rel3_remaining": 4.5}, rs["sample"]
            # 不在冻结的 U、也不是 base 的库内条目：冻结后入库的 1 条，加旧目录里新来源没碰到的「Old unreached」1 条
            assert rs["after_freeze_candidates"] == 2 and rs["rerank"] is False, rs
            # --rerank：会改（新打分的不再进清单、抽检重抽），旧记录备份，新的记下重排过
            summ, meta3, todo3 = rank_out(d, rerank=True)
            assert meta3["rerank"] is True and meta3["rerank_history"] == [meta["frozen_at"]] and summ["rerank"] is True
            assert len(list(Path(d).glob("rank_meta.before-rerank-*.json"))) == 1 and todo3 != todo
            assert "arxiv:2602.00003" not in {r["key"] for r in todo3} and "arxiv:2602.00003" in meta3["scored_at_freeze"]
            rs = rank_stats(d, jl_read(Path(d, "items.jsonl")), marks_of(d))  # 重排时已有的分数都不算「冻结后新打出的」
            # 重排后仍不在 U 的库内非 base 条目：新来源都没碰到的「After freeze」和「Old unreached」
            assert sum(v["new_rel2plus"] for v in rs["segments"].values()) == 0 and rs["after_freeze_candidates"] == 2, rs
        with tempfile.TemporaryDirectory() as d:  # 已打过分的照样占名次、不进清单；抽检只从没打分的里抽
            mk_rank(d, [("doi:10.1/c2", 2)] + [(k, 1) for k in U_ORDER[8:17]])
            summ, meta, todo = rank_out(d)
            assert [r["key"] for r in meta["rows"]][:8] == U_ORDER[:8] and "doi:10.1/c2" not in {r["key"] for r in todo}
            assert sorted(r["key"] for r in meta["rows"] if r["sample"]) == sorted(U_ORDER[17:]) and meta["sample_population"] == 3
        with tempfile.TemporaryDirectory() as d:  # U 不到 N + 抽检：全部打分，没有抽检
            mk_rank(d)
            summ, meta, todo = rank_out(d, n=15, sample=10)
            assert meta["all_scored"] and not any(r["sample"] for r in meta["rows"]) and len(todo) + summ["no_text_for_main"] == 20 and summ["sample"] == 0
        for why, brk in (("还有没扩的种子", lambda d: jl_append(Path(d, "items.jsonl"), [I("arxiv:2601.00009", "New", "", "seed")])
                          or jl_append(Path(d, "marks.jsonl"), [{"key": "arxiv:2601.00009", "relevance": 3}])),
                         ("书目耦合没跑完", lambda d: write_json(Path(d, "coupling_state.json"), {
                             **json.loads(Path(d, "coupling_state.json").read_text()), "done": False})),
                         ("共同引用的解析不是按当前种子做的", lambda d: jl_append(Path(d, "paper_links.jsonl"), [{
                             "page": "*", "dir": "oa_global", "seeds": ["arxiv:2601.00001"], "ref": [], "related": []}])),
                         ("末轮补元数据没做完", lambda d: write_json(Path(d, "meta_state.json"), {"done": False})),
                         ("补元数据记录坏了", lambda d: Path(d, "meta_state.json").write_text("{truncated")),
                         ("没有补元数据记录（旧目录）", lambda d: Path(d, "meta_state.json").unlink())):
            with tempfile.TemporaryDirectory() as d:  # expand 没做完：拒绝，不写任何排序文件
                mk_rank(d)
                brk(d)
                g["specter2_feats"] = lambda d_, a_, u_: [VF.get(k, [0.0, 0.0, 0.0, 99]) for k, _ in u_]  # 不查锚点：只看拒不拒
                assert ("末轮补元数据" if "补元数据" in why else "expand 没做完") in refused(d, why), why
                assert not Path(d, "rank_meta.json").exists() and not Path(d, "rank.jsonl").exists()
        with tempfile.TemporaryDirectory() as d:  # 正则里的控制字符拒绝；stats 每段 4 个计数齐全；list 带名次段
            mk_rank(d)
            assert "空串" in refused(d, "空正则", match="") and "空串" in refused(d, "空分支", match="alpha|")
            assert "控制字符" in refused(d, "退格符", match="alpha|\x08beta\x08")
            summ, meta, todo = rank_out(d)
            rs = rank_stats(d, jl_read(Path(d, "items.jsonl")), marks_of(d))
            assert all(set(v) == {"rel3", "rel2", "unscored", "new_rel2plus"} for v in rs["segments"].values()), rs
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cmd_list(argparse.Namespace(dir=d, unmarked=False, min_rel=None, path=None, chars=10))
            segs = {r["key"]: r["seg"] for r in map(json.loads, out.getvalue().splitlines())}
            want = {r["key"]: seg_of(r, rank_top(meta)) for r in meta["rows"]}
            assert {k: segs[k] for k in want} == want and segs["arxiv:2601.00001"] is None, segs  # base 不在 U：null
            assert {"sample", "1-" + str(min(RANK_SEG, 8))} <= set(want.values()), want
        g["specter2_feats"], g["specter2_cmd"] = saved["specter2_feats"], saved["specter2_cmd"]
        env0 = os.environ.get("LX_SPECTER2_PY")
        try:  # 本地 SPECTER2 不可用：报清楚怎么装、退出，不退回别的排序，不写排序文件
            for py, msg in (("/nonexistent/python", "setup_specter2.sh"), ("/usr/bin/false", "计算失败")):
                with tempfile.TemporaryDirectory() as d:
                    mk_rank(d)
                    os.environ["LX_SPECTER2_PY"] = py
                    assert msg in refused(d, py), py
                    assert not Path(d, "rank_meta.json").exists() and not Path(d, "rank.jsonl").exists()
                    assert "arxiv:2604.00001" not in {i["key"] for i in jl_read(Path(d, "items.jsonl"))}  # 失败不留耦合候选
            for n_rows, bad in ((21, False), (19, False), (20, True), (20, False)):  # 子进程的约定：行数对不上、有 NaN 都退出
                with tempfile.TemporaryDirectory() as d:
                    mk_rank(d)
                    body = json.dumps({"feats": [[0.5, 0.5, 0.5, i] for i in range(n_rows)]})
                    fk = Path(d, "fakepy")  # 假解释器：把固定的结果写到第 4 个参数（out.json）
                    fk.write_text("#!/bin/sh\nprintf '%s' '" + (body.replace("0.5", "NaN", 1) if bad else body) + "' > \"$4\"\n")
                    fk.chmod(0o755)
                    os.environ["LX_SPECTER2_PY"] = str(fk)
                    if n_rows == 20 and not bad:
                        _, meta, _ = rank_out(d)
                        assert [r["key"] for r in meta["rows"]] == U_ORDER, meta["rows"][:3]  # 分数全一样：按 items 的顺序
                        assert not Path(d, "specter2_in.jsonl").exists() and not Path(d, "specter2_out.json").exists()
                    else:
                        assert "计算失败" in refused(d, (n_rows, bad)) and not Path(d, "rank_meta.json").exists()
        finally:
            os.environ.pop("LX_SPECTER2_PY", None) if env0 is None else os.environ.update(LX_SPECTER2_PY=env0)
        assert not leaked, f"自检漏了替身、真去联网：{leaked}"
    finally:
        g.update(saved)
        OPENER.open = real_open
    print("selftest ok")


def run(a):
    """执行子命令。OpenAlex 请求失败时（已做完的都已落盘；偶发 429 已在 oa_get 里重试过）报原因和怎么续跑，非 0 退出。"""
    if a.fn not in (cmd_init, cmd_selftest) and not Path(a.dir, "budget.json").is_file():
        sys.exit(f"不是运行目录：{a.dir}（没有 budget.json，先 lx init）")
    try:
        a.fn(a)
    except OAError as e:
        if e.daily or (e.wait or 0) > OA_MAX_WAIT:
            sys.exit(f"{e}\nOpenAlex {'当日额度用完' if e.daily else '要求等很久才能再请求（回包没说是当日额度）'}。已做完的部分已落盘；"
                     f"{oa_when(e)}之后再跑同一条命令，会从没做的接着做")
        sys.exit(f"{e}\nOpenAlex 请求失败（偶发 429 已重试 {len(OA_RETRY_WAITS)} 次仍失败，或别的错误不重试）。已做完的部分已落盘；再跑同一条命令会从没做的接着做")

def main():
    P = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    S = P.add_subparsers(dest="cmd", required=True)
    def sub(name, fn, *, d=True):
        s = S.add_parser(name); s.set_defaults(fn=fn)
        if d: s.add_argument("dir")
        return s
    s = sub("init", cmd_init); s.add_argument("--topic", required=True)
    s.add_argument("--exa-max-calls", type=int, default=DEFAULT_EXA_MAX)
    s = sub("exa", cmd_exa); s.add_argument("query"); s.add_argument("--path", default="exa")
    s.add_argument("--num", type=int, default=25); s.add_argument("--since", help="YYYY-MM-DD，硬性限定发布日期")
    s = sub("seed", cmd_seed)
    s.add_argument("ids", nargs="*", help="arXiv 编号或链接、DOI、OpenAlex W 号；带引号的完整标题（规范化后完全相同才收）")
    s.add_argument("--file", help="每行第一个字段是编号，# 开头的行跳过")
    s.add_argument("--no-mark", action="store_true", help="不自动给种子打 3 分")
    s = sub("expand", cmd_expand); s.add_argument("--min-rel", type=int, default=3)
    s.add_argument("--top", type=int, default=None, help="这次最多扩几个种子，其余留到下次（默认不限；书目耦合要等全部种子扩完才跑）")
    s.add_argument("--min-co", type=int, default=2, help="参考文献至少被几篇种子共同引用才保留")
    s.add_argument("--allow-derived", action="store_true", help="也从 expand 自己找来的论文出发（扩第二层，容易跑题）")
    s = sub("list", cmd_list); s.add_argument("--unmarked", action="store_true"); s.add_argument("--min-rel", type=int)
    s.add_argument("--path"); s.add_argument("--chars", type=int, default=500, help="摘要显示前几个字符；0 = 整段")
    s.add_argument("--text", choices=["any", "yes", "no"], default="any", help="只列有摘要（yes）或没有摘要（no）的条目")
    s.add_argument("--base", action="store_true", help="只列 base（Exa 带回的等；种子不列）")
    s.add_argument("--refill", action="store_true", help="只列 lx abstracts 补到摘要后要重打的（补之前凭标题打过分的、rank_notext 里的、报过 notabs 的）")
    s = sub("mark", cmd_mark); s.add_argument("target", help="条目 key，或每行一条标注的 JSONL 文件")
    s.add_argument("relevance", type=int, nargs="?", choices=[0, 1, 2, 3]); s.add_argument("--note", default="")
    s.add_argument("--audit", action="store_true", help="双盲复打的结果：写进 audit_marks.jsonl，不改主分数")
    sub("abstracts", cmd_abstracts)
    s = sub("audit", cmd_audit); s.add_argument("--frac", type=float, default=0.05); s.add_argument("--min", type=int, default=30)
    s = sub("handoff", cmd_handoff); s.add_argument("--min-rel", type=int, default=3)
    s = sub("rank", cmd_rank)
    s.add_argument("--match", required=True, help="关键词正则（不分大小写），按研究问题的关键说法写，匹配标题和摘要；写进 rank_meta.json")
    s.add_argument("-n", type=int, default=RANK_N, help="给排序前几篇打分")
    s.add_argument("--sample", type=int, default=RANK_SAMPLE, help="从名次 N 之后、还没打分的里抽几篇抽检")
    s.add_argument("--rerank", action="store_true", help="已冻结时也重排（换掉前 N 名和抽检，旧记录备份；报告要写明）")
    sub("stats", cmd_stats)
    sub("selftest", cmd_selftest, d=False)
    run(P.parse_args())

if __name__ == "__main__":
    main()
