# -*- coding: utf-8 -*-
"""分析流水线：对「未入事件」的 raw_news 调 LLM 产出分类 / 观点 / 风险评级（高中低+文字）/ 摘要。

流程（含跨天同事件合并）：
  1. LLM 分类 + 标题 + 摘要 + 观点 + 风险（高中低 + 风险点 + basis 文字说明，不用分数）
  2. cluster.find_candidates()  同类别 + 标题相似度筛候选事件
  3. cluster.llm_confirm()      LLM 按 M1–M6 判定是否同一事件（拿不准返回 null 不合并）
  4. 命中 → 把该 raw 并入目标事件（不新建事件、不重复出现）
     未命中/灰区 → 新建事件 + 评级（与原来一致）
未配置 DEEPSEEK_API_KEY 时跳过（不编造）。

用法：
    py -3 tools/analyze.py --date 2026-12-17
    py -3 tools/analyze.py --date 2026-12-17 --limit 5
    py -3 tools/analyze.py --date 2026-12-17 --no-merge   # 只分析不合并
"""
import argparse, datetime, json, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "server")]

from common import DB, CATS, CAT_CODES, read_jsonl, append_jsonl, next_ids, all_days  # noqa: E402
import dates  # noqa: E402
import llm  # noqa: E402
import cluster  # noqa: E402

SYSTEM = """你是专业基金从业人员，对一条基金相关新闻做结构化分析。
只输出一个 JSON 对象，不要解释、不要 markdown 代码块。字段：
{
 "cat": "宏观政策|市场资金|行业产业|公司主体|海外跨境 之一",
 "title": "不超过40字的标题",
 "summary": "60~150字的事件概括，只陈述原文事实",
 "view": ["观点1", "观点2", "观点3"],
 "risk": null 或 {"level":"high|mid|low","points":["风险点1","风险点2"],"basis":"一句话评级依据"},
 "need_review": false
}
规则：
1. 5 标签唯一：宏观政策=货币财政与全市场制度；市场资金=行情/资金/债市/汇率商品盘面；行业产业=行业供需与行业统计；公司主体=单家公司公告/人事/处罚/产品；海外跨境=海外央行/数据/股市/地缘。
2. view 必须 1~3 句，每句一句话，结论先行：方向判断、核心逻辑、受益/受损方。
3. 风险：有风险才写 risk（level 三档 + 每条一句话的 points + 一句话 basis 文字说明）；无风险写 null，禁止硬凑低风险。
4. 事实必须来自给定原文标题与摘要，不得编造数据或链接；信息不足时 need_review=true 且 risk 可保守。
5. 不使用任何打分、分数、百分比评级。
6. 涉及影响推演时：点明直接原因与深层背景；引用历史同类事件或历史数据必须能标注来源与时间，无依据的不写、不编造；按基金类型传导时只写有明确影响逻辑或实质影响的类型，其余不写；不输出具体投资建议。"""


def pending_raws(date):
    raws = read_jsonl(DB / "raw_news" / (date + ".jsonl"))
    ref = set()
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            ref.update(e.get("member_raw_ids") or [])
    return [r for r in raws if r["raw_id"] not in ref]


def _existing_ids(kind):
    out = []
    for day in all_days(kind):
        for r in read_jsonl(DB / kind / (day + ".jsonl")):
            out.append(r.get("event_id") if kind == "events" else r.get("assessment_id"))
    return out


