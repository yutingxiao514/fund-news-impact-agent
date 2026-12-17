# -*- coding: utf-8 -*-
"""存量重复事件清洗：扫描窗口内事件 → 规则相似度 + LLM 语义扫描召回候选组 → LLM 组内划分同一事件
→ 输出合并建议报告（不写库）。确认后加 --apply 才给被并事件打 merged_into 标记并写合并日志。

用法：
    py -3 tools/recluster.py --date 2026-12-17            # 出建议报告
    py -3 tools/recluster.py --date 2026-12-17 --apply    # 按报告落库（加 --render 顺带重渲染）
"""
import argparse, datetime, json, sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "server")]

from common import DB, all_days, read_jsonl  # noqa: E402
import cluster  # noqa: E402

RULES = """合并硬证据（命中任一即同一事件）：
M1 同一份文件/公告（文号、标题、发布机关、发布日期一致）
M2 同一场发布会/同一批次数据发布
M3 同一主体的同一轮消息（同一天同主题多篇，含快讯与深度）
M4 同一市场突发事件的同一时段快照（同一交易日同一时段行情）
M5 同一 URL / 同一稿件多平台转载
M6 同一产品的同一节点公告（成立/分红/清盘等）
禁止合并（X）：X1 不同批次；X2 口径不同（累计/单日、同比/环比）；X3 资产类别不同；X4 主体不同；
X5 地区/市场不同；X6 不同交易日的行情；X7 同一系列不同节点；X8 不同一级类别；
X9 同一稿件拆条但指向不同事实；X10 事实被实质修正/推翻。
原则：宁可少并，不可错并；不确定就不并。"""

SEM_SYSTEM = """你是基金新闻聚类审核员。下面是同一类别下的若干事件（id | 日期 | 标题）。
请找出其中属于【同一事件】的事件分组（只列 ≥2 条的组，单条独立事件不用列）。
""" + RULES + """
只输出 JSON：{"groups":[{"event_ids":["ev-..","ev-.."],"reason":"M编号 + 一句话"}]}；没有则 {"groups":[]}"""

PART_SYSTEM = """你是基金新闻聚类审核员。下面是候选的一组事件（可能是同一事件的不同报道，也可能是不同事件）。
请把它们按「是否同一事件」划分成若干组，只返回 ≥2 条的事件组；每条事件只能出现在一个组里。
""" + RULES + """
只输出 JSON：{"groups":[{"event_ids":["ev-..","ev-.."],"reason":"M编号 + 一句话"}]}；没有可并的则 {"groups":[]}"""


def _raws_index():
    raws = {}
    for day in all_days("raw_news"):
        for r in read_jsonl(DB / "raw_news" / (day + ".jsonl")):
            raws[r["raw_id"]] = r
    return raws


def _is_official(ev, raws):
    for rid in (ev.get("member_raw_ids") or []):
        r = raws.get(rid)
        if r and ((r.get("source") or {}).get("type") or "") in ("官网", "公告"):
            return True
    return False


def pick_canonical(grp, raws):
    """主事件：一手官网/公告优先 → 成员 raw 多者 → 日期最早 → event_id 最小。"""
    return sorted(grp, key=lambda e: (0 if _is_official(e, raws) else 1,
                                      -len(e.get("member_raw_ids") or []),
                                      e.get("date") or "", e.get("event_id") or ""))[0]


def _lines(evs):
    return "\n".join("- %s | %s | %s" % (e.get("event_id"), e.get("date") or e.get("date_label") or "",
                                         e.get("title", "")) for e in evs)


def llm_semantic_groups(events):
    """每个类别一次 LLM 扫描，召回低字面相似度的同事件组（返回 [ [event_id,...], ... ]）。"""
    import llm
    by_cat = defaultdict(list)
    for e in events:
        by_cat[e.get("cat")].append(e)
    out, notes = [], []
    for cat, evs in by_cat.items():
        if len(evs) < 2:
            continue
        try:
            d = llm.chat_json(SEM_SYSTEM, "类别：%s\n事件列表：\n%s\n\n只输出 JSON。" % (cat, _lines(evs)), timeout=90)
        except Exception as ex:
            notes.append("语义扫描失败(%s): %s" % (cat, ex))
            continue
        ids = {e["event_id"] for e in evs}
        for g in (d.get("groups") or []):
            g2 = [x for x in (g.get("event_ids") or []) if x in ids]
            if len(g2) >= 2:
                out.append((g2, (g.get("reason") or "语义扫描")))
    return out, notes


def llm_partition(group_events, cat):
    """对一组候选做同一事件划分：返回 [[ev_id,...], ...]（≥2 条）。"""
    import llm
    d = llm.chat_json(PART_SYSTEM, "类别：%s\n候选事件：\n%s\n\n只输出 JSON。" % (cat, _lines(group_events)), timeout=90)
    ids = {e["event_id"] for e in group_events}
    groups = []
    for g in (d.get("groups") or []):
        g2 = [x for x in (g.get("event_ids") or []) if x in ids]
        if len(g2) >= 2:
            groups.append((g2, (g.get("reason") or "LLM 判同一事件")))
    return groups


def initial_groups(events, min_sim):
    """规则相似度分组 + 语义扫描分组，合并后的候选组（union-find）。"""
    parent = {e["event_id"]: e["event_id"] for e in events}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(events)):
        for j in range(i + 1, len(events)):
            a, b = events[i], events[j]
            if a.get("cat") != b.get("cat"):
                continue
            if cluster.title_sim(a.get("title", ""), b.get("title", "")) >= min_sim:
                union(a["event_id"], b["event_id"])

    sem, notes = llm_semantic_groups(events)
    for g, _reason in sem:
        for x in g[1:]:
            union(g[0], x)

    g = defaultdict(list)
    for e in events:
        g[find(e["event_id"])].append(e)
    return [v for v in g.values() if len(v) > 1], notes


