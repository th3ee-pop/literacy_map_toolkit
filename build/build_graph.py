# -*- coding: utf-8 -*-
"""校验试点数据并生成 data/graph.json 与 app/data.js。

用法：python3 build/build_graph.py
校验项：id 唯一；边的端点存在；素养线与学段匹配；结构边无环；
        每个知识点归入且只归入一个小节，层级标题能在课标对应页找到；
        每条课标引文必须是解析文本中对应页（±1 页）的原文子串。
任何一项不通过都会报错退出，不生成文件。
"""
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pilot_function as D  # noqa: E402

DOCS = {
    "YW": dict(name="义务教育数学课程标准（2022年版）", short="义教课标", path="parsed/yiwu_2022/full.md"),
    "GZ": dict(name="普通高中数学课程标准（2017年版2020年修订）", short="高中课标", path="parsed/gaozhong_2017_2020/full.md"),
}

# 素养线：把两个学段的素养表现对齐成贯通的线索。对齐方式是模型的判断，课标没有逐条写明对应关系。
STRANDS = [
    dict(id="abs", name="抽象", sanhui="数学眼光", c="抽象能力", g="数学抽象"),
    dict(id="int", name="直观", sanhui="数学眼光", c="几何直观", g="直观想象"),
    dict(id="inn", name="创新", sanhui="数学眼光", c="创新意识", g=None),
    dict(id="ope", name="运算", sanhui="数学思维", c="运算能力", g="数学运算"),
    dict(id="rea", name="推理", sanhui="数学思维", c="推理能力", g="逻辑推理"),
    dict(id="mod", name="模型", sanhui="数学语言", c="模型观念", g="数学建模"),
    dict(id="dat", name="数据", sanhui="数学语言", c="数据观念", g="数据分析"),
    dict(id="app", name="应用", sanhui="数学语言", c="应用意识", g=None),
]
STRAND = {x["id"]: x for x in STRANDS}
CATS = ["现实", "数学", "科学"]
KINDS = {"std": "课标明示", "link": "课标关联", "inf": "模型推断"}

errors = []


def norm(t):
    """去掉空白并统一全半角，便于和 OCR / 抽取文本比对。"""
    t = unicodedata.normalize("NFKC", t)
    return re.sub(r"\s+", "", t)


