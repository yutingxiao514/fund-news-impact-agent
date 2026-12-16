# -*- coding: utf-8 -*-
"""一键冒烟：lint -> export -> build -> JS 语法 -> 黑名单复查。

用法：
    py -3 tools/smoke.py            # 全流程
    py -3 tools/smoke.py --skip-build
"""
import argparse, json, re, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
BLACK = ("guba.eastmoney.com", "caifuhao.eastmoney.com", "cls.cn/subject/",
         "fundmarket.com.cn/zgyw/", "/gundong/", "kx-tag-detail")


def run(title, cmd, allow_fail=False):
    print("\n== %s ==" % title)
    print("   $", " ".join(str(c) for c in cmd))
    r = subprocess.run([str(c) for c in cmd], cwd=str(ROOT))
    ok = r.returncode == 0
    print("   ->", "PASS" if ok else "FAIL(%d)" % r.returncode)
    if not ok and not allow_fail:
        print("\n!! 冒烟中断于：%s" % title)
        sys.exit(1)
    return ok


def check_js():
    print("\n== JS 语法 ==")
    html = (ROOT / "assets" / "fundnews.html").read_text(encoding="utf-8")
    blocks = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
    if not blocks:
        print("   !! 未找到 <script>")
        return False
    tmp = Path(tempfile.gettempdir()) / "fundnews_check.js"
    tmp.write_text(blocks[-1], encoding="utf-8")
    r = subprocess.run(["node", "--check", str(tmp)], capture_output=True, text=True)
    ok = r.returncode == 0
    print("   ->", "PASS" if ok else "FAIL\n" + r.stderr[:400])
    return ok


def check_blacklist():
    print("\n== 黑名单复查 ==")
    html = (ROOT / "assets" / "fundnews.html").read_text(encoding="utf-8")
    hit = [b for b in BLACK if b in html]
    print("   ->", "PASS" if not hit else "FAIL 命中 %s" % hit)
    return not hit


def main():
    ap = argparse.ArgumentParser(description="FundNews 冒烟测试")
    ap.add_argument("--skip-build", action="store_true")
    a = ap.parse_args()

    results = {}
    results["lint"] = run("lint", [PY, ROOT / "tools" / "lint.py"], allow_fail=True)
    if not results["lint"]:
        print("\n!! lint 未通过，后续步骤跳过（修数据或放宽规则后重跑）")
        sys.exit(1)
    run("export", [PY, ROOT / "tools" / "export_report.py"])
    if not a.skip_build:
        run("build", [PY, ROOT / "run.py", "--no-export"])
    results["js"] = check_js()
    results["blacklist"] = check_blacklist()

    ok = results["lint"] and results["js"] and results["blacklist"]
    print("\n==== 冒烟结果：%s ====" % ("PASS" if ok else "FAIL"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
