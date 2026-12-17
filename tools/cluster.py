# -*- coding: utf-8 -*-
"""事件聚类合并（对齐 references/事件聚类规则.md）。

流程（规则筛候选 + LLM 确认 M1–M6）：
  1. find_candidates(raw, cat, events)  按「同类别 + 字符二元组相似度」筛出候选事件
  2. llm_confirm(raw, candidates)       LLM 判定是否同一事件并给出 M1–M6 编号；拿不准返回 null
  3. merge_raw_into(event_id, raw, ...) 把 raw 并入已有事件并写合并日志 db/merges/<date>.jsonl
  4. mark_merged(from_id, into_id, ...) 存量清洗：给被并事件打 merged_into 标记 + 写日志

数据原则：库是真相源；合并只「追加成员 / 打标记」，不删事件与原始链接。
"""
import datetime, json, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB, all_days, read_jsonl, append_jsonl, next_ids, read_jsonl as _rj
import dates

_PUNCT = re.compile(r"[\s\-—_，。、；：:·“”\"'（）()《》〈〉【】\[\]！!？?%…,\.]+")


def norm_text(s):
    return _PUNCT.sub("", s or "").lower()


def bigrams(s):
    n = norm_text(s)
    if len(n) < 2:
        return {n} if n else set()
    return {n[i:i + 2] for i in range(len(n) - 1)}


def title_sim(a, b):
    """标题相似度：0.45*Jaccard + 0.55*Containment（容忍截断/改写）。"""
    A, B = bigrams(a), bigrams(b)
    if not A or not B:
        return 0.0
    inter = len(A & B)
    jac = inter / len(A | B)
    cont = inter / min(len(A), len(B))
    return round(0.45 * jac + 0.55 * cont, 3)


def load_window_events(target_date=None, days=None):
    """窗口内的未合并事件（供候选筛选）。"""
    import sources as S
    if target_date is None:
        target_date = datetime.date.today().isoformat()
    if days is None:
        days = S.effective_window()
    start, end = S.window_range(target_date, days)
    out = []
    for day in all_days("events"):
        if day < start or day > end:
            continue
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e.get("merged_into"):
                continue
            out.append(e)
    return out


def find_candidates(news_title, cat, events, top_n=5, min_sim=0.30):
    """同类别 + 标题相似度 ≥ min_sim 的候选项，按相似度降序。"""
    scored = []
    for e in events:
        if cat and e.get("cat") != cat:
            continue
        if e.get("merged_into"):
            continue
        s = title_sim(news_title, e.get("title", ""))
        if s >= min_sim:
            scored.append((s, e))
    scored.sort(key=lambda x: (-x[0], x[1].get("event_id", "")))
    return scored[:top_n]


LLM_SYSTEM = """你是基金新闻聚类审核员。判断【待判定报道】与【已有事件候选】是否属于同一事件。
合并硬证据（命中任一即同一事件，记录编号与理由）：
M1 同一份文件/公告（文号、标题、发布机关、发布日期一致）
M2 同一场发布会/同一批次数据发布
M3 同一主体的同一轮消息（同一天同主题多篇，含快讯与深度）
M4 同一市场突发事件的同一时段快照（同一交易日同一时段行情）
M5 同一 URL / 同一稿件多平台转载
M6 同一产品的同一节点公告（成立/分红/清盘等）
禁止合并（X，与合并同等效力，命中则必须返回 null）：
X1 不同批次；X2 口径不同（累计/单日、同比/环比）；X3 资产类别不同；X4 主体不同；
X5 地区/市场不同；X6 不同交易日的行情；X7 同一系列不同节点；X8 不同一级类别；
X9 同一稿件拆条但指向不同事实；X10 事实被实质修正/推翻。
原则：宁可少并，不可错并；不确定就返回 null。
只输出一个 JSON：{"merge_with": "候选 event_id" 或 null, "reason": "M编号 + 一句话依据"}"""


