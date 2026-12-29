# Aster · 本地多能力 Agent

Aster 把自然语言请求转成可查看、可审批、可取消的任务。它可以在没有模型密钥的情况下统计文本、整理给定素材、设置提醒、登记人工提案、分析和比较 2 至 5 个公开 GitHub 仓库。配置 Anthropic 兼容模型后，可以对话、生成计划、加工结果和独立评审。

适用于 macOS 或 Linux 上的单用户本地服务。FastAPI 只监听回环地址，SQLite 保存任务与检查点，Vue 提供对话、计划图、任务、审批、候选评估和回放界面。**请勿将端口暴露到公网或共享网络**。本地服务没有多用户身份认证，子进程与工作树也没有操作系统级隔离。

## 在干净环境启动

需要 Git、Python 3.12 或 3.14、Node.js 24 和 pnpm 11。以下命令在仓库根目录运行。首次体验建议使用新目录，保留已有数据和旧服务。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r server/requirements.txt
(cd web && pnpm install --frozen-lockfile --ignore-scripts && pnpm build)
ASTER_MODEL_DISABLED=1 ASTER_DATA_DIR="$PWD/data/demo" .venv/bin/python server/run.py
```

打开 [Aster 首页](http://127.0.0.1:8317)。如果端口已被占用，可在启动命令前加 `ASTER_PORT=8318` 并访问对应端口。前端开发时可在另一个终端运行 `cd web && pnpm dev`，Vite 会把同源的 `/api` 请求转发给 8317 端口。

| 在首页发送 | 应该看到 |
| --- | --- |
| 统计这段文本的字数：云朵 | 2 个字符，任务详情可展开步骤输入输出并下载 JSON |
| 热点日报：星图发布；天文台开放；星图发布 | 3 条输入去重为 2 条，无模型时保留榜单并标记部分完成 |
| 比较 https://github.com/pallets/flask 和 https://github.com/fastapi/fastapi | 联网浅克隆、并行分析、对比报告和仓库来源，未运行仓库代码 |
| 提醒我 30 分钟后休息 | 定时列表显示下一次触发时间，服务持续运行时到点通知 |
| 规划执行：统计「天空」的字数，写一句结论并复核 | 未配置模型时明确说明原因，配置后可查看模型生成的步骤和评审 |

禁用模型不会禁用网络。仓库、网页、热点抓取及关注列表巡检仍会访问外部服务。想完全在本地体验，可选文本统计或给定素材去重。

## 模型和可选能力

关闭演示服务后，在启动环境安全注入 `ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN`，按供应商设置 `ASTER_MODEL` 和可选的 `ANTHROPIC_BASE_URL`，去掉 `ASTER_MODEL_DISABLED=1` 再启动。自定义端点和密钥应来自同一来源。模型调用可能发送任务内容、会话上下文和已启用的记忆，并产生费用。不要把凭证写进仓库。

- 现有 Keychain 配置可以继续使用。只有显式设置 `ASTER_USE_CLAUDE_SETTINGS=1` 时才尝试读取 Claude CLI 配置。服务不再自动导入凭证。设置页仅显示配置状态、主机名和模型名。
- 主环境提供 12 个内置能力描述。启用表示允许调度，第三方运行依赖与模型连通性仍需单独确认。独立解释器默认从 `.venvs/<能力名>/bin/python` 查找，也可用 `ASTER_WORKER_PYTHON_<大写能力名>` 指定。
- 仓库发现与同类搜索只返回公开项目，依赖已登录的 GitHub CLI。直接分析和比较公开仓库只需 Git 和网络。Scorecard 不一定收录目标项目。
- `llm_task` 负责加工文本，`llm_verify` 是执行器的评审步骤。供交付的是实际工作结果，评审结论另列。模型评审不能证明外部事实真实。

按需安装下列组件。浏览器及研究工具可能需要额外安装浏览器、下载模型权重或访问第三方网络。各组依赖相互隔离。

```bash
.venv/bin/python -m venv .venvs/browser_browse
.venvs/browser_browse/bin/python -m pip install browser-use

.venv/bin/python -m venv .venvs/mem0_memory
.venvs/mem0_memory/bin/python -m pip install mem0ai litellm chromadb sentence-transformers

.venv/bin/python -m venv .venvs/deep_research
.venvs/deep_research/bin/python -m pip install gpt-researcher ddgs langchain-mcp-adapters langchain-anthropic langchain-huggingface sentence-transformers

(cd tools/pf && npm ci)
```

## 如何管理一次执行

1. 任务中心显示计划、执行步骤、错误与质量报告。每份计划最多 6 步，每批最多 3 步。符合条件的失败可重规划一次。条件判断和嵌套输入都会建立依赖。
2. 需要审批时先展开步骤核对实际输入。批准所有待审项后继续，已完成的并行步骤从原始 JSON 恢复。未决超过 10 分钟会在检查审批时被拒绝。拒绝、取消或修改目标会使未消费的批准失效。
3. 取消运行中任务时，先显示正在停止。工人会收到进程组终止信号。已发出的模型请求或其他阻塞调用可能要等到返回，取消不会撤销已经发生的外部操作。
4. 每个数据目录只能运行一个实例。重启时将中断任务标为失败或取消，待审批任务保留。失败重试可能重新执行步骤，重试前先确认外部操作是否已发生。
5. 默认数据保存在 `data/`，可用 `ASTER_DATA_DIR` 覆写。任务输入、结果、日志、数据库及生成代码可能包含私人内容。删除任务行不会清除全部执行审计和磁盘文件。备份时先停止服务并保存整个目录。

## 高风险功能

| 行为 | 默认与边界 |
| --- | --- |
| 暂停 | 设置页暂停会阻止新的 L1、L2 操作，包括已配置自动放行的 L1。已在运行的任务需单独取消 |
| 运行适配草稿 | 先审查源码与样例，再人工批准 L2 测试。通过记录绑定草稿版本。接入后处理原请求另经运行网关 |
| 自动安装适配依赖 | 默认关闭。仅在可信独立环境显式设置 `ASTER_ENABLE_AUTO_INSTALL=1` 后可用。只接受简单包名，在对应版本目录安装二进制发行包 |
| 平台自改 | 输入“平台改进：增加导出功能”，只登记待人工处理的提案。历史自改任务重试同样不会自动改码、切换分支、合并或重启 |
| 任务结论蒸馏 | 仅在现有本地设置 `memory.distill` 为 `1` 时启用，需要模型及语义记忆环境 |

工人使用独立工作目录和精简环境。GitHub 凭证只供搜索命令使用，公开仓库分析和巡检不继承登录信息，仅复用全局 Git 配置中适用于 GitHub、无认证信息的回环代理。获批的代码仍可凭当前系统用户权限访问文件和网络。不要批准不可信代码。旧安装里已接入的适配器保留原入口和来源，建议逐项复核。自动回滚是尽力恢复，不能替代备份。

## 验证和工程评估

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m pip check
bash -n tools/selfapply.sh
(cd web && pnpm build)
```

测试需要先运行 `.venv/bin/python -m pip install -r server/requirements-dev.txt`。浏览器验收需要 Playwright 的 Chromium，构建后运行 `.venv/bin/python tools/smoke_ui.py`。

测试使用临时数据库、本地工人和回环模型服务，无需个人凭证。GitHub Actions 另执行 Python 静态检查和锁文件构建。详见[主线验收矩阵](docs/agent-readiness.md)、[工程评估与验收边界](docs/engineering-review.md)、[需求文档](product_requirement.md)和[本次任务日志](docs/task-log/2026-12-29.md)。

[MIT License](LICENSE)
