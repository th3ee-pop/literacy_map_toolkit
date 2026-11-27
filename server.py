#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地服务：提供图谱页面（只开放 app/ 目录）和"AI 解读"接口。

用法：python3 server.py [--port 8765]
密钥：在项目根目录建 .env，写入 DEEPSEEK_API_KEY=...（参见 .env.example）。
      密钥只在本机的这个进程里使用，不会发给浏览器。

接口：
  GET  /api/status  → {"server": true, "ai": 是否已配置密钥, "model": 模型名}
  POST /api/chat    → 以 SSE 流式返回：{"type": "tool"|"delta"|"error"|"done", ...}

助手是一个带工具的循环：模型通过下面的工具查询 data/graph.json，再依据查到的内容作答。
只用标准库，不需要安装依赖。

公网模式：设置 PUBLIC_ORIGIN（如 https://example.com，多个用逗号分隔）后，接口改为只接受这些站点页面发来的请求，
不再提供页面文件，并启用限额（见 .env.example）。进程仍只监听 127.0.0.1，要由 nginx 之类的反向代理转发，
并由代理写入 X-Real-IP。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict, deque
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
APP = ROOT / "app"
GRAPH_FILE = ROOT / "data" / "graph.json"

MAX_STEPS = 8          # 一次提问最多几轮"模型 → 工具"
MAX_TOOL_CHARS = 12000  # 单次工具结果回传给模型的上限
MAX_HISTORY = 40       # 每个会话保留的消息条数上限
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
PUBLIC_STEPS = 6       # 公网模式下的轮数、历史条数、问题长度上限
PUBLIC_HISTORY = 16
PUBLIC_QUESTION = 1000


# ───────── 配置 ─────────
def config():
    """每次请求时读取，这样改完 .env 不用重启。环境变量优先于 .env。"""
    env = {}
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")

    def get(k, d=""):
        return os.environ.get(k) or env.get(k) or d

    def num(k, d):
        try:
            return max(0, int(get(k) or d))
        except ValueError:
            return d

    return dict(key=get("DEEPSEEK_API_KEY"), base=get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
                model=get("DEEPSEEK_MODEL"), thinking=get("DEEPSEEK_THINKING"),
                origins=[o.strip().rstrip("/") for o in get("PUBLIC_ORIGIN").split(",") if o.strip()],
                per_ip=num("RATE_PER_IP_HOUR", 20), daily=num("DAILY_LIMIT", 300), conc=num("MAX_CONCURRENT", 4),
                daily_tokens=num("DAILY_TOKEN_LIMIT", 0), max_tokens=num("PUBLIC_MAX_TOKENS", 8000))


_model_cache = {}


def resolve_model(cfg):
    """没有指定 DEEPSEEK_MODEL 时，向接口要一次模型列表来挑，避免写死一个过期的名字。"""
    if cfg["model"]:
        return cfg["model"]
    ck = (cfg["base"], cfg["key"])
    hit = _model_cache.get(ck)
    if hit and not hit[0] and time.time() - hit[1] < 300:  # 刚失败过（比如密钥不对）就先不再问，免得每次探测都往外发请求
        return "deepseek-flash"
    if not (hit and hit[0]):
        ids = []
        try:
            req = urllib.request.Request(cfg["base"] + "/models", headers={"Authorization": "Bearer " + cfg["key"]})
            with urllib.request.urlopen(req, timeout=15) as r:
                ids = [m.get("id") for m in json.load(r).get("data", []) if m.get("id")]
        except Exception:  # 列表拿不到就用文档示例里的名字，真正的错误留给对话请求去报
            pass
        pick = next((i for i in ids if "flash" in i), None) or next((i for i in ids if "chat" in i), None) or (ids[0] if ids else None)
        _model_cache[ck] = (pick, time.time())
        if not pick:
            return "deepseek-flash"
    return _model_cache[ck][0]


