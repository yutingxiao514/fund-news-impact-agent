# FundNews 基金新闻影响分析 Agent

自动收集基金/金融新闻 → LLM 分析（5 大板块分类、观点、高中低风险评级与文字说明）→ 生成可浏览的 HTML 报告页面；支持在页面里通过对话助手补录未收录新闻、修订评级。

- **双通道采集**：程序抓取（列表页 / RSS / 页面内嵌 JSON / 财联社头条等）+ 搜索 API（Tavily / SerpAPI / Bing）
- **真实日期窗口**：未启用定时采集默认近 7 天，启用定时采集按设置的 `window_days`；采集与展示统一按新闻真实发布日期过滤
- **三层 JSONL 库**：`raw_news`（原始新闻）→ `events`（聚类事件，含一级板块与 ETF/科技/AI/黄金二级标签）→ `assessments`（评级，只保留 high/mid/low + 文字依据）
- **首页「本周新闻全景」**：站在基金公司视角，生成一句话总结、「本周核心驱动」与「下周关注」，每条带来源链接；结果存放在 `db/weekly/日期.json`，由 `tools/weekly.py` 生成
- **导航与二级分类**：顶部一级入口为首页、5 大板块与「其他」；「其他」下拉包含 ETF、科技、AI、黄金二级分类，未固定的一级入口也会收进这里；支持自定义导航（勾选固定入口、上下排序、恢复默认，设置保存在浏览器本地）
- **详情页相关新闻**：新闻详情页在「风险」板块之后展示该事件实际引用到的相关新闻链接（来自关联推演引用）
- **二级分类知识图谱**：「其他」下的 ETF、科技、AI、黄金四个栏目右侧均展示互动式全景知识图谱（赛道主题 / 事件类型 / 指数或标的 / 公司或机构 / ETF 产品），由新闻库全部对应栏目新闻生成、不随首页时间窗变化；支持悬停高亮、点击节点弹出相关新闻、拖拽平移、滚轮缩放与类型筛选；窄屏自动收起为「知识图谱」按钮。数据由 `tools/kg.py` 生成，各栏目的关键词词典配置在 `TAG_CONFIGS` 中
- **影响分析规则**：结合历史同类事件对照、说明直接原因与深层背景，并按基金类型分析传导路径、方向、程度与不确定性；所有事实与历史数据标注来源与时间，不输出具体投资建议
- **对话助手**：基于 Pydantic AI（可回退 legacy 实现），能分析未收录新闻、核实用户提供的「标题 + 链接」并入库、修订评级

## 环境要求

- Python 3.10+（本项目在 Python 3.14 上验证）
- 可选：Node.js（仅 `tools/smoke.py` 的 JS 语法检查需要）

## 安装

```powershell
# 1. 克隆仓库
git clone https://github.com/yutingxiao514/fund-news-impact-agent.git
cd fund-news-impact-agent

# 2. 创建并启用虚拟环境
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # Windows PowerShell
# source .venv/bin/activate          # macOS / Linux

# 3. 安装依赖
pip install -r requirements.txt
```

## 配置

```powershell
Copy-Item .env.example .env
```

然后编辑 `.env`（**`.env` 不会入库，请勿提交真实密钥**）：

| 变量 | 说明 |
|---|---|
| `DEEPSEEK_API_KEY` | DeepSeek API Key，用于新闻分析与对话助手；未填写则跳过自动分析 |
| `DEEPSEEK_BASE_URL` | 默认 `https://api.deepseek.com`（OpenAI 兼容接口） |
| `DEEPSEEK_MODEL` | 默认 `deepseek-flash` |
| `SEARCH_PROVIDER` | 搜索通道：`tavily`（默认）/ `serpapi` / `bing` |
| `SEARCH_API_KEY` | 搜索 API Key；未填写则搜索通道降级，仅走程序抓取 |
| `AGENT_IMPL` | 对话助手实现：`framework`（默认，Pydantic AI）/ `legacy`（手写循环，回退用） |
| `HTTPS_PROXY` | 可选，本机访问海外 API 需要的代理 |

采集设置（定时开关、窗口天数、启用通道、启停来源）在 [`config/settings.json`](config/settings.json)，也可以在页面右上角「采集与分析设置」里修改：

- `schedule.enabled=false` 时：窗口固定为近 7 天
- `schedule.enabled=true` 时：窗口按 `window_days`（1~30）

采集来源、关键词、搜索 query 模板在 [`tools/sources.yaml`](tools/sources.yaml)。

## 启动

### 1. 打开报告页面（本地服务）

```powershell
.\.venv\Scripts\python.exe -m uvicorn server.app:app --host 127.0.0.1 --port 8765
```