def _llm_analyze(raw, date):
    """调 LLM 产出单条 raw 的结构化分析（不读写库，可多线程并发调用）。"""
    user = "来源：%s\n标题：%s\n摘要/片段：%s\n日期：%s" % (
        (raw.get("source") or {}).get("name", "未知"), raw.get("title", ""),
        raw.get("summary", "") or "（无摘要，仅标题）", raw.get("published") or date)
    d = llm.chat_json(SYSTEM, user)
    cat = d.get("cat")
    if cat not in CATS:
        raise ValueError("LLM 返回非法 cat=%r" % cat)
    view = [str(x).strip() for x in (d.get("view") or []) if str(x).strip()]
    if not (1 <= len(view) <= 3):
        raise ValueError("view 需 1~3 句，实际 %d" % len(view))
    risk = d.get("risk")
    level, points, basis = "unrated", [], ""
    if isinstance(risk, dict) and risk.get("level") in ("high", "mid", "low"):
        points = [str(p).strip() for p in (risk.get("points") or []) if str(p).strip()]
        basis = str(risk.get("basis") or "").strip()
        if not points or not basis:
            raise ValueError("有 level 但缺 risk points 或 basis")
        level = risk["level"]
    return {"d": d, "llm_cat": cat, "view": view, "level": level,
            "points": points, "basis": basis}


def analyze_one(raw, date, allow_merge=True, cat_override=None, force_review=False, pre=None):
    """分析一条 raw。返回统一 dict：
    {"status":"merged"|"created", "event_id","title","cat","llm_cat","level","view","risk_points","basis","reason"}
    cat_override：用户指定板块（5 标签之一）时覆盖自动分类；llm_cat 始终记录自动分类结果。
    force_review：强制标记 need_review（如未核实链接经用户确认后录入）。
    pre：已由 _llm_analyze 预取的分析结果（并发批处理时传入，避免重复调 LLM）。"""
    if pre is None:
        pre = _llm_analyze(raw, date)
    d = pre["d"]
    llm_cat = pre["llm_cat"]
    cat = cat_override if cat_override in CATS else llm_cat
    view = pre["view"]
    level, points, basis = pre["level"], pre["points"], pre["basis"]

    # ---- 聚类合并：同类别 + 标题相似候选 → LLM 按 M1–M6 确认 ----
    if allow_merge:
        cands = cluster.find_candidates(d.get("title") or raw.get("title", ""), cat,
                                        cluster.load_window_events(date))
        if cands:
            dec = cluster.llm_confirm(d.get("title") or raw.get("title", ""),
                                      d.get("summary") or raw.get("summary", ""), cands)
            if dec.get("merge_with"):
                target = cluster.merge_raw_into(dec["merge_with"], raw,
                                                "M判定：" + (dec.get("reason") or "LLM 判定同一事件"),
                                                date=date, method="llm")
                if target is not None:
                    old = _latest_assessment(target["event_id"]) or {}
                    return {
                        "status": "merged", "event_id": target["event_id"],
                        "title": target.get("title", ""), "cat": target.get("cat", ""),
                        "llm_cat": llm_cat,
                        "level": old.get("level", "unrated"), "view": old.get("view") or [],
                        "risk_points": old.get("risk_points") or [],
                        "basis": old.get("basis", ""),
                        "reason": dec.get("reason", ""),
                    }

    ev_ids = _existing_ids("events")
    as_ids = _existing_ids("assessments")
    eid = next_ids("ev", date, ev_ids, 1)[0]
    aid = next_ids("as", date, as_ids, 1)[0]
    pub_date = raw.get("pub_date") or None
    ev = {
        "event_id": eid, "date": date, "cat": cat, "cat_code": CAT_CODES[CATS.index(cat)],
        "section_index": CATS.index(cat),
        "title": d.get("title") or raw.get("title", ""),
        "url": raw.get("url", ""),
        "summary": d.get("summary", ""),
        "date_label": dates.format_label(pub_date) if pub_date else "",
        "pub_date": pub_date,
        "member_raw_ids": [raw["raw_id"]],
        "merge_reason": "auto: 单条 raw 独立事件（analyze.py）",
        "series_id": "", "need_review": bool(d.get("need_review", False)) or bool(force_review),
    }
    asm = {
        "assessment_id": aid, "event_id": eid, "date": date, "level": level,
        "view": view,
        "risk_points": [{"text": p} for p in points],
        "evidence_urls": [raw.get("url", "")],
        "assessor": "agent", "revision": 1,
        "reason": "analyze.py 自动分析（LLM）", "reason_source": "llm",
        "basis": basis, "pattern_key": "",
    }
    append_jsonl(DB / "events" / (date + ".jsonl"), [ev])
    append_jsonl(DB / "assessments" / (date + ".jsonl"), [asm])
    return {"status": "created", "event_id": eid, "title": ev["title"], "cat": cat,
            "llm_cat": llm_cat,
            "level": level, "view": view, "risk_points": asm["risk_points"], "basis": basis,
            "reason": "", "need_review": ev["need_review"]}


