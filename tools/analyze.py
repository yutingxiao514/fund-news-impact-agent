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
    py -3 tools/analyze.py --correlate --date 2026-12-23  # 关联推演：近30天最多5条相关新闻，融合风险点
"""
import argparse, datetime, json, re, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path[:0] = [str(HERE), str(ROOT / "server")]

from common import DB, CATS, CAT_CODES, read_jsonl, append_jsonl, next_ids, all_days  # noqa: E402
import dates  # noqa: E402
import llm  # noqa: E402
import cluster  # noqa: E402
import related  # noqa: E402

SUBTAGS = ["ETF", "科技", "AI", "黄金"]

SYSTEM = """你是专业基金从业人员，对一条基金相关新闻做结构化分析。
只输出一个 JSON 对象，不要解释、不要 markdown 代码块。字段：
{
 "cat": "宏观政策|市场资金|行业产业|公司主体|海外跨境 之一",
 "tags": ["ETF", "科技", "AI", "黄金" 中命中的二级分类，可多选，无命中为空数组],
 "title": "不超过40字的标题",
 "summary": "60~150字的事件概括，只陈述原文事实",
 "view": ["观点1", "观点2", "观点3"],
 "risk": null 或 {"level":"high|mid|low","points":["风险点1","风险点2"],"basis":"一句话评级依据"},
 "need_review": false
}
规则：
1. 5 标签唯一：宏观政策=货币财政与全市场制度；市场资金=行情/资金/债市/汇率商品盘面；行业产业=行业供需与行业统计；公司主体=单家公司公告/人事/处罚/产品；海外跨境=海外央行/数据/股市/地缘。
2. view 必须 1~3 句，每句一句话，结论先行：方向判断、核心逻辑、受益/受损方。
3. 风险指「对基金产品/基金投资者的影响风险」（净值、持仓、流动性、收益受损等），不是新闻本身的负面程度或宏观不确定性：只有能明确传导到具体基金类型/持仓并造成不利影响时才写 risk（level 三档 + 每条一句话的 points + 一句话 basis 文字说明）；事件偏正面或中性、仅存在落地不确定性、没有明确基金受损路径的写 null，禁止硬凑风险点或抬高等级。
4. 事实必须来自给定原文标题与摘要，不得编造数据或链接；信息不足时 need_review=true 且 risk 可保守。
5. 不使用任何打分、分数、百分比评级。
6. 涉及影响推演时：点明直接原因与深层背景；引用历史同类事件或历史数据必须能标注来源与时间，无依据的不写、不编造；按基金类型传导时只写有明确影响逻辑或实质影响的类型，其余不写；不输出具体投资建议。
7. tags 只从给定标题与摘要判断，可多选也可为空；不属于 ETF/科技/AI/黄金 的不要硬凑。"""

CORRELATE_MARKER = "关联分析：结合近30天相关新闻融合风险点"
CORRELATE_DAYS = 30
CORRELATE_TOP_N = 5
CORRELATE_BATCH = 4
LEVEL_RANK = {"low": 1, "mid": 2, "high": 3}

CORRELATE_SYSTEM = """你是专业基金从业人员，需要对多条目标新闻分别做「跨新闻关联推演」，找出风险点并融合进各自风险点清单。
输入会给出多条目标新闻（每条含 event_id、目标新闻内容、已有观点/风险、以及它近30天最多5条关联新闻）。
只输出一个 JSON 对象，不要解释、不要 markdown 代码块。格式：
{"results":[{"event_id":"目标事件ID","new_points":["风险点描述"],"level":"high|mid|low"或null,"basis":"一句话评级依据（无新增风险且等级未变时留空字符串）","related_used":[{"event_id":"关联事件ID","reason":"它与目标新闻如何关联、影响了什么风险判断"}]}]}
规则（对每条目标新闻分别适用）：
1. new_points 只写「在原风险点之外、由目标新闻与它的关联新闻共同推演出」的新增风险点，不要重复目标新闻原有的风险点；0~3 条，无新增就返回空数组。
2. 每条 new_points 控制在100字左右（80~120字），直接写清风险点在哪里（哪个业务环节、哪类基金/产品会受影响）和传导路径/后果（如 海外加息→美元走强→黄金承压→黄金ETF资金流出）；不要加「【关联推演】」「【推演】」等任何标签，也不要在句末写关联新闻的日期和标题（关联新闻会由页面单独以链接形式展示）。
3. 只有与目标新闻存在明确逻辑关联（同一公司/行业/产品、上下游传导、同一政策或宏观变量等）才可推演；仅仅题材相近不硬凑；若关联新闻只是补充背景、没有落到具体基金产品/持仓的不利影响，不写 new_points、不升级。
4. 事实只能来自给定的目标新闻与该条的关联新闻，不得编造数据、来源、链接或历史；关联依据不足就返回空数组。
5. level 是「对基金产品/基金投资者的影响风险」等级，不是新闻本身的负面程度或不确定性：不得低于该目标新闻原等级（原等级会在输入中给出）；只有关联新闻能明确证明新增风险会实质传导到具体基金产品/持仓、且影响明显加大时才上调，仅信息不足、落地不确定或间接影响不构成上调理由；原无等级且没有明确基金受损路径时保持 null，只有明确潜在影响时才可给 low，确属实质影响才给 mid 或 high。
6. basis：只有新增了风险点或调整了等级时，给一句话风险等级依据，直接说明对基金的影响逻辑（哪类基金/持仓、受什么影响、后果）；不要写「新增了几条推断」「关联推演显示」「均属推演」「维持 mid」等元描述；否则返回空字符串。
7. 不使用任何打分、分数、百分比评级；不输出具体投资建议；事实与推演分离，推演内容不得写成既成事实。
8. 输入几条目标新闻就必须输出几条结果，每条带对应 event_id，不得遗漏。"""

TAG_SYSTEM = """你是基金新闻二级分类员。把每条新闻归入以下二级分类（可多选，也可为空）：
- ETF：ETF 产品、指数基金、被动投资、ETF 资金流/发行/上市/交易等
- 科技：科技产业与科技股（半导体、算力、软件、互联网、通信、电子、机器人等）
- AI：人工智能（大模型、AI 应用、算力芯片与 AI 基础设施、AI 监管等）
- 黄金：黄金、金价、黄金 ETF、贵金属等
只按给定标题与摘要判断，不属于以上任何一类返回空数组，不得编造。
只输出一个 JSON 对象，不要解释、不要 markdown 代码块：
{"results":[{"id":"事件ID","tags":["ETF"]}]}
每个输入事件都必须有一条对应结果。"""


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
    tags = []
    for t in (d.get("tags") or []):
        t = str(t).strip()
        if t in SUBTAGS and t not in tags:
            tags.append(t)
    return {"d": d, "llm_cat": cat, "view": view, "level": level,
            "points": points, "basis": basis, "tags": tags}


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
    tags = list(pre.get("tags") or [])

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
                    merged_tags = list(dict.fromkeys(list(target.get("tags") or []) + tags))
                    if merged_tags != list(target.get("tags") or []):
                        _update_event_tags(target["event_id"], merged_tags)
                    old = _latest_assessment(target["event_id"]) or {}
                    return {
                        "status": "merged", "event_id": target["event_id"],
                        "title": target.get("title", ""), "cat": target.get("cat", ""),
                        "llm_cat": llm_cat,
                        "level": old.get("level", "unrated"), "view": old.get("view") or [],
                        "risk_points": old.get("risk_points") or [],
                        "basis": old.get("basis", ""),
                        "reason": dec.get("reason", ""), "tags": merged_tags,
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
        "tags": tags,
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
            "reason": "", "need_review": ev["need_review"], "tags": tags}


def _latest_assessment(event_id):
    best = None
    for day in all_days("assessments"):
        for a in read_jsonl(DB / "assessments" / (day + ".jsonl")):
            if a.get("event_id") != event_id:
                continue
            if best is None or a.get("revision", 1) >= best.get("revision", 1):
                best = a
    return best


def _update_event_tags(event_id, tags):
    """把二级标签写回事件记录（原地更新该事件所在日期文件）。"""
    day = cluster._find_event_file(event_id)
    if not day:
        return False
    p = DB / "events" / (day + ".jsonl")
    events = read_jsonl(p)
    changed = False
    for e in events:
        if e.get("event_id") == event_id:
            if list(e.get("tags") or []) != list(tags):
                e["tags"] = list(tags)
                changed = True
            break
    if changed:
        with p.open("w", encoding="utf-8") as f:
            for e in events:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return changed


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


def _points_to_texts(points):
    out = []
    for p in points or []:
        t = (p.get("text") if isinstance(p, dict) else str(p)) or ""
        t = t.strip()
        if t and t not in out:
            out.append(t)
    return out


def _correlate_input(ev, old, rels):
    """拼关联推演的 LLM 输入（目标新闻 + 已有风险 + 最多5条关联新闻）。"""
    old_level = old.get("level") if old.get("level") in LEVEL_RANK else None
    old_points = _points_to_texts(old.get("risk_points"))
    lines = [
        "目标新闻：",
        "日期：%s｜板块：%s｜二级标签：%s" % (
            ev.get("pub_date") or ev.get("date") or "", ev.get("cat") or "",
            "、".join(ev.get("tags") or []) or "无"),
        "标题：%s" % (ev.get("title") or ""),
        "摘要：%s" % (ev.get("summary") or "（无摘要）"),
        "当前观点：%s" % ("；".join(old.get("view") or []) or "无"),
        "当前风险等级：%s" % (old_level or "无"),
        "当前风险点：%s" % ("；".join(old_points) or "无"),
        "当前评级依据：%s" % (old.get("basis") or "无"),
        "",
        "近期关联新闻（近30天内，最多5条，仅作为关联推演依据）：",
    ]
    for i, r in enumerate(rels, 1):
        lines.append("%d. [%s] 日期：%s｜板块：%s｜二级标签：%s｜标题：%s｜摘要：%s｜关联线索：%s" % (
            i, r.get("event_id"), r.get("pub_date"), r.get("cat"),
            "、".join(r.get("tags") or []) or "无", r.get("title"),
            r.get("summary") or "（无摘要）", "、".join(r.get("shared") or []) or "标题相似"))
    return "\n".join(lines)


def _parse_corr_item(raw):
    pts = raw.get("new_points") or []
    if isinstance(pts, str):
        pts = [pts]
    pts = [str(x).strip() for x in pts if str(x).strip()][:3]
    out_pts = []
    for p in pts:
        # 去掉任何标签前缀与句末关联新闻引用（相关新闻由页面单独展示）
        p = re.sub(r"^【(?:关联)?推演】\s*", "", p)
        p = re.sub(r"\s*[（(]关联[：:].*[）)]\s*$", "", p).strip()
        if p and p not in out_pts:
            out_pts.append(p)
    lvl = raw.get("level")
    if lvl not in LEVEL_RANK:
        lvl = None
    used = []
    for x in (raw.get("related_used") or []):
        if isinstance(x, dict) and x.get("event_id"):
            used.append({"event_id": str(x["event_id"]), "reason": str(x.get("reason") or "")[:160]})
    return {"new_points": out_pts, "level": lvl,
            "basis": str(raw.get("basis") or "").strip(), "related_used": used[:5]}


def _correlate_batch_call(batch):
    """一批（最多4条）目标新闻一次调用 LLM；返回 {event_id: 解析结果}。"""
    parts = ["请对以下 %d 条目标新闻分别做关联推演，严格按系统要求输出 results JSON（每条都要有对应结果）：" % len(batch)]
    for i, (ev, old, rels) in enumerate(batch, 1):
        parts.append("\n===== 目标 %d（event_id=%s）=====" % (i, ev["event_id"]))
        parts.append(_correlate_input(ev, old, rels))
    parts.append("\n请输出 {\"results\":[...]}，results 数量必须为 %d。" % len(batch))
    user = "\n".join(parts)
    last = None
    for _ in range(2):
        try:
            raw = llm.chat_json(CORRELATE_SYSTEM, user, timeout=180)
            rows = raw.get("results")
            if not isinstance(rows, list):
                raise ValueError("缺少 results 数组")
            out = {}
            for r in rows:
                if isinstance(r, dict) and r.get("event_id"):
                    out[str(r["event_id"])] = _parse_corr_item(r)
            if not out:
                raise ValueError("results 为空")
            return out
        except Exception as e:
            last = e
            time.sleep(1.0)
    raise last


def correlate_all(date, limit=0, since=None):
    """关联推演：对未合并事件结合近30天关联新闻，将推演出的风险点融合进风险点并追加新 revision。

    断点续跑：最新 assessment 的 reason 已是 CORRELATE_MARKER 的事件跳过。
    每条最多关联 5 条（可跨日期、跨板块），时间范围以目标事件日期为中心前后 30 天。
    """
    if not llm.available():
        print("!! 未配置 DEEPSEEK_API_KEY，跳过关联推演")
        return
    all_events = _active_events()
    if since:
        all_events = [e for e in all_events if (e.get("pub_date") or e.get("date") or "") >= since]
    latest = _latest_assessments()
    todo = [e for e in all_events
            if (latest.get(e["event_id"]) or {}).get("reason") != CORRELATE_MARKER]
    todo.sort(key=lambda e: (e.get("pub_date") or e.get("date") or "", e.get("event_id") or ""), reverse=True)
    total_todo = len(todo)
    if limit and limit > 0:
        todo = todo[:limit]
    print("关联推演：事件 %d 个，已完成跳过 %d 个，本轮处理 %d 个（关联范围：近%d天，最多%d条）"
          % (len(all_events), len(all_events) - total_todo, len(todo), CORRELATE_DAYS, CORRELATE_TOP_N),
          flush=True)
    if not todo:
        return
    idx = related.get_index(max_days=CORRELATE_DAYS, top_n=CORRELATE_TOP_N, refresh=True)
    tasks = []
    for e in todo:
        rels = idx.related_for(e["event_id"])
        if rels:
            tasks.append((e, rels))
    no_rel = len(todo) - len(tasks)
    print("  有可关联新闻的事件 %d 个，无关联跳过 %d 个" % (len(tasks), no_rel), flush=True)
    if not tasks:
        return
    ids = [a.get("assessment_id") for day in all_days("assessments")
           for a in read_jsonl(DB / "assessments" / (day + ".jsonl"))]
    done = fail = 0
    batches = []
    for i in range(0, len(tasks), CORRELATE_BATCH):
        chunk = []
        for e, rels in tasks[i:i + CORRELATE_BATCH]:
            old = latest.get(e["event_id"]) or {}
            chunk.append((e, old, rels))
        batches.append(chunk)
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(_correlate_batch_call, chunk): chunk for chunk in batches}
        for fut in as_completed(futs):
            chunk = futs[fut]
            try:
                resmap = fut.result()
            except Exception as ex2:
                fail += len(chunk)
                print("  FAIL batch(%d条)：%s" % (len(chunk), ex2), flush=True)
                continue
            for e, old, rels in chunk:
                res = resmap.get(e["event_id"])
                if not res:
                    fail += 1
                    print("  MISS %s %s（批量结果缺该条）" % (e["event_id"], (e.get("title") or "")[:24]), flush=True)
                    continue
                old_level = old.get("level") if old.get("level") in LEVEL_RANK else None
                old_points = _points_to_texts(old.get("risk_points"))
                new_points = [p for p in res["new_points"] if p not in old_points]
                all_points = old_points + new_points
                level = old_level
                if res["level"] and (not level or LEVEL_RANK[res["level"]] > LEVEL_RANK[level]):
                    level = res["level"]
                if not level and all_points:
                    level = res["level"] or "low"
                changed_level = (level or "unrated") != (old_level or "unrated")
                basis = old.get("basis") or ""
                if (new_points or changed_level) and res.get("basis"):
                    basis = res["basis"]
                rev_old = int(old.get("revision", 1) or 1)
                aid = next_ids("as", date, ids, 1)[0]
                ids.append(aid)
                urls = []
                for u in list(old.get("evidence_urls") or []) + [e.get("url")] + [r.get("url") for r in rels]:
                    if u and u not in urls:
                        urls.append(u)
                rec = {
                    "assessment_id": aid, "event_id": e["event_id"], "date": date,
                    "level": level or "unrated", "view": old.get("view") or [],
                    "risk_points": [{"text": t} for t in all_points],
                    "evidence_urls": urls,
                    "assessor": "agent", "revision": rev_old + 1 if old else 1,
                    "reason": CORRELATE_MARKER, "reason_source": "llm",
                    "basis": basis, "pattern_key": old.get("pattern_key", ""),
                    "correlation": {
                        "window_days": CORRELATE_DAYS,
                        "related": [{"event_id": r.get("event_id"), "title": r.get("title"),
                                     "pub_date": r.get("pub_date"), "cat": r.get("cat"),
                                     "url": r.get("url"), "shared": r.get("shared") or []} for r in rels],
                        "related_used": res.get("related_used") or [],
                        "new_points": new_points,
                    },
                }
                append_jsonl(DB / "assessments" / (date + ".jsonl"), [rec])
                done += 1
                if done % 10 == 0 or done == len(tasks):
                    print("  进度：%d/%d 完成（失败 %d）" % (done, len(tasks), fail), flush=True)
    print("关联推演完成：成功 %d / 失败 %d / 无关联跳过 %d / 本轮候选 %d"
          % (done, fail, no_rel, len(tasks)), flush=True)


TAG_BATCH = 15


def _clean_tags(values):
    out = []
    for t in values or []:
        t = str(t).strip()
        if t in SUBTAGS and t not in out:
            out.append(t)
    return out


def _tag_batch(batch):
    lines = []
    for e in batch:
        lines.append("%s | %s | %s" % (e["event_id"], e.get("title", ""),
                                       (e.get("summary") or "")[:160]))
    user = "请为以下 %d 条事件打二级标签：\n%s\n只输出 JSON。" % (len(batch), "\n".join(lines))
    last = None
    for _ in range(3):
        try:
            d = llm.chat_json(TAG_SYSTEM, user, timeout=90)
            rows = d.get("results")
            if not isinstance(rows, list):
                raise ValueError("缺少 results 数组")
            got = {}
            for r in rows:
                if isinstance(r, dict) and r.get("id"):
                    got[str(r["id"])] = _clean_tags(r.get("tags"))
            missing = [e["event_id"] for e in batch if e["event_id"] not in got]
            if missing:
                raise ValueError("缺少 %d 条结果：%s" % (len(missing), ",".join(missing[:3])))
            return got
        except Exception as e:
            last = e
            time.sleep(1.0)
    raise last


def tag_all():
    """调用 LLM 为全部未合并事件重新打二级标签（ETF/科技/AI/黄金），写回事件记录。"""
    if not llm.available():
        print("!! 未配置 DEEPSEEK_API_KEY，跳过全量打标")
        return
    events = _active_events()
    print("全量二级标签：待打标事件 %d 个" % len(events), flush=True)
    batches = [events[i:i + TAG_BATCH] for i in range(0, len(events), TAG_BATCH)]
    results, failed = {}, 0
    with ThreadPoolExecutor(max_workers=3) as ex:
        futs = {ex.submit(_tag_batch, b): b for b in batches}
        for i, fut in enumerate(as_completed(futs), 1):
            batch = futs[fut]
            try:
                results.update(fut.result())
            except Exception as e:
                failed += len(batch)
                print("  FAIL 批次 %d（%d 条）：%s" % (i, len(batch), e), flush=True)
            if i % 5 == 0 or i == len(batches):
                print("  批次进度：%d/%d（失败事件 %d）" % (i, len(batches), failed), flush=True)
    updated = 0
    for day in all_days("events"):
        p = DB / "events" / (day + ".jsonl")
        rows = read_jsonl(p)
        changed = False
        for e in rows:
            if e.get("event_id") in results:
                tags = results[e["event_id"]]
                if list(e.get("tags") or []) != tags:
                    e["tags"] = tags
                    updated += 1
                changed = True
        if changed:
            with p.open("w", encoding="utf-8") as f:
                for e in rows:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
    counts = {t: 0 for t in SUBTAGS}
    for e in events:
        for t in results.get(e["event_id"], []):
            counts[t] += 1
    print("全量二级标签完成：已写入 %d 条 / 失败 %d 条 / 分类分布 %s"
          % (updated, failed, counts), flush=True)


def main():
    ap = argparse.ArgumentParser(description="待分析 raw → events/assessments（LLM，含聚类合并）")
    ap.add_argument("--date", default=datetime.date.today().isoformat())
    ap.add_argument("--limit", type=int, default=0, help="最多分析多少条；0=不限（默认一次处理完当日全部待分析 raw）")
    ap.add_argument("--no-merge", action="store_true", help="只分析不做同事件合并")
    ap.add_argument("--reanalyze", action="store_true",
                    help="全量重新分析：对全部未合并事件重新生成观点与风险评级（追加更高 revision，可断点续跑）")
    ap.add_argument("--tag-all", action="store_true",
                    help="全量重新打二级标签（ETF/科技/AI/黄金），写回 events")
    ap.add_argument("--correlate", action="store_true",
                    help="关联推演：结合近30天最多5条相关新闻（跨日期跨板块），把推演出的风险点融合进风险点")
    ap.add_argument("--since", default="", help="仅处理发布日期不早于该日期的事件（YYYY-MM-DD，配合 --correlate）")
    a = ap.parse_args()

    if a.reanalyze:
        reanalyze_all(a.date)
        return
    if a.tag_all:
        tag_all()
        return
    if a.correlate:
        correlate_all(a.date, limit=a.limit, since=a.since or None)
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