浏览器访问 <http://127.0.0.1:8765/>。页面包含：

- 顶部时间窗（随窗口设置自动更新）
- 首页：重要事件、关注、左栏下方的「本周新闻全景」（一句话总结 + 本周核心驱动 + 下周关注）
- 导航「其他」：ETF、科技、AI、黄金二级分类；自定义导航弹窗（一级入口显示/隐藏、排序、恢复默认）
- 5 大板块新闻列表、详情与风险评级
- 右下角对话助手（分析未收录新闻、补录「标题 + 链接」、修订评级）
- 采集与分析设置（定时采集、窗口、来源开关）

常用接口：`GET /api/ping`、`GET /api/report`、`GET/POST /api/settings`、`POST /api/run`、`POST /api/chat`、`GET /api/gaps`。

### 2. 命令行运行流水线

```powershell
# 完整一期：采集 → 分析 → 周报 → 重建页面
.\.venv\Scripts\python.exe tools\collect.py
.\.venv\Scripts\python.exe tools\analyze.py
.\.venv\Scripts\python.exe tools\weekly.py --date 2026-12-22
.\.venv\Scripts\python.exe run.py --rebuild --date 2026-12-22
```

全量重分析、全量打二级标签（追加更高 revision，可按日期断点续跑）：

```powershell
.\.venv\Scripts\python.exe tools\analyze.py --reanalyze --date 2026-12-22
.\.venv\Scripts\python.exe tools\analyze.py --tag-all
```

只重建页面（不重新采集/分析/生成周报）：

```powershell
.\.venv\Scripts\python.exe run.py --rebuild
# 指定窗口终点与天数
.\.venv\Scripts\python.exe run.py --rebuild --date 2026-12-17 --window-days 7
```

常用工具脚本（均在 `tools/`）：

| 脚本 | 作用 |
|---|---|
| `collect.py` | 双通道采集并按真实发布日期窗口过滤，写入 `db/raw_news`，生成覆盖矩阵与缺口 |
| `analyze.py` | LLM 分析待处理 raw → 新建事件/评级，或聚类并入已有事件；`--reanalyze` 全量重做观点与风险评级，`--tag-all` 全量重打 ETF/科技/AI/黄金二级标签，`--correlate` 做跨日期跨板块关联推演（近 30 天最多 5 条相关新闻），把推演出的风险点直接写进风险点（不加标签、约 100 字，评级以对基金的影响风险为准，不强制抬高） |
| `related.py` | 关联新闻检索：从新闻库全部事件中按共享关键词/标题相似度找近 30 天最多 5 条相关新闻（跨日期、跨板块），供 `--correlate` 使用 |
| `weekly.py` | 站在基金公司视角生成首页「本周新闻全景」（一句话总结、本周核心驱动约 50 字、下周关注），写入 `db/weekly/日期.json` |
| `export_report.py` | 从 `db/` 导出渲染视图，只展示 `pub_date` 在窗口内的事件，并附带 `weekly` 周报数据与 `kg` 知识图谱数据 |
| `kg.py` | 按栏目从新闻库全部事件抽取知识图谱（实体 + 关系 + 预布局），内置 ETF / 科技 / AI / 黄金 配置，可在 `TAG_CONFIGS` 扩展其他栏目 |
| `lint.py` | 校验 schema、枚举、引用完整性、URL 铁律 |
| `smoke.py` | 一键冒烟：lint → export → build → JS 语法 → 黑名单复查 |
| `backfill_dates.py` | 存量数据回填真实发布日期 `pub_date`（默认 dry-run，`--apply` 落库） |
| `recluster.py` | 跨天同事件聚类清洗（先出建议报告，`--apply` 落库） |
| `verify.py` | 对话补料的链接核实（页面 + 搜索交叉验证） |

### 3. 回归测试

```powershell
# 助手回归用例（真实 LLM，运行在临时 db 副本上，不污染正式库）
.\.venv\Scripts\python.exe tests\run_agent_cases.py
.\.venv\Scripts\python.exe tests\run_agent_cases.py --impl legacy --only wrong_title_reject
```

## 目录说明

