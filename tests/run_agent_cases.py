# -*- coding: utf-8 -*-
"""分析助手回归测试：用 tests/agent_cases.json 跑真实 LLM 用例（临时 FUNDNEWS_DB 副本）。

用法：
    .venv\\Scripts\\python.exe tests\\run_agent_cases.py                # 默认 framework 实现
    .venv\\Scripts\\python.exe tests\\run_agent_cases.py --impl legacy
    .venv\\Scripts\\python.exe tests\\run_agent_cases.py --only missing_args
"""
import argparse
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CASES = ROOT / "tests" / "agent_cases.json"


def _count_events(common):
    n = 0
    for d in common.all_days("events"):
        n += len(common.read_jsonl(common.DB / "events" / (d + ".jsonl")))
    return n


def main():
    ap = argparse.ArgumentParser(description="分析助手回归用例")
    ap.add_argument("--impl", default="framework", choices=["framework", "legacy"])
    ap.add_argument("--only", default="", help="只跑某个用例 id")
    a = ap.parse_args()

    cfg = json.loads(CASES.read_text(encoding="utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="fn_agentcase_"))
    shutil.copytree(ROOT / "db", tmp / "db")
    os.environ["FUNDNEWS_DB"] = str(tmp / "db")
    sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "server")]

    import common  # noqa: E402
    assert str(common.DB) == str(tmp / "db"), common.DB
    import agent_tools as T  # noqa: E402
    modname = "agent_fw" if a.impl == "framework" else "agent"
    mod = importlib.import_module(modname)
    print("impl =", modname, "| temp db =", common.DB)

    passed = failed = 0

    def check(label, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print("  PASS", label)
        else:
            failed += 1
            print("  FAIL", label, "|", detail)

    for c in cfg.get("chat_cases", []):
        if a.only and c["id"] != a.only:
            continue
        print("\n[chat] %s" % c["id"])
        before = _count_events(common)
        t0 = time.time()
        res = mod.run_chat(c["message"])
        delta = _count_events(common) - before
        tools = [x.get("tool") for x in res.get("actions", [])]
        exp = c.get("expect", {})
        reply = res.get("reply") or ""
        print("  tools=%s mutated=%s delta=%d latency=%.1fs" % (tools, res.get("mutated"), delta, time.time() - t0))
        print("  reply:", reply.replace("\n", " ")[:160])
        if "mutated" in exp:
            check("mutated == %s" % exp["mutated"], bool(res.get("mutated")) == exp["mutated"], res.get("mutated"))
        if "has_tool" in exp:
            check("tool 含 %s" % exp["has_tool"], exp["has_tool"] in tools, tools)
        for nt in exp.get("no_tool", []):
            check("tool 不含 %s" % nt, nt not in tools, tools)
        if "reply_any" in exp:
            check("reply 含任一关键词 %s" % exp["reply_any"], any(k in reply for k in exp["reply_any"]), reply[:80])
        if "db_events_delta" in exp:
            check("事件数变化 == %s" % exp["db_events_delta"], delta == exp["db_events_delta"], delta)
        if "event_contains_url" in exp:
            hit = False
            for d in common.all_days("events"):
                for e in common.read_jsonl(common.DB / "events" / (d + ".jsonl")):
                    mids = e.get("member_raw_ids") or []
                    for dd in common.all_days("raw_news"):
                        for r in common.read_jsonl(common.DB / "raw_news" / (dd + ".jsonl")):
                            if r["raw_id"] in mids and exp["event_contains_url"] in (r.get("url") or ""):
                                hit = True
            check("库中存在含该链接的事件", hit)

    # ---- 工具级用例（不依赖对话模型行为）----
    for c in cfg.get("tool_cases", []):
        if a.only and c["id"] != a.only:
            continue
        print("\n[tool] %s" % c["id"])
        if c["call"] == "add_raw_unverified":
            res = T.add_raw(c["url"], c["title"])
            exp = c.get("expect", {})
            check("need_confirm == %s" % exp.get("need_confirm"), bool(res.get("need_confirm")) == exp.get("need_confirm"), res)
            check("written == %s" % exp.get("written"), bool(res.get("written")) == exp.get("written"), res)
        elif c["call"] == "add_raw":
            res = T.add_raw(c["url"], c["title"])
            exp = c.get("expect", {})
            if "written" in exp:
                check("written == %s" % exp["written"], bool(res.get("written")) == exp["written"], res)
            if "published" in exp:
                check("published == %s" % exp["published"], res.get("published") == exp["published"], res.get("published"))
            if "error_contains" in exp:
                err = str(res.get("error") or "")
                check("error 含 %s" % exp["error_contains"], exp["error_contains"] in err, err[:100])
        elif c["call"] == "reassess":
            ev = None
            for d in common.all_days("events"):
                for e in common.read_jsonl(common.DB / "events" / (d + ".jsonl")):
                    if not e.get("merged_into"):
                        ev = e
                        break
                if ev:
                    break
            if not ev:
                check("找到可测试事件", False, "no event in temp db")
                continue
            res = T.reassess(ev["event_id"], "high", "回归测试：临时修订依据")
            check("reassess new_level == high", res.get("new_level") == "high", res)
            check("reassess revision >= 2", int(res.get("revision", 0)) >= 2, res)
        elif c["call"] == "check_math":
            res = T.check_math(c.get("mode", "calc"), c.get("payload"))
            exp = c.get("expect", {})
            print("  result:", str(res)[:200])
            if "valid" in exp:
                check("valid == %s" % exp["valid"], bool(res.get("valid")) == exp["valid"], res)
            if exp.get("pct_change_lt0"):
                ch = (res.get("changes") or [{}])[0]
                check("pct_change < 0", (ch.get("pct_change") or 0) < 0, ch)
            if exp.get("reconciled"):
                rc = (res.get("reconciliations") or [{}])[0]
                check("reconciled == True", bool(rc.get("reconciled")), rc)
            if "can_quantify_event" in exp:
                check("can_quantify_event == %s" % exp["can_quantify_event"],
                      bool(res.get("can_quantify_event")) == exp["can_quantify_event"], res)
            if "can_assess_priced_in" in exp:
                check("can_assess_priced_in == %s" % exp["can_assess_priced_in"],
                      bool(res.get("can_assess_priced_in")) == exp["can_assess_priced_in"], res)

    shutil.rmtree(tmp, ignore_errors=True)
    print("\n==== 回归结果：PASS %d / FAIL %d ====" % (passed, failed))
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