def _latest_assessment(event_id):
    best = None
    for day in all_days("assessments"):
        for a in read_jsonl(DB / "assessments" / (day + ".jsonl")):
            if a.get("event_id") != event_id:
                continue
            if best is None or a.get("revision", 1) >= best.get("revision", 1):
                best = a
    return best


REANALYZE_MARKER = "全量重分析：按新规则重做影响分析（历史对照 + 基金类型传导）"


def _active_events():
    events = []
    for day in all_days("events"):
        for e in read_jsonl(DB / "events" / (day + ".jsonl")):
            if not e.get("merged_into"):
                events.append(e)
    return events


def _raw_index():
    out = {}
    for day in all_days("raw_news"):
        for r in read_jsonl(DB / "raw_news" / (day + ".jsonl")):
            out[r["raw_id"]] = r
    return out


def _latest_assessments():
    best = {}
    for day in all_days("assessments"):
        for a in read_jsonl(DB / "assessments" / (day + ".jsonl")):
            if a.get("superseded_by"):
                continue
            cur = best.get(a["event_id"])
            if cur is None or a.get("revision", 1) >= cur.get("revision", 1):
                best[a["event_id"]] = a
    return best


def _event_payload(event, raws):
    """把事件及其成员报道拼成 LLM 分析输入（与单条 raw 同格式）。"""
    member_ids = event.get("member_raw_ids") or []
    main = raws.get(member_ids[0]) if member_ids else None
    if main is None:
        main = {"source": {}, "summary": "", "published": event.get("pub_date") or ""}
    summary = event.get("summary") or main.get("summary") or ""
    others = []
    for rid in member_ids[1:]:
        r = raws.get(rid)
        if r and r.get("title") and r["title"] not in others:
            others.append(r["title"])
    if others:
        summary += "（同事件其他报道标题：" + "；".join(others[:4]) + "）"
    return {"source": main.get("source") or {}, "title": event.get("title", ""),
            "summary": summary,
            "published": main.get("published") or event.get("pub_date") or ""}


def _reanalyze_call(payload, date):
    last = None
    for _ in range(2):
        try:
            return _llm_analyze(payload, date)
        except Exception as e:
            last = e
            time.sleep(1.0)
    raise last