```
fund-news-impact-agent/
├── run.py                  # 一键入口：导出视图 + 生成 HTML
├── requirements.txt        # Python 依赖
├── .env.example            # 环境变量模板（复制为 .env）
├── SKILL.md                # 项目/Agent 详细说明与工作流规范
├── assets/
│   ├── fundnews_template.html   # 页面模板（首页、导航「其他」与二级分类、自定义导航、列表、详情、对话助手、设置抽屉）
│   ├── fundnews.html            # 生成的报告页面（最终产物）
│   ├── build_fundnews.py        # 模板 + 数据 → fundnews.html
│   ├── report_data_generated.py # 由 db 导出的渲染视图（勿手改）
│   ├── fundnews-db/             # 按天归档的数据快照（<DATE>.json + index.json）
│   └── refresh_state.json       # 最近一次刷新状态
├── config/
│   └── settings.json       # 定时采集、窗口天数、通道与来源开关
├── db/                     # 真相源（JSONL，只追加）
│   ├── raw_news/           # 原始新闻（URL hash 去重，含 pub_date）
│   ├── events/             # 聚类后事件（含 pub_date / member_raw_ids / tags）
│   ├── assessments/        # 风险评级（high/mid/low + risk_points + basis，revision 版本）
│   ├── weekly/             # 首页「本周新闻全景」（按窗口结束日存放 JSON）
│   ├── coverage/           # 每日覆盖矩阵
│   ├── gaps/               # 采集缺口清单
│   ├── merges/             # 事件合并日志
│   ├── merge_proposals/    # 存量聚类建议报告
│   ├── verify_log/         # 对话补料核实日志
│   ├── conversations/      # 对话会话记录（不入库）
│   ├── trace/              # 助手调用 trace（不入库）
│   └── meta.json           # 当前日期与窗口元数据
├── references/             # 业务参考文档（来源清单、影响分析框架、聚类规则等）
├── schemas/                # raw_news / event / assessment 的 JSON Schema
├── server/
│   ├── app.py              # FastAPI 服务（页面、设置、运行流水线、对话）
│   ├── pipeline.py         # 子进程编排 collect → analyze → weekly → rebuild
│   ├── scheduler.py        # 定时采集调度
│   ├── llm.py              # LLM 适配（DeepSeek）
│   ├── agent_tools.py      # 助手工具实现（唯一一份，供两套实现共用）
│   ├── agent_fw.py         # Pydantic AI 实现（默认）
│   ├── agent.py            # legacy 手写 function-calling 实现（回退）
│   ├── references/         # 对话助手深度分析纪律（deep_analysis.md）
│   ├── conversations.py    # 会话持久化
│   └── trace.py            # 调用 trace
├── tests/
│   ├── agent_cases.json    # 助手回归用例
│   └── run_agent_cases.py  # 回归执行器
├── tools/                  # 采集、分析、周报、导出、校验、回填等脚本（见上表）
└── logs/                   # 运行日志（不入库）
```

## 窗口与日期口径

- **窗口**：未启用定时采集 = 近 7 天；启用定时采集 = `settings.window_days`。采集与展示共用同一个 `[start, end]` 窗口（`tools/sources.py` 的 `effective_window` / `window_range`）。
- **真实发布日期**：`raw_news.pub_date` / `events.pub_date`（`YYYY-MM-DD` 或空），解析优先级为页面 meta / JSON-LD → feed → 搜索 API `published_date` → URL 路径日期 → 正文时间戳。
- **严格过滤**：采集时，窗口外或无法确认日期的候选直接丢弃不入库；展示时，只有 `events.pub_date` 在窗口内的事件才出现在页面，页面显示日期由 `pub_date` 格式化生成（不再由 LLM 填写）。

## 常见问题

- **未配置 API key**：`DEEPSEEK_API_KEY` 缺失时 `analyze.py` 会跳过分析、`weekly.py` 会跳过周报生成（首页显示“本期周报尚未生成”），对话助手返回引导语；`SEARCH_API_KEY` 缺失时只走程序抓取通道，缺口会写入 `db/gaps`。
- **首页周报与二级标签**：周报由 `tools/weekly.py` 生成在 `db/weekly/日期.json`，`run.py --rebuild` 时自动带入页面；如需重算可单独运行 `weekly.py`。二级标签可通过 `analyze.py --tag-all` 重新打标；导航自定义设置保存在浏览器 `localStorage`，不会改动数据库。
- **页面布局**：首页左栏为重要事件 + 本周新闻全景，右栏为关注；窄屏（≤900px）自动变为单列。
- **数据快照**：仓库自带 `db/` 与 `assets/fundnews.html` 当前快照，克隆后可立即查看；要采集新日期需使用自己的 key 重新运行采集/分析。
- **回退助手实现**：在 `.env` 设置 `AGENT_IMPL=legacy`，或直接使用 `server/agent.py`；两套实现共用 `server/agent_tools.py`，行为一致。
- **历史日期修正**：如发现旧数据日期不对，先运行 `python tools/backfill_dates.py`（预览），确认后加 `--apply`，再 `run.py --rebuild`。