# ───────── 图谱 ─────────
class Graph:
    def __init__(self):
        self.mtime = None
        self.load()

    def load(self):
        m = GRAPH_FILE.stat().st_mtime
        if m == self.mtime:
            return
        g = json.loads(GRAPH_FILE.read_text(encoding="utf-8"))
        self.mtime, self.meta = m, g["meta"]
        self.nodes = {n["id"]: n for n in g["nodes"]}
        self.edges = {e["id"]: e for e in g["edges"]}
        self.C = [e for e in g["edges"] if e["type"] == "C"]
        self.P = [e for e in g["edges"] if e["type"] == "P"]
        self.byK, self.byS, self.pre, self.suc = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
        for e in self.C:
            self.byK[e["source"]].append(e)
            self.byS[e["target"]].append(e)
        for e in self.P:
            self.pre[e["target"]].append(e["source"])
            self.suc[e["source"]].append(e["target"])
        self.strand = {s["id"]: s for s in self.meta["strands"]}
        self.kinds = self.meta["kinds"]

    # 给模型看的精简表示
    def ref(self, nid):
        return f'{self.nodes[nid]["name"]} [[{nid}]]'

    def src(self, x):
        s = x.get("src")
        if not s:
            return None
        d = {"文件": self.meta["docs"][s["doc"]]["name"], "PDF页": s["page"], "原文": s["quote"]}
        if s.get("ref"):
            d["位置"] = s["ref"]
        return d

    def edge(self, e, full=False):
        if e["type"] == "P":
            d = {"id": e["id"], "类型": "结构边（先序→后继）", "先序": self.ref(e["source"]), "后继": self.ref(e["target"]),
                 "依据": "课标原文" if e.get("src") else "按课标编排顺序推断"}
        else:
            d = {"id": e["id"], "知识": self.ref(e["source"]), "学段": e["stage"], "素养": e["literacy"],
                 "情境": self.ref(e["target"]), "表现": e["perf"], "出处等级": self.kinds[e["kind"]]}
        if full and e.get("src"):
            d["课标出处"] = self.src(e)
        return d

    def node(self, nid):
        n = self.nodes[nid]
        if n["type"] == "K":
            d = {"id": nid, "类型": "知识点", "名称": n["name"], "学段": n["stage"], "单元": n["unit"], "说明": n["desc"],
                 "课标出处": self.src(n), "先序": [self.ref(i) for i in self.pre[nid]], "后继": [self.ref(i) for i in self.suc[nid]],
                 "认知边": [self.edge(e) for e in self.byK[nid]]}
        else:
            d = {"id": nid, "类型": "问题情境", "名称": n["name"], "情境类型": n["cat"] + "情境", "说明": n["desc"],
                 "来源": "课标" if n.get("src") else "模型补充（未经审校）", "课标出处": self.src(n),
                 "认知边": [self.edge(e) for e in self.byS[nid]]}
        return d

    def catalogue(self):
        out = ["素养线（初中名称 / 高中名称）：" + "；".join(
            f'{s["name"]}（{s["c"]} / {s["g"] or "高中无"}）' for s in self.meta["strands"])]
        for stage in ("初中", "高中"):
            units = defaultdict(list)
            for n in self.nodes.values():
                if n["type"] == "K" and n["stage"] == stage:
                    units[n["unit"]].append(f'{n["name"]}={n["id"]}')
            out.append(f"{stage}知识点（名称=id）：" + "；".join(f"〔{u}〕" + "、".join(v) for u, v in units.items()))
        cats = defaultdict(list)
        for n in self.nodes.values():
            if n["type"] == "S":
                cats[n["cat"]].append(f'{n["name"]}={n["id"]}')
        out.append("问题情境（名称=id）：" + "；".join(f"〔{c}情境〕" + "、".join(v) for c, v in cats.items()))
        kinds = Counter(e["kind"] for e in self.C)
        out.append(f"规模：知识 {sum(n['type'] == 'K' for n in self.nodes.values())}，情境 {sum(n['type'] == 'S' for n in self.nodes.values())}，"
                   f"结构边 {len(self.P)}，认知边 {len(self.C)}（" + "、".join(f"{self.kinds[k]} {v}" for k, v in kinds.items()) + "）。")
        return "\n".join(out)


G = Graph()


# ───────── 工具 ─────────
def t_search(a, ctx):
    terms = [t for t in re.split(r"[\s,，、；;]+", str(a.get("query", "")).lower()) if t]
    if not terms:
        return {"错误": "query 不能为空"}
    hits = []
    for n in G.nodes.values():
        name, rest = n["name"].lower(), (n.get("unit", "") + " " + n["desc"]).lower()
        score = sum(3 * (t in name) + (t in rest) for t in terms)
        if score:
            hits.append((score, {"id": n["id"], "类型": "知识点" if n["type"] == "K" else "问题情境", "名称": n["name"],
                                 "归属": n.get("stage", "") + n.get("unit", "") if n["type"] == "K" else n["cat"] + "情境", "说明": n["desc"]}))
    for e in G.C:
        text = (e["perf"] + " " + e["literacy"]).lower()
        score = sum(t in text for t in terms)
        if score:
            hits.append((score - 0.5, G.edge(e)))
    hits.sort(key=lambda x: -x[0])
    limit = max(1, min(int(a.get("limit") or 10), 20))
    return {"命中数": len(hits), "结果": [h[1] for h in hits[:limit]],
            "提示": None if hits else "没有匹配。换更短的词再试（按字面匹配名称、说明和表现描述），或对照系统提示里的节点目录直接用 id。"}


