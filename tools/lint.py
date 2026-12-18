# -*- coding: utf-8 -*-
"""校验 db/ 与导出视图：schema、枚举、必填、引用完整性、URL 铁律。

用法：
    py -3 tools/lint.py            # 有 error 则退出码 1
    py -3 tools/lint.py --quiet     # 只打印汇总

零第三方依赖：内置一个极简 JSON Schema 子集校验器
（支持 type / required / properties / enum / pattern / minLength / minItems / maxItems / items）。
"""
import argparse, json, re, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DB, SCHEMAS, CATS, read_jsonl, all_days, norm_url, ROOT

LEVELS = ("high", "mid", "low", "unrated")
BLACK = ("guba.eastmoney.com", "caifuhao.eastmoney.com", "cls.cn/subject/",
         "fundmarket.com.cn/zgyw/", "/gundong/", "kx-tag-detail")
TYPES = {"object": dict, "array": list, "string": str, "boolean": bool,
         "number": (int, float)}


def validate(obj, sch, path="$"):
    errs = []
    t = sch.get("type")
    if t:
        py_t = TYPES.get(t)
        if py_t and (not isinstance(obj, py_t) or (t == "number" and isinstance(obj, bool))):
            return ["%s 类型应为 %s，实际 %s" % (path, t, type(obj).__name__)]
    if "enum" in sch and obj not in sch["enum"]:
        errs.append("%s 取值 %r 不在枚举 %s 内" % (path, obj, sch["enum"]))
    if isinstance(obj, str):
        if "minLength" in sch and len(obj) < sch["minLength"]:
            errs.append("%s 长度 %d < minLength %d" % (path, len(obj), sch["minLength"]))
        if "pattern" in sch and not re.search(sch["pattern"], obj):
            errs.append("%s 不匹配 pattern %s（值 %r）" % (path, sch["pattern"], obj[:60]))
    if isinstance(obj, list):
        if "minItems" in sch and len(obj) < sch["minItems"]:
            errs.append("%s 元素数 %d < minItems %d" % (path, len(obj), sch["minItems"]))
        if "maxItems" in sch and len(obj) > sch["maxItems"]:
            errs.append("%s 元素数 %d > maxItems %d" % (path, len(obj), sch["maxItems"]))
        if "items" in sch:
            for i, x in enumerate(obj):
                errs += validate(x, sch["items"], "%s[%d]" % (path, i))
    if isinstance(obj, dict):
        for k in sch.get("required", []):
            if k not in obj or obj[k] in (None, "", []):
                errs.append("%s 缺少必填字段 %s" % (path, k))
        for k, sub in (sch.get("properties") or {}).items():
            if k in obj and obj[k] is not None:
                errs += validate(obj[k], sub, "%s.%s" % (path, k))
    return errs


def load_schema(name):
    return json.loads((SCHEMAS / (name + ".schema.json")).read_text(encoding="utf-8"))