def reanalyze_all(date):
    """对全部未合并事件重新生成观点与风险评级，追加更高 revision 的 assessment（可断点续跑）。"""
    if not llm.available():
        print("!! 未配置 DEEPSEEK_API_KEY，跳过全量重分析")
        return
    all_events = _active_events()
    raws, latest = _raw_index(), _latest_assessments()
    events = [e for e in all_events
              if (latest.get(e["event_id"]) or {}).get("reason") != REANALYZE_MARKER]
    print("全量重分析：未合并事件 %d 个，已完成跳过 %d 个，本轮重分析 %d 个"
          % (len(all_events), len(all_events) - len(events), len(events)), flush=True)
    if not events:
        return
    ids = [a.get("assessment_id") for day in all_days("assessments")
           for a in read_jsonl(DB / "assessments" / (day + ".jsonl"))]
    done = fail = 0
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_reanalyze_call, _event_payload(e, raws), date): e for e in events}
        for fut in as_completed(futs):
            ev = futs[fut]
            old = latest.get(ev["event_id"]) or {}
            try:
                res = fut.result()
            except Exception as e:
                fail += 1
                print("  FAIL %s %s：%s" % (ev["event_id"], ev.get("title", "")[:24], e), flush=True)
                continue
            aid = next_ids("as", date, ids, 1)[0]
            ids.append(aid)
            rec = {
                "assessment_id": aid, "event_id": ev["event_id"], "date": date,
                "level": res["level"], "view": res["view"],
                "risk_points": [{"text": p} for p in res["points"]],
                "evidence_urls": old.get("evidence_urls") or [ev.get("url", "")],
                "assessor": "agent", "revision": int(old.get("revision", 1)) + 1,
                "reason": REANALYZE_MARKER, "reason_source": "llm",
                "basis": res["basis"], "pattern_key": old.get("pattern_key", ""),
            }
            append_jsonl(DB / "assessments" / (date + ".jsonl"), [rec])
            done += 1
            if done % 25 == 0 or done == len(events):
                print("  进度：%d/%d 完成（失败 %d）" % (done, len(events), fail), flush=True)
    print("全量重分析完成：成功 %d / 失败 %d / 总计 %d" % (done, fail, len(events)))


def main():
    ap = argparse.ArgumentParser(description="待分析 raw → events/assessments（LLM，含聚类合并）")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    ap.add_argument("--limit", type=int, default=0, help="最多分析多少条；0=不限（默认一次处理完当日全部待分析 raw）")
    ap.add_argument("--no-merge", action="store_true", help="只分析不做同事件合并")
    ap.add_argument("--reanalyze", action="store_true",
                    help="全量重新分析：对全部未合并事件重新生成观点与风险评级（追加更高 revision，可断点续跑）")
    a = ap.parse_args()

    if a.reanalyze:
        reanalyze_all(a.date)
        return

    raws = pending_raws(a.date)
    if not raws:
        print("没有待分析的 raw_news（%s）" % a.date)
        return
    if not llm.available():
        print("!! 未配置 DEEPSEEK_API_KEY，跳过自动分析；待分析 raw=%d 条（在 .env 填写后重试）" % len(raws))
        return
    todo = raws if a.limit <= 0 else raws[:a.limit]
    print("待分析 raw=%d 条，本轮处理 %d 条" % (len(raws), len(todo)))
    # 第一阶段：并发预取 LLM 分析结果（最耗时的网络等待并行；只调模型不写库）
    workers = min(4, len(todo))
    pre = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [(r, ex.submit(_llm_analyze, r, a.date)) for r in todo]
        for r, fut in futs:
            try:
                pre[r["raw_id"]] = (True, fut.result())
            except Exception as e:
                pre[r["raw_id"]] = (False, e)
    # 第二阶段：按原顺序串行落库 + 聚类合并（保证编号/文件写入不冲突）
    ok = merged = fail = 0
    for r in todo:
        done, val = pre[r["raw_id"]]
        try:
            if not done:
                raise val
            res = analyze_one(r, a.date, allow_merge=not a.no_merge, pre=val)
            ok += 1
            if res["status"] == "merged":
                merged += 1
                print("  MERGE %s -> %s [%s] %s（%s）" % (r.get("raw_id"), res["event_id"], res["level"],
                                                       res["title"][:24], (res.get("reason") or "")[:40]))
            else:
                print("  NEW   %s [%s] %s -> %s" % (res["event_id"], res["level"], res["cat"], res["title"][:28]))
        except Exception as e:
            fail += 1
            print("  FAIL %s: %s" % (r.get("raw_id"), e))
    print("分析完成：成功 %d（其中并入已有事件 %d）/ 失败 %d / 剩余待分析 %d"
          % (ok, merged, fail, max(0, len(raws) - ok - fail)))


if __name__ == "__main__":
    main()