def load_pages(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    parts = re.split(r"<!--\s*pdf-page:\s*(\d+)\s*-->", text)
    pages = {}
    for i in range(1, len(parts), 2):
        pages[int(parts[i])] = norm(re.sub(r"<!--.*?-->", "", parts[i + 1], flags=re.S))
    return pages


PAGES = {d: load_pages(v["path"]) for d, v in DOCS.items()}


def check_quote(where, doc, page, quote):
    """返回引文实际所在页；找不到则记错。"""
    if doc is None:
        return None
    if doc not in DOCS:
        errors.append(f"{where}: 未知文档 {doc}")
        return None
    q = norm((quote or "").strip("…"))  # 引文两端的省略号表示截取，不参与比对
    if len(q) < 4:
        errors.append(f"{where}: 引文过短或缺失")
        return None
    for pg in (page, page + 1, page - 1):
        if q in PAGES[doc].get(pg, ""):
            return pg
    hits = [pg for pg, t in PAGES[doc].items() if q in t]
    errors.append(f"{where}: {doc} p.{page} 未找到引文「{quote}」" + (f"（出现在 p.{hits}）" if hits else "（全文未出现）"))
    return None


def stage(kid):
    return "初中" if kid.startswith("c_") else "高中"


# ── 节点 ──
nodes, ids = [], set()
for x in D.K:
    if x["id"] in ids:
        errors.append(f"重复 id {x['id']}")
    ids.add(x["id"])
    pg = check_quote(f"知识 {x['name']}", x["doc"], x["page"], x["quote"])
    nodes.append(dict(id=x["id"], type="K", name=x["name"], stage=stage(x["id"]), unit=x["unit"], desc=x["desc"],
                      kind="std", src=dict(doc=x["doc"], page=pg or x["page"], quote=x["quote"])))
for x in D.S:
    if x["id"] in ids:
        errors.append(f"重复 id {x['id']}")
    ids.add(x["id"])
    if x["cat"] not in CATS:
        errors.append(f"情境 {x['name']}: 未知类型 {x['cat']}")
    n = dict(id=x["id"], type="S", name=x["name"], cat=x["cat"], desc=x["desc"], kind="std" if x["doc"] else "inf")
    if x["doc"]:
        pg = check_quote(f"情境 {x['name']}", x["doc"], x["page"], x["quote"])
        n["src"] = dict(doc=x["doc"], page=pg or x["page"], quote=x["quote"], ref=x["ref"])
    nodes.append(n)
NAME = {n["id"]: n["name"] for n in nodes}
TYPE = {n["id"]: n["type"] for n in nodes}

# ── 知识层级 ──
# 分组 id：h_c / h_g 是学段，往下依次接 领域序号、u单元序号、s小节序号，如 h_g2u1s2。
LEVELS = [dict(id="stage", name="学段"), dict(id="area", name="领域"), dict(id="unit", name="单元"), dict(id="sec", name="小节")]
groups, parent_of = [], {}


def check_mark(where, doc, page, mark):
    """层级标题必须出现在指定页（±1 页），只查全文没有意义——“函数”“数列”到处都是。"""
    q = norm(mark)
    for pg in (page, page + 1, page - 1):
        if q in PAGES[doc].get(pg, ""):
            return pg
    errors.append(f"{where}: {doc} p.{page} 附近没有标题「{mark}」")
    return page


for o in D.OUTLINE:
    sid = "h_" + ("c" if o["stage"] == "初中" else "g")
    groups.append(dict(id=sid, name=o["stage"], level="stage", parent=None, stage=o["stage"]))
    for ai, (aname, apage, amark, units) in enumerate(o["areas"], 1):
        aid = f"{sid}{ai}"
        pg = check_mark(f"层级 {aname}", o["doc"], apage, amark or aname)
        groups.append(dict(id=aid, name=aname, level="area", parent=sid, stage=o["stage"], src=dict(doc=o["doc"], page=pg, mark=amark or aname)))
        for ui, (uname, upage, secs) in enumerate(units, 1):
            uid = f"{aid}u{ui}"
            pg = check_mark(f"层级 {uname}", o["doc"], upage, uname)
            groups.append(dict(id=uid, name=uname, level="unit", parent=aid, stage=o["stage"], src=dict(doc=o["doc"], page=pg, mark=uname)))
            for si, (sname, spage, kids) in enumerate(secs, 1):
                xid = f"{uid}s{si}"
                pg = check_mark(f"层级 {uname} / {sname}", o["doc"], spage, sname)
                groups.append(dict(id=xid, name=sname, level="sec", parent=uid, stage=o["stage"], src=dict(doc=o["doc"], page=pg, mark=sname)))
                for kid in kids:
                    if TYPE.get(kid) != "K":
                        errors.append(f"层级 {sname}: {kid} 不是知识节点")
                    elif kid in parent_of:
                        errors.append(f"层级 {sname}: {NAME[kid]} 被归了两次")
                    elif stage(kid) != o["stage"]:
                        errors.append(f"层级 {sname}: {NAME[kid]} 的学段不对")
                    else:
                        parent_of[kid] = (xid, uname)
for g_ in groups:
    if g_["id"] in ids:
        errors.append(f"分组 id 与节点重复 {g_['id']}")
for n in nodes:
    if n["type"] != "K":
        continue
    if n["id"] not in parent_of:
        errors.append(f"知识 {n['name']}: 没有归入任何小节")
        continue
    n["parent"], uname = parent_of[n["id"]]
    if n["unit"] != uname:
        errors.append(f"知识 {n['name']}: 单元写的是「{n['unit']}」，层级里归在「{uname}」")

# ── 结构边 ──
edges, seen = [], set()
adj = defaultdict(list)
for i, x in enumerate(D.P):
    a, b = x["a"], x["b"]
    for v in (a, b):
        if TYPE.get(v) != "K":
            errors.append(f"结构边 {a}→{b}: 端点 {v} 不是知识节点")
    if (a, b) in seen:
        errors.append(f"结构边重复 {a}→{b}")
    seen.add((a, b))
    adj[a].append(b)
    e = dict(id=f"p{i}", type="P", source=a, target=b, kind="std" if x["doc"] else "inf")
    if x["doc"]:
        pg = check_quote(f"结构边 {NAME.get(a)}→{NAME.get(b)}", x["doc"], x["page"], x["quote"])
        e["src"] = dict(doc=x["doc"], page=pg or x["page"], quote=x["quote"])
    edges.append(e)

# 无环检查
state = {}


def dfs(v, path):
    state[v] = 1
    for w in adj[v]:
        if state.get(w) == 1:
            errors.append("结构边成环: " + " → ".join(NAME[u] for u in path + [v, w]))
        elif w not in state:
            dfs(w, path + [v])
    state[v] = 2


for v in list(adj):
    if v not in state:
        dfs(v, [])

# ── 认知边 ──
seen = set()
for i, x in enumerate(D.C):
    k, s_, st = x["k"], x["s"], x["strand"]
    where = f"认知边 {NAME.get(k, k)} —{st}→ {NAME.get(s_, s_)}"
    if TYPE.get(k) != "K" or TYPE.get(s_) != "S":
        errors.append(f"{where}: 端点类型不对")
        continue
    if st not in STRAND:
        errors.append(f"{where}: 未知素养线")
        continue
    label = STRAND[st]["c" if k.startswith("c_") else "g"]
    if label is None:
        errors.append(f"{where}: 高中课标没有这条素养线")
    if (k, s_, st) in seen:
        errors.append(f"{where}: 重复")
    seen.add((k, s_, st))
    if x["kind"] not in KINDS or (x["kind"] != "inf") != bool(x["doc"]):
        errors.append(f"{where}: 出处等级与引文不一致")
    if not x["perf"].startswith("能"):
        errors.append(f"{where}: 表现描述应以“能”开头")
    e = dict(id=f"c{i}", type="C", source=k, target=s_, strand=st, literacy=label, stage=stage(k), perf=x["perf"], kind=x["kind"])
    if x["doc"]:
        pg = check_quote(where, x["doc"], x["page"], x["quote"])
        e["src"] = dict(doc=x["doc"], page=pg or x["page"], quote=x["quote"])
        if x["kind"] == "std":  # 明示级：引文里必须出现素养名（允许“直观想象与数学运算素养”这类并列写法）
            names = {STRAND[st]["c"], STRAND[st]["g"]} - {None}
            if not any(nm in x["quote"] for nm in names):
                errors.append(f"{where}: 标为“课标明示”但引文未出现素养名")
    edges.append(e)

# 孤立节点
deg = Counter()
for e in edges:
    deg[e["source"]] += 1
    deg[e["target"]] += 1
for n in nodes:
    if not deg[n["id"]]:
        errors.append(f"孤立节点 {n['name']}")
nocog = [n["name"] for n in nodes if n["type"] == "K" and not any(e["type"] == "C" and e["source"] == n["id"] for e in edges)]

if errors:
    print(f"✗ {len(errors)} 处未通过：")
    for m in errors:
        print("  -", m)
    sys.exit(1)

graph = dict(
    meta=dict(title="函数主线试点（初中 → 高中）", docs={d: dict(name=v["name"], short=v["short"]) for d, v in DOCS.items()},
              strands=STRANDS, cats=CATS, kinds=KINDS, levels=LEVELS),
    nodes=nodes, edges=edges, groups=groups)
(ROOT / "data").mkdir(exist_ok=True)
(ROOT / "app").mkdir(exist_ok=True)
(ROOT / "data/graph.json").write_text(json.dumps(graph, ensure_ascii=False, indent=1), encoding="utf-8")
(ROOT / "app/data.js").write_text("window.GRAPH = " + json.dumps(graph, ensure_ascii=False, separators=(",", ":")) + ";\n", encoding="utf-8")

C = [e for e in edges if e["type"] == "C"]
print(f"✓ 知识 {sum(n['type'] == 'K' for n in nodes)}（初中 {sum(n.get('stage') == '初中' for n in nodes)} / 高中 {sum(n.get('stage') == '高中' for n in nodes)}）"
      f"  情境 {sum(n['type'] == 'S' for n in nodes)}（课标实例 {sum(n['type'] == 'S' and n['kind'] == 'std' for n in nodes)}）"
      f"  结构边 {len(edges) - len(C)}  认知边 {len(C)}")
print("  认知边出处：", {KINDS[k]: v for k, v in Counter(e["kind"] for e in C).items()})
print("  层级：", {lv["name"]: sum(g_["level"] == lv["id"] for g_ in groups) for lv in LEVELS})
print("  素养线分布：", {STRAND[k]["name"]: v for k, v in Counter(e["strand"] for e in C).most_common()})
if nocog:
    print("  尚无认知边的知识节点：", "、".join(nocog))