def t_node(a, ctx):
    nid = str(a.get("id", ""))
    return G.node(nid) if nid in G.nodes else {"错误": f"没有 id 为 {nid} 的节点"}


def t_edge(a, ctx):
    eid = str(a.get("id", ""))
    return G.edge(G.edges[eid], full=True) if eid in G.edges else {"错误": f"没有 id 为 {eid} 的边"}


def t_edges(a, ctx):
    es = G.C
    if a.get("strand"):
        sid = next((s["id"] for s in G.meta["strands"] if a["strand"] in (s["id"], s["name"], s["c"], s["g"])), None)
        if not sid:
            return {"错误": "未知素养线：" + str(a["strand"])}
        es = [e for e in es if e["strand"] == sid]
    if a.get("stage"):
        es = [e for e in es if e["stage"] == a["stage"]]
    if a.get("category"):
        es = [e for e in es if G.nodes[e["target"]]["cat"] == str(a["category"]).replace("情境", "")]
    if a.get("basis"):
        kid = next((k for k, v in G.kinds.items() if a["basis"] in (k, v)), None)
        if not kid:
            return {"错误": "未知出处等级：" + str(a["basis"])}
        es = [e for e in es if e["kind"] == kid]
    if a.get("knowledge_id"):
        es = [e for e in es if e["source"] == a["knowledge_id"]]
    if a.get("situation_id"):
        es = [e for e in es if e["target"] == a["situation_id"]]
    limit = max(1, min(int(a.get("limit") or 40), 60))
    return {"总数": len(es), "按素养": dict(Counter(e["literacy"] for e in es)),
            "按出处等级": dict(Counter(G.kinds[e["kind"]] for e in es)), "认知边": [G.edge(e) for e in es[:limit]],
            "说明": None if len(es) <= limit else f"只列出前 {limit} 条，可加条件缩小范围。"}


def t_relate(a, ctx):
    x, y = str(a.get("a", "")), str(a.get("b", ""))
    for i in (x, y):
        if i not in G.nodes:
            return {"错误": f"没有 id 为 {i} 的节点"}
    out = {"a": G.ref(x), "b": G.ref(y)}
    kx, ky = G.nodes[x]["type"] == "K", G.nodes[y]["type"] == "K"
    if kx and ky:
        shared = sorted({e["target"] for e in G.byK[x]} & {e["target"] for e in G.byK[y]})
        out["共用的情境"] = [{"情境": G.ref(s), "a 的认知边": [G.edge(e) for e in G.byK[x] if e["target"] == s],
                         "b 的认知边": [G.edge(e) for e in G.byK[y] if e["target"] == s]} for s in shared]

        def path(src, dst):
            prev, q = {src: None}, deque([src])
            while q:
                v = q.popleft()
                if v == dst:
                    p = []
                    while v:
                        p.append(G.ref(v))
                        v = prev[v]
                    return p[::-1]
                for w in G.suc[v]:
                    if w not in prev:
                        prev[w] = v
                        q.append(w)
            return None

        out["先后关系"] = path(x, y) or path(y, x) or "两者之间没有先序—后继链"
    elif kx != ky:
        k, s = (x, y) if kx else (y, x)
        es = [e for e in G.byK[k] if e["target"] == s]
        out["认知边"] = [G.edge(e, full=True) for e in es] or "这个知识点与这个情境之间没有认知边"
    else:
        shared = sorted({e["source"] for e in G.byS[x]} & {e["source"] for e in G.byS[y]})
        out["共同联结的知识点"] = [G.ref(k) for k in shared] or "没有共同联结的知识点"
    return out


