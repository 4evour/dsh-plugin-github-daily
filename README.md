# dsh-plugin-github-daily

把「每天 14:00 的 GitHub PR / Issue 每日巡检」做成 DeepSeek Harness（DSH）的 Host 插件。

它通过本机已登录的 `gh` 账号调用 **GitHub API**，完整读取自己名下的 open PR / open Issue 评论区，生成一张可快速处理的日报主表：每行都有 **直达链接、评论大意、我们的修复或回复意见**。整个流程**不调用 `web_search`、网页抓取或任何付费搜索接口**，也不使用、不消耗网页搜索额度。

> 当前安装与验证环境：DeepSeek Harness `0.3.0-rc.4` · Windows · `gh` 已登录 `4evour`。

## 它提供什么

插件激活后在 Host 工具注册表里提供两个模型工具：

| 工具 | 作用 |
|---|---|
| `github_daily_collect` | 全量采集 GitHub PR / Issue 与评论区，核对计数，和基线比较，生成扫描输入包与日报模板；**不推进基线** |
| `github_daily_verify` | 校验日报是否覆盖全部必报行、机器人事件、链接、总览与完整性核对且无“待填写”占位；**通过后才提交新基线** |

典型工作流（可由定时任务提示词驱动）：

```text
github_daily_collect
  → 读取结果中的 inputPath 与 templatePath
  → 把完整日报写入 reportPath
  → github_daily_verify(report = reportPath)
  → 校验通过、状态提交后，把日报正文回复给用户
```

`github_daily_collect` 会返回：

- `reportPath`：本轮日报应写入的位置，通常是 `<dataDir>/reports/YYYY-MM-DD.md`
- `inputPath`：逐行输入包（评论原文、线程上下文、diff hunk、条目正文摘录、完整性核对）
- `templatePath`：已预填好表结构、总览、机器人动态与核对章节的日报模板
- `requiredRows` / `actionRows` / `botEvents` / `warnings` 等本轮统计

`github_daily_verify` 失败时会返回缺失的行/链接/标记或“待填写”残留；修复日报后重新调用直到成功。基线未通过校验前不会前进，下一轮仍会覆盖这些内容。

## 读取与判定口径

- **范围**：`login` 账号创建的 open PR 与 open Issue（含 fork 与上游仓库，只要当前 `gh` token 可访问）；另跟踪上次扫描后新关闭/合并的条目，以及待我 review 的 PR、分配给我的 Issue。
- **PR 评论区**：会话评论（`issues/{n}/comments`）、全部 Review（`pulls/{n}/reviews`）、全部行内 Review 评论（`pulls/{n}/comments`），**每页读到最后一页**并核对 API 声明的 `comments` / `review_comments` 计数；用 GraphQL `reviewThreads` 校验行内线程及 resolved/outdated 状态。线程读取失败才回退 REST 分组，并在核对章节明确警告。
- **Issue 评论区**：全部 `issues/{n}/comments`，分页到底并核对 API 声明的评论数。
- **外部评论**：排除 `4evour` 自己、GitHub `Bot` 类型、`[bot]` 后缀及内置自动化白名单（`CLAassistant`、`coderabbitai` 等）。
- **待回复**：PR/Issue 会话评论或 Review 总评里，外部真人的最后一条有内容的发言晚于你自己的最后一条有内容回复；行内线程则要求线程未 resolved 且最后一条人类发言来自外部。
- **Changes requested**：按每个外部真人 reviewer 最新的决定性 Review 结论（APPROVED / CHANGES_REQUESTED / DISMISSED；COMMENTED 不覆盖）计算；仍生效就持续列为待办。
- **CI 未通过**：head commit 最新 check-runs / commit status 出现 failure、cancelled、timed_out、action_required、stale、startup_failure、error 等；保留原始结论，`cancelled` 写“被取消”，不冒称测试断言失败。
- **合并冲突**：`mergeable == false` 或 `mergeable_state == "dirty"`。
- **机器人 / 自动化评论**：完整读取并逐条列入独立的“机器人/自动化新动态”表，不计入人工待办。
- **基线与增量**：首次成功运行建立基线，并把当时仍未处理/未回复的外部评论与历史真人评论列入主表供核对；之后每轮只把基线后的新外部评论标为“新增”，已回复/已解决的历史不重复列，未闭环的待办每天保留。

## 安装

在 DeepSeek Harness 桌面端的 **Plugins** 页面选择安装本地插件目录（Add plugin / 添加插件），指向本仓库根目录；或由具备管理权限的 Agent 调用 `plugin_manager` 的 `install_bundle`，`target` 传本目录绝对路径。

本插件是 Host-only bundle：`package.json` 的 `dsh.bundle.patch` 指向 `cordis.patch.yml`，由它插入 `github-daily` 行。无 Client 页面、无 npm 构建步骤、无安装脚本；`engines.dsh` 声明支持 `^0.3.0-rc.4`。

### 前置条件

