#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FundNews 一键生成入口（可移植，任意机器可跑）。

用法：
    py -3 run.py                                       # 从 db 导出视图 → 生成 fundnews.html
    py -3 run.py --rebuild                             # 强制从 db 重新导出再生成
    py -3 run.py --no-export                           # 跳过导出，直接用现有视图/旧数据生成
    py -3 run.py --legacy                              # 回退：只用旧 report_data.py
    py -3 run.py --date 2026-12-17 --window-days 7     # 指定窗口终点与窗口天数

窗口口径：未启用定时采集 → 默认近 7 天（含当天）；启用定时采集 → 按 settings.window_days。

流程：
    1. 导出视图：调用 tools/export_report.py，把 db/ 里的事件+评级渲染为
       assets/report_data_generated.py（db 是真相源，报告是视图）
    2. 生成 HTML：assets/build_fundnews.py 读模板替换 __DATA_JSON__ → fundnews.html

说明：
    「检索 → 入库」由 Agent 联网完成后用 tools/ingest.py 写入 db/，
    再运行本脚本重放视图；不再直接用示例文件覆盖运行数据文件。
"""
import os, sys, subprocess, argparse

HERE = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(HERE, "assets")
TOOLS = os.path.join(HERE, "tools")
DB_EVENTS = os.path.join(HERE, "db", "events")


def db_has_events():
    if not os.path.isdir(DB_EVENTS):
        return False
    return any(f.endswith(".jsonl") for f in os.listdir(DB_EVENTS))


def run_script(script, extra_env=None, cwd=None, args=None):
    env = dict(os.environ)
    env["FUNDNEWS_BASE"] = ASSETS
    env["PYTHONIOENCODING"] = "utf-8"
    if extra_env:
        env.update(extra_env)
    cmd = [sys.executable, script] + list(args or [])
    print("\n==>", " ".join(cmd))
    r = subprocess.run(cmd, cwd=cwd or ASSETS, env=env)
    if r.returncode != 0:
        print("!! 脚本失败:", os.path.basename(script), "退出码", r.returncode)
        sys.exit(r.returncode)


def main():
    ap = argparse.ArgumentParser(description="FundNews 一键生成")
    ap.add_argument("--date", help="窗口终点日期（YYYY-MM-DD，默认今天）")
    ap.add_argument("--window-days", type=int,
                    help="窗口天数（默认：未启用定时采集=7；启用定时采集=settings.window_days）")
    ap.add_argument("--window", help="[兼容] 覆盖页面时间窗文案，传给 build")
    ap.add_argument("--rebuild", action="store_true", help="强制从 db 重新导出视图")
    ap.add_argument("--no-export", action="store_true", help="跳过导出步骤")
    ap.add_argument("--legacy", action="store_true", help="回退到旧 report_data.py（不读导出视图）")
    args = ap.parse_args()

    if not os.path.isdir(ASSETS):
        print("!! 未找到 assets 目录：", ASSETS)
        sys.exit(1)

    extra_env = {}
    if args.date:
        extra_env["FUNDNEWS_DATE"] = args.date
    if args.window:
        extra_env["FUNDNEWS_WINDOW"] = args.window
    if args.legacy:
        extra_env["FUNDNEWS_DATA"] = "legacy"

    export_args = []
    if args.date:
        export_args += ["--date", args.date]
    if args.window_days:
        export_args += ["--window-days", str(args.window_days)]

    # ---- 1. 导出视图 ----
    if args.legacy or args.no_export:
        print("== 1/2 跳过导出（legacy=%s / no-export=%s）==" % (args.legacy, args.no_export))
    elif db_has_events():
        print("== 1/2 从 db 导出视图 ==")
        run_script(os.path.join(TOOLS, "export_report.py"), cwd=HERE, args=export_args)
    else:
        print("== 1/2 db 无事件，跳过导出（将使用现有 report_data_generated.py 或旧 report_data.py）==")

    # ---- 2. 生成 HTML ----
    print("\n== 2/2 生成 fundnews.html ==")
    run_script(os.path.join(ASSETS, "build_fundnews.py"), extra_env=extra_env)
    out = os.path.join(ASSETS, "fundnews.html")
    print("\n完成！最终产物：", out)
    print("用浏览器打开该文件即可查看。")


if __name__ == "__main__":
    main()