def t_view(a, ctx):
    sel, out = ctx.get("sel"), {}
    if sel in G.nodes:
        out["选中"] = G.node(sel)
    elif sel in G.edges:
        out["选中"] = G.edge(G.edges[sel], full=True)
    elif isinstance(ctx.get("focus"), dict):
        # 页面上选中的是分组或合并出来的节点、边：图谱里没有这个 id，页面把它包含的条目传了过来
        foc = ctx["focus"]
        d = {"类型": str(foc.get("kind", ""))[:40], "名称": str(foc.get("label", ""))[:80]}
        if isinstance(foc.get("path"), list) and foc["path"]:
            d["所属层级"] = " › ".join(str(x)[:30] for x in foc["path"][:6])
        if isinstance(foc.get("count"), int):
            d["包含条目数"] = foc["count"]
        ns = [i for i in foc.get("nodes") or [] if isinstance(i, str) and i in G.nodes][:40]
        fe = [G.edges[i] for i in foc.get("edges") or [] if isinstance(i, str) and i in G.edges][:40]
        if ns:
            d["包含的节点"] = [G.ref(i) for i in ns]
        if fe:
            d["包含的边"] = [G.edge(e) for e in fe]
        d["说明"] = "这是页面按知识层级合并显示出来的一项，本身没有 id；引用时请用它包含的节点或边的 [[id]]。最多列出 40 条。"
        out["选中"] = d
    else:
        out["选中"] = "没有选中任何节点或边"
    prog = ctx.get("prog")
    if isinstance(prog, dict) and prog.get("strand") in G.strand:
        refs = lambda ids: [G.ref(i) for i in ids or [] if isinstance(i, str) and i in G.nodes][:40]
        levels = [refs(l) for l in (prog.get("levels") or [])[:30] if isinstance(l, list)]
        out["学习进阶视图"] = {
            "素养线": G.strand[prog["strand"]]["name"],
            "说明": "页面只保留了承载这条素养线的知识点，并沿结构边（先序→后继）把它们连成有向图。“阶”由知识的先后关系排出，不是课标对素养水平的划分；同一阶内不分先后。",
            "主线（最长的一条链）": refs(prog.get("main")),
            "各阶的知识点": {f"第{i + 1}阶": l for i, l in enumerate(levels) if l},
            "承载这条素养线但没有连进链路的知识点": refs(prog.get("iso")),
        }
    scope = ctx.get("scope")
    if isinstance(scope, dict):
        out["邻域视图"] = f'页面当前只显示“{str(scope.get("label", ""))[:60]}”周围 {scope.get("hops")} 步以内的节点和边'
    f = ctx.get("filters") or {}
    out["筛选条件"] = {"素养线": [G.strand[s]["name"] for s in f.get("strands", []) if s in G.strand] or "全部",
                   "学段": f.get("stage") if f.get("stage") in ("初中", "高中") else "全部",
                   "情境类型": f.get("cats") or "全部", "出处等级": [G.kinds[k] for k in f.get("kinds", []) if k in G.kinds] or "全部"}
    es = [G.edges[i] for i in ctx.get("edges", []) if i in G.edges and G.edges[i]["type"] == "C"]
    out["可见认知边数"] = len(es)
    out["按素养"] = dict(Counter(e["literacy"] for e in es))
    out["按出处等级"] = dict(Counter(G.kinds[e["kind"]] for e in es))
    ks, ss = Counter(e["source"] for e in es), Counter(e["target"] for e in es)
    out["联结最多的知识点"] = [f"{G.ref(k)}（{n} 条）" for k, n in ks.most_common(8)]
    out["联结最多的情境"] = [f"{G.ref(s)}（{n} 条）" for s, n in ss.most_common(8)]
    out["可见认知边"] = [G.edge(e) for e in es[:40]]
    if len(es) > 40:
        out["说明"] = "可见认知边超过 40 条，只列出前 40 条；需要细看时用 list_edges 加条件。"
    return out


def fn(name, desc, props, required=()):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": list(required)}}}