- DeepSeek Harness 正在运行（Host 定时任务需要 Host 进程）；版本满足 `^0.3.0-rc.4`。
- 本机 `gh` CLI 已登录目标账号并有读取 PR / Issue / Checks 的权限（`gh auth status`；当前 token 含 `repo` scope）。
- Python 3.9+。默认依次尝试：配置的 `pythonPath` → `GITHUB_DAILY_PYTHON` / `DSH_PYTHON_EXECUTABLE` / `PYTHON` → DSH bundled runtime（`~/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe`）→ PATH 中的 `python` / `python3`。只使用 Python 标准库。
- 无需额外 Python 包，无需 MCP server，不需要任何搜索 API key。

### 配置

`cordis.patch.yml` 的 row config 支持：

| 字段 | 默认值 | 含义 |
|---|---|---|
| `login` | `4evour` | 巡检的 GitHub 登录名；必须与本机 `gh` 当前登录账号一致（不一致时采集直接失败，不会误扫） |
| `dataDir` | 空 | 运行数据目录（`state/`、`scans/`、`reports/`）。为空时使用 `<当前会话工作目录>/github-daily` |
| `pythonPath` | 空 | 指定 Python 3.9+ 可执行文件；为空时自动发现（见上） |

要覆盖配置，可在当前 profile 的用户 patch 层对 `github-daily` 行做 config 覆盖（例如把 `dataDir` 指向共享数据目录）。普通使用无需修改：默认数据目录就是工作区下的 `github-daily/`。

## 运行数据目录

运行数据不会写进插件包：

```text
<dataDir>/
├── state/
│   ├── current.json          # 已校验并提交的基线（已读评论/review/线程 ID 与更新时间）
│   └── last_finalized.json   # 最后一次校验提交回执
├── scans/
│   ├── latest/               # 最近一次扫描：scan.json、input.md、report_template.md、candidate_state.json、required.json
│   ├── archive/<scanId>/     # 每轮扫描归档
│   └── failed/<scanId>/      # 抓取失败记录（不产生不完整日报、不推进状态）
└── reports/
    └── YYYY-MM-DD.md         # 每日日报（同日重跑会覆盖并重新校验）
```

`state/current.json` 只由 `github_daily_verify` 背后的 `verify` 命令提交；采集和写日报都不会修改它。

## 设计要点

1. **确定性的数据层**：`tools/github_daily.py` 用 6 路并发抓取，自带分页、API 计数核对、GraphQL 线程对应核对、断线/超时/限流退避重试；单个跟踪条目在重试后仍不完整时整轮中止且不推进基线。
2. **需要理解力的叙述层**：日报 Agent 基于 `input.md` 的原文、线程、diff hunk、PR/Issue 背景填写“评论大意”和“修复/回复意见”；信息不足时必须写“需先查看 X”，不得编造代码事实。
3. **报告校验后再提交**：`github_daily_verify` 逐项检查每个 `ROW-xxx` 标记与链接、每个 `BOT-xxx` 标记与链接、PR/Issue 总览与完整性核对章节，且禁止残留“待填写”；全部通过才原子写入 `state/current.json`。
4. **只读 GitHub + 零搜索**：唯一外呼是 `https://api.github.com`（通过 `gh auth token`）；不使用 `web_search`、`multi_search`、`research`、`web_fetch`、搜索引擎或网页抓取，也不产生搜索费用。
5. **状态提交与包分离**：插件包只有代码、元数据、图标和文档；基线、扫描与日报保存在 `dataDir`，不会随仓库提交（`.gitignore` 已排除）。

## 验证边界与已知限制

- 定时投递需要 Host 在运行；若计划时点未运行，DSH 会按 Schedule 的“只补最近一次”策略在下次启动后补投。
- 扫描范围是自己的 PR/Issue（含 fork 与上游）及上述附加待办；不重读所有历史已关闭条目，也不做全站 @ 提及聚合。
- 真实网络环境会影响扫描耗时（通常 30–75 秒，重试时可能接近 2 分钟）；`github_daily_collect` 工具的超时上限为 330 秒。
- 机器人评论已完整读取并单列，但不会自动进入人工待办。
- “修复/回复意见”是基于评论、线程、diff hunk 与条目摘录生成的建议；对只能回复/转交的外部项目，不会承诺直接修改对方代码。
- 视觉层面仅提供 Host-only 插件在 Plugins 页的元数据与图标；没有独立界面。本 README 即插件详情页的 fallback 文档。

## 开发与手工测试

```powershell
# 1. 语法与清单检查
node --check index.js
Get-Content package.json -Raw | ConvertFrom-Json | Out-Null

# 2. 不用 Agent 也能单独跑采集器（数据目录用环境变量指定）
$env:GITHUB_DAILY_DATA_DIR = 'C:\path\to\data-dir'
python .\tools\github_daily.py collect
python .\tools\github_daily.py verify --report '<REPORT_PATH>'
Remove-Item Env:GITHUB_DAILY_DATA_DIR
```

测试分页可加 `--page-size 7`；测试时请用 `--state` 指向临时文件，避免覆盖正式基线。

## License

MIT。图标与文档为本项目原创。
