# Aster · 本地多能力 Agent

Aster 把自然语言请求转成可查看、可审批、可取消的任务。它可以在没有模型密钥的情况下统计文本、整理给定素材、设置提醒、登记人工提案、分析和比较 2 至 5 个公开 GitHub 仓库。可通过 ChatGPT 登录的 Codex CLI 测试对话、规划、文本加工与独立评审。原有 Anthropic 兼容配置继续支持。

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

## 用 Codex 额度测试 Agent

确认本机 `codex login status` 显示使用 ChatGPT 登录。已有日常服务时，以下命令可以单独准备解释器和前端，保留原有的 `.venv` 和 `web/dist`。首次准备需要安装依赖，之后只需运行最后一行。

```bash
python3 -m venv .venvs/codex-test
.venvs/codex-test/bin/python -m pip install -r server/requirements-dev.txt
pnpm --dir web install --frozen-lockfile --ignore-scripts
pnpm --dir web build --outDir codex-test/dist
ASTER_PORT=8318 .venvs/codex-test/bin/python server/run.py --provider codex
```

macOS 完成首次准备后可以双击项目根目录的 [Aster.command](Aster.command)，保持终端窗口开启。脚本固定使用 Codex 测试模式，默认监听 8318，按 Ctrl+C 停止。若提示端口占用，先核对已有服务。启动器在初始化数据目录前检查端口，不会终止已有进程。要并行测试，请同时使用另一个端口和新的数据目录，例如 `ASTER_PORT=8320 ASTER_DATA_DIR="$PWD/data/try-8320" ./Aster.command`。

前端代码更新后请重新运行上面的构建命令。测试实例优先读取 `web/codex-test/dist/`，缺少独立构建时使用 `web/dist/`。已按常规方式安装的用户也可直接用 `.venv/bin/python` 启动。

1. 访问 [测试首页](http://127.0.0.1:8318)，确认页面显示“Codex 测试”。点击“测试多步规划”只会填入合成样例，发送后才开始执行。
2. 在任务详情查看两个文本统计步骤、汇总、评审、用量与下载件。样例中“春风”和“山河入梦”各有 2 和 4 个字符，合计 6。点击任务卡上的“追问”，输入“刚才两段的字符数相差多少？”。只会带入当前会话中选定任务的目标和最多 5000 字的结果摘要，不重新分类或执行该任务。“对话：”仍可用于普通上下文追问。
3. 在“设置 → 模型测试”切换到离线，或再次启用 Codex。关闭时中断正在运行及排队的 CLI 请求，无法撤销服务端已处理的请求。刷新保留开关，重启按启动参数选择。离线只停用模型，公开仓库等网络工具仍可联网。

`ASTER_MODEL_PROVIDER=codex` 和 `--provider codex` 等效。测试数据默认写入 `data/codex-test/`，显式设置的 `ASTER_DATA_DIR` 优先，请勿指向日常数据。用 `--provider disabled` 可启动纯离线模型实例。`ASTER_MODEL_DISABLED=1` 优先于所有模式，网页也无法解除。省略模式时沿用原有 Anthropic 兼容配置。

- 仅 Codex 实例提供网页开关。每次推理前检查登录方式，拒绝 API Key 登录，不使用其他模型密钥。未登录、CLI 版本不支持、超时或额度不足会报告失败，不转到付费 API。登录探测结果最多缓存 15 秒，状态就绪不代表剩余额度充足。
- 测试请求会把输入、相关会话和工具结果交给 Codex，消耗账户额度。只用可发送的测试材料。不会注入日常记忆或蒸馏结果。排队、登录和本次推理共用 120 秒，模型串行执行，本地工具仍可并行。建任务、修改目标及定时触发时可取得的分类用量计入任务。会话追问、候选评估及未返回用量的请求不在任务统计内，不能据此推算剩余额度。
- 测试模式提供 8 个已检查的内置能力，并支持独立评审。会自行调用模型的深度调研、浏览器、语义记忆和回放评分，以及外部适配器和自动安装均被阻止。平台改进只登记人工提案。

### 判断结果是否可靠

- 生成的报告按全文送审。评审 JSON 超过 16000 字符、评审不可用或正文恰好用完额度时，保留有效下载件并注明未完成评审。外部调研只检查摘要与引用列表。
- 在“发现与评估”提交公开仓库，报告列出主仓与最多两个对照仓的提交、文件证据和采集缺口。模型观点单独展示。离线或模型输出不合格时只展示可用的证据，主仓快照缺失时不会推进新候选。可修正问题后重新评估。
- 待办和提醒回执随会话保存在本地，不带入后续聊天的模型上下文。删除会话不会删除已创建的待办或调度。
- 一次性调度先登记触发，再实际执行。若此时进程中断，为避免重复操作，重启不会自动补跑已领取的任务。看到“已触发”请检查任务或通知，必要时另行创建。

### 复现真实测试

安装开发依赖后，明确传入 `--live` 才能执行以下测试。脚本使用临时目录和合成输入，每轮最多发起 5 次 Codex 推理。若修订计划已占用第 5 次，脚本会说明跳过追问。常规测试和 CI 不运行这条命令。

```bash
.venvs/codex-test/bin/python tools/smoke_codex.py --live
```

## Anthropic 兼容模型和可选能力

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

常规测试使用临时数据库、本地工人、CLI 替身和回环模型服务，无需个人凭证。GitHub Actions 另执行 Python 静态检查和锁文件构建。详见[主线验收矩阵](docs/agent-readiness.md)、[工程评估与验收边界](docs/engineering-review.md)、[需求文档](product_requirement.md)和[本次任务日志](docs/task-log/2026-12-31.md)。

[MIT License](LICENSE)