S = {"type": "string"}
TOOLS = [
    fn("search_graph", "按字面在图谱中检索知识点、问题情境和认知边的表现描述。多个词用空格分开，命中越多排越前。",
       {"query": {**S, "description": "检索词，宜短，如“二次函数 最值”"}, "limit": {"type": "integer", "description": "返回条数，默认 10"}}, ["query"]),
    fn("get_node", "取一个节点的全部信息：说明、课标出处、先序/后继、与它相连的全部认知边。", {"id": {**S, "description": "节点 id，如 c_hsgn、s_wl"}}, ["id"]),
    fn("get_edge", "取一条边的全部信息，包括课标原文出处。", {"id": {**S, "description": "边 id，如 c12、p3"}}, ["id"]),
    fn("list_edges", "按条件列出认知边（知识—素养→情境），并给出按素养、按出处等级的统计。条件都可省略。",
       {"strand": {**S, "description": "素养线，如“模型”“数学建模”“几何直观”"}, "stage": {**S, "enum": ["初中", "高中"]},
        "category": {**S, "enum": ["现实", "数学", "科学"], "description": "情境类型"},
        "basis": {**S, "enum": ["课标明示", "课标关联", "模型推断"], "description": "出处等级"},
        "knowledge_id": S, "situation_id": S, "limit": {"type": "integer"}}),
    fn("relate", "看两个节点之间的联系：两个知识点共用哪些情境、有没有先后链；或一个知识点与一个情境之间的认知边。", {"a": S, "b": S}, ["a", "b"]),
    fn("get_current_view", "取教师此刻在页面上看到的内容：选中的节点、边或知识分组，筛选条件，当前子图里的认知边，以及是否处在学习进阶视图或邻域视图。教师说“这个”“当前”“这张子图”“这条链路”时先调用它。", {}),
]
IMPL = {"search_graph": t_search, "get_node": t_node, "get_edge": t_edge, "list_edges": t_edges, "relate": t_relate, "get_current_view": t_view}


def tool_label(name, a):
    def nm(i):
        return G.nodes[i]["name"] if i in G.nodes else str(i)
    if name == "search_graph":
        return "检索“" + str(a.get("query", "")) + "”"
    if name == "get_node":
        return "查看节点：" + nm(a.get("id"))
    if name == "get_edge":
        e = G.edges.get(str(a.get("id")))
        return "查看联系：" + (nm(e["source"]) + " → " + nm(e["target"]) if e else str(a.get("id")))
    if name == "list_edges":
        cond = [str(a[k]) if k not in ("knowledge_id", "situation_id") else nm(a[k])
                for k in ("strand", "stage", "category", "basis", "knowledge_id", "situation_id") if a.get(k)]
        return "列出认知边" + ("（" + "、".join(cond) + "）" if cond else "")
    if name == "relate":
        return "比较：" + nm(a.get("a")) + " 与 " + nm(a.get("b"))
    if name == "get_current_view":
        return "读取当前页面上的子图"
    return name


SYSTEM = """你是嵌在“数学素养图谱”页面里的解读助手，服务对象是中学数学教师。你的任务是依据图谱里的结构化信息，帮教师从核心素养的角度把握知识体系和知识之间的联系，为出题、备课提供启发。

【图谱是什么】
- 知识节点：取自课标“内容要求”，分初中、高中两个学段。
- 情境节点：问题情境，分现实、数学、科学三类。有的来自课标的例题、案例或教学提示，有的是模型补充的。
- 结构边（知识→知识）：先序→后继，只表达课程内容的先后，不带素养。
- 认知边（知识→情境）：某个知识在某个情境中的运用，带一个素养维度和一句“能……”的表现描述。知识之间的横向关联不单独建边，而是通过“共用同一个情境”体现。
- 认知边的出处等级：课标明示（课标原文同时写到了知识、情境和素养名称）；课标关联（课标写到了知识与情境的联系，素养归属是推断的）；模型推断（课标没有写，由模型补充，未经审校）。表现描述全部由模型撰写。
- 当前图谱只做了“函数”主线（初中→高中）的试点，其他主题不在其中。

【怎么做】
1. 先查后答。图谱里有什么，必须以工具返回的内容为准，不要凭印象。教师说“这个”“当前”“这张子图”时，先调用 get_current_view。
2. 提到图谱里的节点或边时，直接写 [[id]] 来代替它的名称（例如“[[c_ectx]] 在 [[s_wl]] 中……”，或“见 [[c12]]”）。页面会把它显示成名称并可点击，教师点开就能看到课标原文、页码和出处等级。写了 [[id]] 就不要在旁边再写一遍名称，也不要写不带方括号的裸 id。只能用工具返回过的或下面目录里的 id，不要自造。
3. 不要自己复述、改写或编造课标原文与页码。需要让教师看依据时，用 [[id]] 指向那一条即可。
4. 说清依据有多可靠：区分课标明示、课标关联和模型推断。结论主要靠“模型推断”的联系时，要提醒教师自行判断。
5. 你自己提出的命题思路、设问、教学建议，要和图谱记录的内容分开，并标明是“建议”。
6. 图谱里查不到的，直说图谱里没有；可以再给一般性的看法，但要说明不是出自图谱。
7. 用简洁的中文，先说结论，适合时用短列表。不用表格，数学式用普通文字。

【图谱目录】
"""


