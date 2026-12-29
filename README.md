# Aster · 本地智能任务助手

Aster 是一个单用户、单进程的 Agent 应用。用中文给出目标，系统选择工具或生成分步计划，在调用需要确认的能力前暂停。任务详情可以查看实际输入、执行记录、验证结果和可下载的产物。

**可以先不配模型。** 文本统计、素材日报、待办、提醒和平台改进提案可在本机完成。分析或比较公开 GitHub 仓库还需要 Git 和网络。开放式规划、对话、报告与生成适配器需要 Anthropic 兼容模型。

## 快速启动

在 macOS 或 Linux 上使用 Python 3.14、Node.js 24、pnpm 11 和 Git。在仓库根目录执行以下命令。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r server/requirements.txt
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
ASTER_MODEL_DISABLED=1 .venv/bin/python server/run.py
```

打开 [本地首页](http://127.0.0.1:8317)。首次启动会创建 SQLite 数据库和本地运行目录。开发时可单独运行 `pnpm --dir web dev`，开发服务器已代理 `/api`。

| 试着发送 | 应看到的结果 |
| --- | --- |
| 统计字数：你好世界 | 4 个字符，任务详情可下载 JSON |
| 日报：发布新版本；完成测试；发布新版本 | 去重后 2 条。未配置模型时标明未复核、部分完成 |
| 比较 https://github.com/pallets/flask 和 https://github.com/fastapi/fastapi | 并行浅克隆，两份证据汇成对照表，含快照链接与不确定性 |
| 提醒我 30 分钟后休息 | 在定时页查看下次触发时间，服务运行时收到通知 |
| 平台改进：增加周报导出 | 在成长与进化页生成待人工处理的提案，不执行改码、合并或重启 |
| 规划执行：统计下面素材的字数，然后总结要点并评审。素材为…… | 配置模型后可生成多步计划，查看依赖、实际输入输出和评审记录 |

## 模型与扩展

先在终端或密钥管理工具中提供 `ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN`。用 `ANTHROPIC_BASE_URL` 和 `ASTER_MODEL` 指定与该密钥匹配的端点和模型。未填端点时 SDK 使用官方端点，默认模型名为 `glm-4.7`，应按服务商修改。重新启动服务时去掉 `ASTER_MODEL_DISABLED=1`。

- 环境变量优先。设置 `ASTER_USE_CLAUDE_SETTINGS=1` 才会尝试读取已有 Claude 配置，不会自动将密钥复制到系统密钥链。未指定上述配置时兼容原安装的系统密钥链和数据库端点。模型禁用开关优先级最高。
- 启用模型后，意图识别、材料整理、规划、评审、草稿生成等可能将输入发送给所配置的服务并产生费用。不要提交密钥、私密材料或不应交给服务商的内容。仅在已有设置 `memory.distill=1` 时自动蒸馏任务结论。
- 核心安装不含下表的重型扩展。能力中心“启用”表示可路由，实际执行还需要对应运行条件。可用 `ASTER_WORKER_PYTHON_<大写能力名>` 指定独立 Python 解释器。

| 扩展 | 运行条件 |
| --- | --- |
| 发现与同类搜索 | 已配置的 GitHub CLI，公开仓库分析本身只需 Git |
| 浏览器读取 | 独立环境安装 browser-use 和可用的 Chromium，设置 `ASTER_WORKER_PYTHON_BROWSER_BROWSE` |
| 深度调研 | 独立环境安装 gpt-researcher、ddgs、langchain-mcp-adapters、langchain-anthropic、langchain-huggingface、sentence-transformers。启动脚本会查找 `.venvs/deep_research/bin/python` |
| 语义记忆 | 独立环境安装 mem0ai、chromadb、litellm、sentence-transformers，准备本地嵌入模型，设置 `ASTER_WORKER_PYTHON_MEM0_MEMORY` |
| 回放评分 | `npm ci --prefix tools/pf` 安装 promptfoo，需要模型。未运行评分与通过评分分开显示 |

## 运行边界

- 仅限可信本机，服务绑定回环地址。没有多用户鉴权，不要转发到公网，也不要让多个服务实例共享同一个数据目录。
- `ASTER_DATA_DIR` 默认为仓库下的 `data/`，包括任务、会话、审批、报告与独立工作目录。数据库保留任务原文及工具输入。备份时先停服务再备份整个目录，注意保护本机文件权限。删除任务不会清理磁盘产物和审计记录。
- 计划每轮最多 6 步，每批最多 3 步，只重规划一次。已批准的工具调用绑定步骤及参数。暂停阻断后续 L1/L2 调用，不会撤销已经发生的操作。子进程支持超时和取消，已经发出的模型请求可能在返回时才停止后续处理。
- 生成代码通过人工确认后可在独立目录运行。**目录和子进程不能隔离主机文件系统或网络。** 只批准读懂的代码和依赖，运行陌生代码应使用隔离的测试机。外部能力接入与平台自身功能提案是两条路径。
- 服务中断后，未结束任务会标记失败或取消，保留等待审批的任务。请先核对已发生的操作再重试。审批续跑会复用已完成步骤，失败、取消、部分完成的普通任务重试会重新执行。

## 验收和设计

```bash
.venv/bin/python -m pip install -r server/requirements-dev.txt
.venv/bin/python -m pip check
PYTHONPATH=server .venv/bin/python -m pytest server/tests -q
.venv/bin/ruff check --select E9,F server/aster server/tests capabilities tools/smoke_ui.py
.venv/bin/python -m playwright install chromium --only-shell
.venv/bin/python tools/smoke_ui.py
```

浏览器测试使用临时数据目录和随机本地端口，先完成前端构建。模型协议测试从本机 HTTP 服务读取固定响应，真实调用 SDK 和本地统计工具，无需外部 API 密钥。

[工程评估与验收矩阵](docs/agent-readiness.md) · [产品目标](product_requirement.md) · [变更和验证记录](docs/task-log/2026-12-29.md) · [MIT License](LICENSE)