def build_proposal(date, days, min_sim):
    import sources as S
    all_events = cluster.load_window_events(date, days)
    raws = _raws_index()
    groups, notes = initial_groups(all_events, min_sim)
    groups.sort(key=lambda g: (-len(g), g[0].get("event_id", "")))

    merges, kept, out_groups = [], [], []
    gi = 0
    for grp in groups:
        gi += 1
        cat = grp[0].get("cat", "")
        try:
            parts = llm_partition(grp, cat)
        except Exception as ex:
            notes.append("组划分失败(g%d): %s" % (gi, ex))
            parts = []
        by_id = {e["event_id"]: e for e in grp}
        covered = set()
        members_out = []
        for k, (ids, reason) in enumerate(parts, 1):
            sub = [by_id[i] for i in ids if i in by_id]
            if len(sub) < 2:
                continue
            canon = pick_canonical(sub, raws)
            covered.add(canon["event_id"])
            members_out.append({"event_id": canon["event_id"], "title": canon.get("title", ""),
                                "date": canon.get("date", ""), "proposed": "canonical",
                                "reason": "主事件（一手/成员多/最早）"})
            for e in sub:
                if e["event_id"] == canon["event_id"]:
                    continue
                covered.add(e["event_id"])
                merges.append({"group_id": "g%d-%d" % (gi, k),
                               "from_event_id": e["event_id"], "into_event_id": canon["event_id"],
                               "from_title": e.get("title", ""), "reason": reason})
                members_out.append({"event_id": e["event_id"], "title": e.get("title", ""),
                                    "date": e.get("date", ""), "proposed": "merge",
                                    "into": canon["event_id"], "reason": reason})
        # 未被划入任何合并簇的：保持独立
        for e in grp:
            if e["event_id"] in covered:
                continue
            kept.append({"group_id": "g%d" % gi, "event_id": e["event_id"],
                         "title": e.get("title", ""), "reason": "LLM 判定非同一事件"})
            members_out.append({"event_id": e["event_id"], "title": e.get("title", ""),
                                "date": e.get("date", ""), "proposed": "keep",
                                "reason": "LLM 判定非同一事件"})
        out_groups.append({"group_id": "g%d" % gi, "cat": cat,
                           "canonical": next((m["event_id"] for m in members_out if m["proposed"] == "canonical"), ""),
                           "members": members_out})

    ws, we = S.window_range(date, days)
    return {
        "date": date, "window": "%s 至 %s" % (ws, we),
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "min_sim": min_sim, "scanned_events": len(all_events),
        "groups": out_groups, "merges": merges, "kept": kept, "notes": notes,
    }


def main():
    ap = argparse.ArgumentParser(description="存量重复事件清洗（建议报告 / --apply 落库）")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    ap.add_argument("--window-days", type=int)
    ap.add_argument("--min-sim", type=float, default=0.26)
    ap.add_argument("--apply", action="store_true", help="按已生成的建议报告落库")
    ap.add_argument("--render", action="store_true", help="apply 后重渲染报告")
    a = ap.parse_args()

    import sources as S
    days = a.window_days or S.effective_window()
    pp = DB / "merge_proposals" / (a.date + ".json")

    if a.apply:
        if not pp.exists():
            raise SystemExit("!! 还没有建议报告：%s（先不带 --apply 运行生成）" % pp)
        prop = json.loads(pp.read_text(encoding="utf-8"))
        applied = skipped = 0
        for m in prop.get("merges", []):
            ok = cluster.mark_merged(m["from_event_id"], m["into_event_id"], m["reason"],
                                     date=a.date, method="llm-recluster")
            applied += 1 if ok else 0
            skipped += 0 if ok else 1
        print("已落库：合并 %d 条，跳过 %d 条（%s）" % (applied, skipped, pp))
        if a.render:
            import subprocess
            r = subprocess.run([sys.executable, str(ROOT / "run.py"), "--rebuild", "--date", a.date])
            sys.exit(r.returncode)
        return

    import llm
    if not llm.available():
        raise SystemExit("!! 未配置 DEEPSEEK_API_KEY，无法让 LLM 确认合并；请先在 .env 填 key")

    prop = build_proposal(a.date, days, a.min_sim)
    pp.parent.mkdir(parents=True, exist_ok=True)
    pp.write_text(json.dumps(prop, ensure_ascii=False, indent=2), encoding="utf-8")

    print("扫描事件 %d 条，候选组 %d 个，建议合并 %d 条，保持独立 %d 条"
          % (prop["scanned_events"], len(prop["groups"]), len(prop["merges"]), len(prop["kept"])))
    if prop.get("notes"):
        print("备注：" + "；".join(prop["notes"]))
    print("建议报告：%s\n" % pp)
    for g in prop["groups"]:
        print("[%s] %s" % (g["group_id"], g["cat"]))
        for m in g["members"]:
            tag = {"canonical": "主 ", "merge": "并 ", "keep": "留 "}.get(m["proposed"], "?  ")
            extra = ("-> " + m["into"]) if m.get("into") else ""
            print("   %s %s | %s | %s %s" % (tag, m["event_id"], m["title"][:34], extra,
                                             (m.get("reason") or "")[:46]))


if __name__ == "__main__":
    main()