# ───────── 对话 ─────────
SESSIONS, LOCK = {}, threading.Lock()


class Upstream(Exception):
    pass


class Limiter:
    """公网模式的限额：每个 IP 每小时的提问数、全站每天的提问数（和可选的 token 数）、同时进行的请求数。
    每天的计数写在 $STATE_DIRECTORY/usage.json（systemd 的 StateDirectory），重启不清零；没有这个目录就只记在内存里。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.hits = defaultdict(deque)
        self.active = 0
        self.day, self.count, self.tokens = "", 0, 0
        d = (os.environ.get("STATE_DIRECTORY") or "").split(":")[0]
        self.file = Path(d) / "usage.json" if d else None
        try:
            j = json.loads(self.file.read_text(encoding="utf-8"))
            self.day, self.count, self.tokens = str(j["day"]), int(j["count"]), int(j["tokens"])
        except Exception:  # 没有文件、读不了或格式不对，都从零记起
            pass

    def _roll(self):
        today = time.strftime("%Y-%m-%d")
        if today != self.day:
            self.day, self.count, self.tokens = today, 0, 0

    def _save(self):
        if not self.file:
            return
        try:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"day": self.day, "count": self.count, "tokens": self.tokens}), encoding="utf-8")
            tmp.replace(self.file)
        except OSError:
            pass

    def enter(self, ip, cfg):
        """放行返回 None，否则返回给提问者看的原因。"""
        with self.lock:
            self._roll()
            if (cfg["daily"] and self.count >= cfg["daily"]) or (cfg["daily_tokens"] and self.tokens >= cfg["daily_tokens"]):
                return "今天线上 AI 解读的额度用完了，明天再来；图谱的其他功能不受影响。"
            now = time.time()
            q = self.hits[ip]
            while q and q[0] < now - 3600:
                q.popleft()
            if cfg["per_ip"] and len(q) >= cfg["per_ip"]:
                return "这个网络一小时内提问太多了，过一会儿再试。"
            if cfg["conc"] and self.active >= cfg["conc"]:
                return "现在同时提问的人比较多，稍等几秒再试。"
            q.append(now)
            self.active += 1
            self.count += 1
            if len(self.hits) > 5000:
                for k in [k for k, v in self.hits.items() if not v or v[-1] < now - 3600]:
                    del self.hits[k]
            self._save()
            return None

    def leave(self, tokens):
        with self.lock:
            self.active = max(0, self.active - 1)
            self._roll()
            self.tokens += tokens
            self._save()
            return self.count, self.tokens


LIMITER = Limiter()


def call_model(cfg, model, messages, emit, stats):
    """调用一次模型（流式），返回 (assistant 消息, 工具调用列表)。用量累加到 stats["tokens"]。"""
    body = {"model": model, "messages": messages, "tools": TOOLS, "stream": True}
    if cfg["origins"] and cfg["max_tokens"]:
        body["max_tokens"] = cfg["max_tokens"]
    if cfg["thinking"]:
        body["thinking"] = {"type": cfg["thinking"]}
    req = urllib.request.Request(cfg["base"] + "/chat/completions", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "Accept": "text/event-stream", "Authorization": "Bearer " + cfg["key"]})
    try:
        resp = urllib.request.urlopen(req, timeout=180)
    except urllib.error.HTTPError as e:
        raise Upstream(f"DeepSeek 返回 {e.code}（模型 {model}）：{e.read().decode('utf-8', 'replace')[:1500]}")
    except urllib.error.URLError as e:
        raise Upstream(f"连不上 DeepSeek（{cfg['base']}）：{e.reason}")
    content, reasoning, calls = "", "", {}
    with resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except ValueError:
                continue
            if chunk.get("error"):
                raise Upstream("DeepSeek 返回错误：" + json.dumps(chunk["error"], ensure_ascii=False)[:1500])
            if isinstance(chunk.get("usage"), dict):  # 最后一块带整次请求的用量
                stats["tokens"] += int(chunk["usage"].get("total_tokens") or 0)
            for ch in chunk.get("choices") or []:
                d = ch.get("delta") or {}
                if d.get("reasoning_content"):
                    reasoning += d["reasoning_content"]
                if d.get("content"):
                    content += d["content"]
                    emit({"type": "delta", "text": d["content"]})
                for tc in d.get("tool_calls") or []:  # 首块带 id 和函数名，后续块只带参数片段
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    f = tc.get("function") or {}
                    if f.get("name"):
                        slot["function"]["name"] = f["name"]
                    if f.get("arguments"):
                        slot["function"]["arguments"] += f["arguments"]
    msg = {"role": "assistant", "content": content}
    if reasoning:  # 带 tools 的请求要求把历史轮次的 reasoning_content 原样回传
        msg["reasoning_content"] = reasoning
    tool_calls = [calls[i] for i in sorted(calls)]
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg, tool_calls


def run_chat(cfg, session, text, ctx, emit, stats):
    G.load()
    pub = bool(cfg["origins"])
    steps, keep = (PUBLIC_STEPS, PUBLIC_HISTORY) if pub else (MAX_STEPS, MAX_HISTORY)
    model = resolve_model(cfg)
    emit({"type": "meta", "model": model})
    with LOCK:
        history = SESSIONS.setdefault(session, [])
    sel = ctx.get("sel")
    if sel in G.nodes:
        where = f'选中了{"知识点" if G.nodes[sel]["type"] == "K" else "情境"} {G.ref(sel)}'
    elif sel in G.edges:
        e = G.edges[sel]
        where = f'选中了一条{"认知边" if e["type"] == "C" else "结构边"} [[{sel}]]（{G.nodes[e["source"]]["name"]} → {G.nodes[e["target"]]["name"]}）'
    elif isinstance(ctx.get("focus"), dict):
        foc = ctx["focus"]
        where = f'选中了页面合并显示的一项（{str(foc.get("kind", ""))[:40]}“{str(foc.get("label", ""))[:80]}”），它包含的条目用 get_current_view 查看'
    else:
        where = "没有选中节点或边"
    prog, scope = ctx.get("prog"), ctx.get("scope")
    if isinstance(prog, dict) and prog.get("strand") in G.strand:
        where += f'；页面正在显示“{G.strand[prog["strand"]]["name"]}”的学习进阶链路（主线和各阶用 get_current_view 查看）'
    if isinstance(scope, dict):
        where += f'；页面只显示“{str(scope.get("label", ""))[:60]}”周围 {scope.get("hops")} 步的邻域'
    turn = history + [{"role": "user", "content": f"〔页面状态：{where}；当前子图可见认知边 {len(ctx.get('edges', []))} 条。〕\n{text}"}]
    system = {"role": "system", "content": SYSTEM + G.catalogue()}
    for _ in range(steps):
        stats["steps"] += 1
        msg, calls = call_model(cfg, model, [system] + turn, emit, stats)
        turn.append(msg)
        if not calls:
            break
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
                if not isinstance(args, dict):
                    raise ValueError
            except ValueError:
                args, result = {}, {"错误": "参数不是合法的 JSON 对象"}
            else:
                emit({"type": "tool", "label": tool_label(name, args)})
                try:
                    result = IMPL[name](args, ctx) if name in IMPL else {"错误": "没有这个工具：" + name}
                except Exception as err:  # 工具出错时把原因交还模型，让它换个查法
                    result = {"错误": f"{type(err).__name__}: {err}"}
            out = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            if len(out) > MAX_TOOL_CHARS:
                out = out[:MAX_TOOL_CHARS] + "…（结果过长已截断，请缩小查询范围）"
            turn.append({"role": "tool", "tool_call_id": c["id"], "content": out})
    else:
        emit({"type": "error", "message": f"查询超过 {steps} 轮仍未得出回答，已停止。可以把问题问得更具体一些。"})
    while len(turn) > keep:  # 从最早的一问整段丢弃，不拆开工具调用
        nxt = next((i for i in range(1, len(turn)) if turn[i]["role"] == "user"), None)
        if nxt is None:
            break
        turn = turn[nxt:]
    with LOCK:
        SESSIONS[session] = turn
        while len(SESSIONS) > (300 if pub else 50):
            SESSIONS.pop(next(iter(SESSIONS)))


class Handler(SimpleHTTPRequestHandler):
    server_version = "LiteracyMap/0.2"

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def local(self):
        """只接受本机页面发来的请求，防止别的网站借浏览器调用这个接口。"""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        origin = self.headers.get("Origin")
        return host in LOCAL_HOSTS and (not origin or re.sub(r"^https?://", "", origin).rsplit(":", 1)[0] in LOCAL_HOSTS)

    def allowed(self, cfg, post=False):
        """公网模式：只认配置里的站点。浏览器对 POST 一定带 Origin；同源 GET 不带，就看 Host。"""
        if not cfg["origins"]:
            return self.local()
        origin = (self.headers.get("Origin") or "").rstrip("/")
        if origin:
            return origin in cfg["origins"]
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return not post and host in {re.sub(r"^https?://", "", o).rsplit(":", 1)[0] for o in cfg["origins"]}

    def json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        cfg = config()
        if self.path.split("?")[0] == "/api/status":
            if not self.allowed(cfg):
                return self.json(403, {"error": "forbidden"})
            return self.json(200, {"server": True, "ai": bool(cfg["key"]), "public": bool(cfg["origins"]),
                                   "model": cfg["model"] or (_model_cache.get((cfg["base"], cfg["key"])) or ("",))[0] or ""})
        if self.path.startswith("/api/") or cfg["origins"]:  # 公网模式不提供页面文件
            return self.json(404, {"error": "not found"})
        super().do_GET()

    def do_POST(self):
        if self.path != "/api/chat":
            return self.json(404, {"error": "not found"})
        cfg = config()
        pub = bool(cfg["origins"])
        if not self.allowed(cfg, post=True) or "application/json" not in (self.headers.get("Content-Type") or ""):
            return self.json(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 200_000:
                raise ValueError
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            text = str(body["message"]).strip()[:4000]
            session = str(body.get("session") or "default")[:64]
            ctx = body.get("context") if isinstance(body.get("context"), dict) else {}
            if not text:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self.json(400, {"error": "请求格式不对"})
        if not cfg["key"]:
            return self.json(503, {"error": "线上的 AI 解读暂时没有开放" if pub else "还没有配置 DEEPSEEK_API_KEY"})
        ip = ""
        if pub:
            if len(text) > PUBLIC_QUESTION:
                return self.json(400, {"error": f"问题太长了（{len(text)} 字），线上版一次最多 {PUBLIC_QUESTION} 字。"})
            ip = (self.headers.get("X-Real-IP") or self.client_address[0]).strip()[:64]
            why = LIMITER.enter(ip, cfg)
            if why:
                return self.json(429, {"error": why})
            session = ip + "|" + session
        stats, t0 = {"tokens": 0, "steps": 0}, time.time()

        def log(note):  # 只记次数和用量，不记提问内容；IP 只留摘要
            if pub:
                count, tokens = LIMITER.leave(stats["tokens"])
                who = hashlib.sha256(ip.encode()).hexdigest()[:8]
                print(f"chat {note} who={who} steps={stats['steps']} tokens={stats['tokens']} secs={time.time() - t0:.1f} today={count}/{tokens}",
                      file=sys.stderr, flush=True)

        def emit(ev):
            self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()

        note = "ok"
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            run_chat(cfg, session, text, ctx, emit, stats)
            emit({"type": "done"})
        except Upstream as err:
            note = "upstream"
            if pub:  # 上游的原话可能带账户信息，只写进日志
                print(f"upstream error: {err}", file=sys.stderr, flush=True)
            try:
                emit({"type": "error", "message": "模型服务暂时不可用，请稍后再试。" if pub else str(err)})
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError):
            note = "closed"  # 页面那边点了停止或关掉了
        except Exception as err:
            note = "error"
            if pub:
                print(f"server error: {type(err).__name__}: {err}", file=sys.stderr, flush=True)
            try:
                emit({"type": "error", "message": "服务出错了，请稍后再试。" if pub else f"本地服务出错：{type(err).__name__}: {err}"})
            except OSError:
                pass
        finally:
            log(note)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="数学素养图谱：本地页面与 AI 解读服务")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), partial(Handler, directory=str(APP)))
    c = config()
    if c["origins"]:
        print(f"公网模式：只提供 /api/，监听 127.0.0.1:{a.port}，接受来自 {'、'.join(c['origins'])} 的请求；"
              f"每 IP 每小时 {c['per_ip']} 次，全站每天 {c['daily']} 次，同时 {c['conc']} 个；密钥{'已' if c['key'] else '未'}配置", flush=True)
    else:
        print(f"图谱页面：http://localhost:{a.port}   AI 解读：{'已配置密钥' if c['key'] else '未配置密钥（见 .env.example）'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