def llm_confirm(news_title, news_summary, candidates):
    """LLM 在候选中确认是否同一事件。candidates: [(sim, event), ...]。
    返回 {"merge_with": id|None, "reason": str, "raw": dict}。"""
    import llm
    cand_txt = []
    for sim, e in candidates:
        cand_txt.append("- %s | %s | %s | 摘要：%s" % (
            e.get("event_id"), e.get("date") or e.get("date_label") or "",
            e.get("title", ""), (e.get("summary") or "")[:90]))
    user = ("【待判定报道】\n标题：%s\n摘要：%s\n\n【已有事件候选】\n%s\n\n只输出 JSON。"
            % (news_title, (news_summary or "")[:200], "\n".join(cand_txt)))
    d = llm.chat_json(LLM_SYSTEM, user, timeout=60)
    mw = d.get("merge_with")
    ok_ids = {e.get("event_id") for _, e in candidates}
    if mw and mw not in ok_ids:
        mw = None
    return {"merge_with": mw, "reason": (d.get("reason") or "").strip(), "raw": d}


def _find_event_file(event_id):
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if e.get("event_id") == event_id:
                return day
    return None


def merge_raw_into(target_event_id, raw, reason, date=None, method="llm"):
    """把 raw 并入已有事件：追加 member_raw_ids + 写合并日志。返回目标事件或 None。"""
    day = _find_event_file(target_event_id)
    if not day:
        return None
    p = DB / "events" / (day + ".jsonl")
    events = read_jsonl(p)
    target = None
    for e in events:
        if e.get("event_id") == target_event_id:
            mids = list(e.get("member_raw_ids") or [])
            rid = raw["raw_id"]
            if rid not in mids:
                mids.append(rid)
            e["member_raw_ids"] = mids
            if not e.get("pub_date") and raw.get("pub_date"):
                e["pub_date"] = raw["pub_date"]
                e["date_label"] = dates.format_label(raw["pub_date"])
            target = e
            break
    if target is None:
        return None
    with p.open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    date = date or datetime.date.today().isoformat()
    mp = DB / "merges" / (date + ".jsonl")
    existing = [r.get("merge_id") for r in read_jsonl(mp)]
    mid = next_ids("mg", date, existing, 1)[0]
    append_jsonl(mp, [{
        "merge_id": mid, "target_event_id": target_event_id,
        "from_raw_id": raw.get("raw_id", ""), "raw_url": raw.get("url", ""),
        "raw_title": raw.get("title", ""), "reason": reason,
        "method": method, "at": datetime.datetime.now().isoformat(timespec="seconds"),
    }])
    return target


def mark_merged(from_event_id, into_event_id, reason, date=None, method="llm"):
    """存量清洗：给被并事件写 merged_into 标记 + 写合并日志；不删原记录。
    同时把被并事件的 member_raw_ids 并入主事件的 member_raw_ids（保留全部原始来源链接）。"""
    day = _find_event_file(from_event_id)
    if not day:
        return False
    p = DB / "events" / (day + ".jsonl")
    events = read_jsonl(p)
    hit = None
    for e in events:
        if e.get("event_id") == from_event_id:
            e["merged_into"] = into_event_id
            hit = e
            break
    if hit is None:
        return False
    with p.open("w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    # 来源链接并入主事件（跨文件可能，单独处理）
    tday = _find_event_file(into_event_id)
    if tday:
        tp = DB / "events" / (tday + ".jsonl")
        tevents = read_jsonl(tp)
        moved = False
        for te in tevents:
            if te.get("event_id") == into_event_id:
                mids = list(te.get("member_raw_ids") or [])
                for rid in (hit.get("member_raw_ids") or []):
                    if rid not in mids:
                        mids.append(rid)
                        moved = True
                te["member_raw_ids"] = mids
                if not te.get("pub_date") and hit.get("pub_date"):
                    te["pub_date"] = hit["pub_date"]
                    te["date_label"] = dates.format_label(hit["pub_date"])
                    moved = True
                break
        if moved:
            with tp.open("w", encoding="utf-8") as f:
                for te in tevents:
                    f.write(json.dumps(te, ensure_ascii=False) + "\n")
    date = date or datetime.date.today().isoformat()
    mp = DB / "merges" / (date + ".jsonl")
    existing = [r.get("merge_id") for r in read_jsonl(mp)]
    mid = next_ids("mg", date, existing, 1)[0]
    append_jsonl(mp, [{
        "merge_id": mid, "target_event_id": into_event_id,
        "from_event_id": from_event_id, "reason": reason,
        "method": method, "at": datetime.datetime.now().isoformat(timespec="seconds"),
    }])
    return True