def main():
    ap = argparse.ArgumentParser(description="FundNews 数据校验")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    errors, warns = [], []
    schemas = {"raw_news": load_schema("raw_news"),
               "events": load_schema("event"),
               "assessments": load_schema("assessment")}

    data = {k: [] for k in schemas}
    for kind, sch in schemas.items():
        for day in all_days(kind):
            p = DB / kind / (day + ".jsonl")
            for i, rec in enumerate(read_jsonl(p), 1):
                rec["_at"] = "%s:%d" % (p.name, i)
                data[kind].append(rec)
                for e in validate(rec, sch):
                    errors.append("[%s] %s" % (rec["_at"], e))

    # 引用完整性
    raw_ids = {r.get("raw_id") for r in data["raw_news"]}
    ev_ids = {e.get("event_id") for e in data["events"]}
    for e in data["events"]:
        for rid in e.get("member_raw_ids", []):
            if rid not in raw_ids:
                errors.append("[%s] event %s 引用了不存在的 raw %s" % (e["_at"], e["event_id"], rid))
        if e.get("cat") not in CATS:
            errors.append("[%s] event %s 一级标签非法：%r" % (e["_at"], e["event_id"], e.get("cat")))
    for s in data["assessments"]:
        if s.get("event_id") not in ev_ids:
            errors.append("[%s] assessment %s 指向不存在的 event %s" % (s["_at"], s["assessment_id"], s["event_id"]))

    # 业务规则
    by_event = {}
    for s in data["assessments"]:
        by_event.setdefault(s["event_id"], []).append(s)
        v = s.get("view") or []
        if not (1 <= len(v) <= 3):
            errors.append("[%s] %s view 需 1~3 句，实际 %d" % (s["_at"], s["assessment_id"], len(v)))
        for j, line in enumerate(v):
            if not str(line).strip():
                errors.append("[%s] %s view[%d] 为空" % (s["_at"], s["assessment_id"], j))
        lv = s.get("level")
        if lv in ("high", "mid", "low") and not (s.get("risk_points") or []):
            errors.append("[%s] %s level=%s 但没有 risk_points" % (s["_at"], s["assessment_id"], lv))
        if lv == "unrated" and not s.get("need_review") and not str(s.get("reason", "")).strip():
            warns.append("[%s] %s 未评级且无复核标记/理由" % (s["_at"], s["assessment_id"]))
    for e in data["events"]:
        if e["event_id"] not in by_event:
            errors.append("[%s] event %s 没有评级记录" % (e["_at"], e["event_id"]))

    # 合并标记：merged_into 必须指向存在的事件，且不允许自指/链式
    merged_map = {e["event_id"]: e.get("merged_into") for e in data["events"] if e.get("merged_into")}
    for e in data["events"]:
        into = e.get("merged_into")
        if not into:
            continue
        if into == e["event_id"]:
            errors.append("[%s] event %s merged_into 指向自身" % (e["_at"], e["event_id"]))
        elif into not in ev_ids:
            errors.append("[%s] event %s merged_into=%s 不存在" % (e["_at"], e["event_id"], into))
        elif into in merged_map:
            errors.append("[%s] event %s merged_into=%s 形成链式合并（应直接指向最终事件）"
                          % (e["_at"], e["event_id"], into))

    # 风险评级：有档位必须有文字风险点、basis 必填；pattern_key 须在规律库中存在
    hp = json.loads((ROOT / "assets" / "history_patterns.json").read_text(encoding="utf-8"))
    known_patterns = {p.get("pattern_key") for p in hp.get("patterns", [])}
    for s in data["assessments"]:
        pk = s.get("pattern_key")
        if pk and pk not in known_patterns:
            errors.append("[%s] %s pattern_key=%r 不在 history_patterns.json" % (s["_at"], s["assessment_id"], pk))
        if s.get("level") in ("high", "mid", "low") and not str(s.get("basis", "")).strip():
            errors.append("[%s] %s 已评级但缺少必填的文字说明 basis" % (s["_at"], s["assessment_id"]))

    # URL 铁律
    for kind in ("raw_news", "events"):
        for rec in data[kind]:
            urls = [rec.get("url", "")]
            if isinstance(rec.get("source"), dict):
                urls.append(rec["source"].get("url", ""))
            for u in urls:
                if not u:
                    continue
                low = u.lower()
                hit = [b for b in BLACK if b in low]
                if hit:
                    errors.append("[%s] 黑名单域名/合集形态：%s（命中 %s）" % (rec["_at"], u, hit[0]))
                if norm_url(u) != u:
                    warns.append("[%s] URL 未规范化：%s" % (rec["_at"], u))

    for w in warns:
        print("WARN ", w)
    for e in errors:
        print("ERROR", e)
    print("\n汇总：raw=%d events=%d assessments=%d | errors=%d warns=%d"
          % (len(data["raw_news"]), len(data["events"]), len(data["assessments"]), len(errors), len(warns)))
    if errors:
        sys.exit(1)
    print("LINT PASS")


if __name__ == "__main__":
    main()
