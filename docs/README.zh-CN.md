[**English**](../README.md) | 简体中文 | [文档索引](INDEX.md)

# EvoReview · Agent 代码审查与自进化平台

> EvoReview 结合多角色 Agent 代码审查与提示词、Skill 自进化：审查统一 diff，输出结构化问题，并用确定性证据门禁过滤缺乏依据的结论。

**命名说明：** EvoReview 是产品名；Python 包名保留 `evoagent`，环境变量前缀保留 `EVOAGENT_*` 以保持兼容。

<p align="center">
  <img src="assets/ui-overview.png" alt="EvoReview 纸册风格 Web 控制台总览">
</p>
<p align="center"><em>纸册风格 Web 控制台：运行总览、任务报告、Skills、演进实验室与租户管理。</em></p>

- 审查统一 diff，输出结构化问题、修复建议和测试建议
- GitHub `pull_request` webhook（`opened`、`reopened`、`synchronize`）
- `agentic` 运行模式：Lead、Security、Correctness/Reliability、Critic 多 Agent 协作
- SQLite 保存任务状态、执行记录和最终报告
- JSON API 与 Markdown 报告
- webhook HMAC-SHA256 签名校验，以及可选的 GitHub PR 评论回写、内联审查评论和 Check Run
- Web 管理台、任务 Dashboard 与 Prometheus 指标
- 普通任务使用 5 次基础 LLM 调用（Lead 2 次、双 Worker 各 1 次、Critic 1 次）；每个 Worker 最多可额外执行一次只读工具步骤，使用工具时最多 7 次调用。高风险任务最多允许一轮 Worker 返工
- LLM unified patch、AST/CST、隔离副本前后测试对比与仅 Draft PR 的修复闭环
- PostgreSQL、Redis 生产模式
- 失败案例回流、提示词评测、版本激活与回滚
- 自研 Agent Runtime、持久化 checkpoint、执行预算与任务断点续跑
- 带 Tool Registry、参数 Schema 校验和结构化 Observation 的 Agent Loop
- 确认反馈的租户/仓库隔离记忆、检索与过期清理
- Redis Streams ACK、Worker 租约、指数退避重试和死信队列
- Webhook delivery 幂等、重放时间窗与评论 upsert
- 用户登录、RBAC、租户/仓库隔离和不可变管理审计
- 动态 Skill manifest 校验与工具白名单（Skill 在进程内运行，不提供签名校验或进程级沙箱）
- 自动修复后的编译/测试门禁、灰度发布与影子流量
- OpenTelemetry Trace、Prometheus 指标和持久化告警，可选 Webhook 投递

## 项目边界

EvoReview 负责代码审查产品本身：多 Agent 编排、仓库工具、证据门禁和 Prompt/Skill 进化。版本级评测和跨项目发布门禁由 Assay 承担；EvoReview 保留原始 `ExecutionLedger`，需要时可导出。

## 目录

- [项目边界](#项目边界)
- [快速开始](#快速开始)
- [持续集成](#持续集成)
- [模型配置](#模型配置)
- [GitHub Webhook](#github-webhook)
- [API](#api)
- [隔离与任务恢复](#隔离与任务恢复)
- [架构](#架构)
- [Skills 的定位与编写方式](#skills-的定位与编写方式)

## 快速开始

项目使用 Python 3.11。先安装锁定范围内的运行依赖，并在同一个 PowerShell 窗口中配置本地管理员：

```powershell
python -m pip install -r requirements.txt

$bytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
$env:EVOAGENT_AUTH_REQUIRED = 'true'
$env:EVOAGENT_AUTH_SECRET = [Convert]::ToBase64String($bytes)
$env:EVOAGENT_BOOTSTRAP_ADMIN_USERNAME = 'admin'
$env:EVOAGENT_BOOTSTRAP_ADMIN_PASSWORD = '<替换为至少 10 个字符的密码>'

python -m evoagent
```

不要直接使用示例占位符作为密码或密钥。环境变量只对当前 PowerShell 及其子进程生效；修改配置后需要停止并重新启动 EvoReview。`python -m evoagent --check` 只校验配置、不绑定端口；`--version` 打印版本号。服务可以在未配置模型时启动并提供健康检查，但提交审查前必须按下方“模型配置”章节配置模型。

Bootstrap 管理员只在用户名尚不存在时创建；已有同名用户的密码不会在重启时被覆盖。

服务默认监听 `127.0.0.1:8080`。启动后打开 `http://127.0.0.1:8080/`，前端会在业务 API 返回未授权状态后显示登录层。登录状态保存在当前浏览器的 `localStorage` 中；需要重新登录时可以点击退出，或清除站点数据。

API 调用需要先登录并携带 Bearer Token：

```powershell
$session = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/v1/auth/login `
  -ContentType 'application/json' `
  -Body (@{username='admin'; password='<你的密码>'} | ConvertTo-Json)
$headers = @{Authorization="Bearer $($session.access_token)"}
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8080/v1/reviews `
  -Headers $headers `
  -ContentType 'application/json' `
  -Body (@{
    repository = 'demo/api'
    pull_request = 12
    mode = 'agentic'
    diff = "diff --git a/app.py b/app.py`n--- a/app.py`n+++ b/app.py`n@@ -1 +1,2 @@`n+password = 'secret'`n+eval(user_input)"
  } | ConvertTo-Json)
```

查询任务：

```powershell
Invoke-RestMethod -Headers $headers http://127.0.0.1:8080/v1/tasks/<task-id>
Invoke-WebRequest -Headers $headers http://127.0.0.1:8080/v1/tasks/<task-id>/report
```

运行测试：

```powershell
python -m unittest discover -s tests -v
```

## 持续集成

推送到 `main`、`codex/**`、`evoreview-main` 分支，以及所有 pull request，会在 Python 3.9 和 3.11 上运行全量测试（数据集仅保留在本地，相关测试在 CI 中自动跳过）：

1. **pytest**——使用真实 PostgreSQL 16 和 Redis 7 运行全量测试，覆盖双后端存储契约、长任务续租和重复投递。缺少本地语料的实验测试会跳过。`main`、`codex/**`、`evoreview-main` 分支推送及 PR 都触发检查。
2. **docker**——构建镜像并启动开启鉴权的容器，等待 `/health`，完成登录，并验证 `/api/skills` 中包含随包分发的 Agent Skills。

本地可设置 `EVOAGENT_TEST_DATABASE_URL`、`EVOAGENT_TEST_REDIS_URL` 启用服务集成测试；PostgreSQL 测试使用独立临时 schema，Redis 测试使用唯一命名的 Stream。

### PR 评测标注

运行 `python scripts/run_real_pr_benchmark.py cases.jsonl` 检查数据集。每条真实 PR 都需要人工审核的 `expected_findings` 列表。每个问题的 `should_comment` 必须是 JSON 布尔值。列表非空时，可以省略 `label_status` 或写成 `"labeled"`。

| 真实 PR 的标注 | 报告计数 | 模型发出评论时如何计分 |
| --- | --- | --- |
| 至少一个问题标为 `true` | `risk_cases` | 只匹配应评论的问题 |
| 列表非空，全部标为 `false` | `no_comment_cases` | 属于已标注、无需评论，每条评论记一次误报 |
| 空列表且 `"label_status": "confirmed_clean"` | `clean_cases` | 每条评论记一次误报，该 PR 的干净样本判断失败 |
| 空列表且未指定状态，或明确写为 `"unlabeled"` | `unlabeled_cases` | 保留执行和用量记录，排除在质量评分之外 |

只有人工确认干净后才能填写 `confirmed_clean`。GitHub 导入器会拒绝待标注记录。生产检出评测要求所有样本都完成标注，验证集和留出集各至少有一条应评论的风险样本。训练集可以只有负样本。默认至少 300 条真实 PR，仍要求各集合之间按仓库隔离。

固定离线样本、受控生成样本和变异样本沿用预设的干净样本。提示词进化回放在写库前拒绝待标注记录，保留原始 `should_comment` 标记，只收集应评论问题的漏报反馈。提示词和 Skill 回放分别统计干净样本与无需评论样本的正确静默率，按两组成功执行的总样本数计算综合分中的负例分项。暂缓执行时仍列出各类样本数。

### 怎样看回放指标

PR 标注和新增回放标注需提供有效的 `rule_id` 或 `cwe`。不用的字段请省略。空值、格式错误以及规则与内置 CWE 冲突都会被拒绝。两个不同的内置规则即使同属一个 CWE 也要分别匹配。仅标注 CWE 时可以按类别命中。相近类别的别名只影响归一化指标。

仅历史提示词和 Skill 回放允许同时省略两个字段。为兼容历史结果，普通检出保留位置匹配，报告单列仅有位置的标注数 `location_only_expected`、位置命中数 `location_only_hits` 和身份命中数 `identity_hits`。高风险召回的分母只含有身份的 high 和 critical 标注。模型须匹配身份且达到标注等级才计入分子。报低仍算普通检出。

对已匹配的问题，`severity_accuracy` 统计等级完全一致率，`severity_threshold_rate` 统计达到或超过标注等级的比例。只写了 `min_severity` 的历史标注仅参与达标率。回放综合分的严重度分项沿用达标率。历史回放严重度和 PR 高风险召回的定义有变，比较时请用同版评测器重跑双方。

有风险的 PR 成功执行后没有预测，属于漏报，召回率和 F1 为 0，精确率没有分母。F1 使用 `2TP / (2TP + FP + FN)`。无分母的指标在 JSON 中为 `null`，在文本中显示为 `N/A`。干净 PR 没有预测时计入干净样本准确率，不提供检出能力证据。

执行失败会保留在样本总数和执行成功率的分母中。只有已标注且成功执行的样本参与检出质量评分。查看指标时请同时看 `execution_failures`。出现执行失败时，不能据此声明生产效果或通过版本准入。端到端修复率仍覆盖全部风险 PR，安全修复率仍按全部修复尝试计算。

质量对比只使用两边都成功的配对样本，置信区间只统计有定义的重采样结果。必要的 F1 或修复门槛缺少数据时不得放行。可选指标在基线缺少分母时标为跳过。候选丢失基线已有的受保护指标时不得放行。

## 模型配置

DeepSeek 官方 API（按 Token 计费）：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'deepseek'
$env:EVOAGENT_DEEPSEEK_API_KEY = '<deepseek-api-key>'
python -m evoagent
```

通过 OpenRouter 使用有速率限制、可用性可能变化的 DeepSeek 免费模型：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'openrouter-deepseek-free'
$env:EVOAGENT_OPENROUTER_API_KEY = '<openrouter-api-key>'
python -m evoagent
```

如果指定的免费 DeepSeek 版本下线，可将 `EVOAGENT_LLM_MODEL` 改为 OpenRouter 当前提供的其他 `:free` 模型，或把 Provider 改为 `openrouter-free` 让免费路由自动选择可用模型。

原生 Anthropic Messages API（不经过 OpenAI 兼容层）：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'anthropic'
$env:EVOAGENT_ANTHROPIC_API_KEY = '<anthropic-api-key>'
# 可选：覆盖默认模型（claude-sonnet-5-5）
# $env:EVOAGENT_LLM_MODEL = '<claude-model-id>'
python -m evoagent
```

任意其他 OpenAI Chat Completions 兼容端点使用 `custom`：

```powershell
$env:EVOAGENT_LLM_PROVIDER = 'custom'
$env:EVOAGENT_LLM_BASE_URL = 'https://example.com/v1'
$env:EVOAGENT_LLM_API_KEY = '<token>'
$env:EVOAGENT_LLM_MODEL = '<model-name>'
```

密钥只通过环境变量读取，不要提交到仓库。

项目启动时会自动读取项目根目录的 `.env`，也兼容 `evoagent/.env`；系统环境变量优先于 `.env` 文件。推荐将以下内容写入根目录 `.env`（该文件已被 `.gitignore` 忽略）：

```env
EVOAGENT_LLM_PROVIDER=deepseek
EVOAGENT_DEEPSEEK_API_KEY=你的真实APIKey
```

## GitHub Webhook

项目使用“GitHub 仓库 Webhook + 公网转发 + fine-grained PAT”接收 PR 事件，不需要创建或安装 GitHub App：

```text
GitHub Pull request 事件
        │
        ▼
https://<公网域名>/webhooks/github
        │  公网转发
        ▼
http://127.0.0.1:8080/webhooks/github
        │
        ▼
EvoReview 创建异步审查任务
```

### 1. 配置 EvoReview

先生成一个 Webhook Secret，并根据需要配置 GitHub fine-grained personal access token：

```powershell
$webhookBytes = New-Object byte[] 32
[Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($webhookBytes)
$env:EVOAGENT_GITHUB_WEBHOOK_SECRET = [Convert]::ToBase64String($webhookBytes)

# 私有仓库、PR 评论回写或自动修复需要；只审查公开仓库且不回写时可以不配置。
$env:EVOAGENT_GITHUB_TOKEN = '<GitHub fine-grained PAT>'

# 默认关闭。设为 true 后，审查完成时更新或创建 PR 评论。
$env:EVOAGENT_AUTO_POST_REVIEW = 'true'

python -m evoagent
```

Webhook Secret 用于验证 GitHub 请求头中的 HMAC-SHA256 签名，不能与登录用的 `EVOAGENT_AUTH_SECRET` 混用。Webhook 请求不携带管理台 Bearer Token；`/webhooks/github` 使用签名而不是用户登录进行认证。

fine-grained PAT 只授权需要接入的仓库，并按功能授予最小权限：

- 读取私有仓库 PR Diff：`Contents: Read`、`Pull requests: Read`；
- 回写审查评论：`Pull requests: Read and write`；
- 创建自动修复分支和提交：`Contents: Read and write`、`Pull requests: Read and write`。

只接收 Webhook 但不访问私有仓库、不回写评论且不执行自动修复时，可以不设置 PAT。密钥必须在启动 EvoReview 前设置，修改后需要重启服务。

### 2. 建立公网转发

GitHub 无法访问 `127.0.0.1`，需要把公网 HTTPS 地址转发到本地 `http://127.0.0.1:8080`。任选一种已安装的转发工具，例如：

```powershell
# Cloudflare Quick Tunnel
cloudflared tunnel --url http://127.0.0.1:8080

# 或 ngrok
ngrok http 8080
```

命令启动后会显示一个形如 `https://example.trycloudflare.com` 或 `https://example.ngrok-free.app` 的公网 HTTPS 地址。保持 EvoReview 和转发进程同时运行。临时公网地址通常会在转发工具重启后变化，变化后必须同步更新 GitHub Webhook 的 Payload URL。

上述快捷转发会把 8080 端口上的管理台和 API 一并暴露到公网，因此必须保持 `EVOAGENT_AUTH_REQUIRED=true`，并使用强管理员密码和随机 `EVOAGENT_AUTH_SECRET`。长期部署建议通过反向代理只公开 `/webhooks/github`（以及按需公开 `/health`），不要向公网暴露整个管理台。

部署在隧道或反向代理之后时，请把代理地址配置到 `EVOAGENT_TRUSTED_PROXIES`（逗号分隔的 IP/CIDR，例如本地 cloudflared 或 ngrok 用 `127.0.0.1`）。只有可信代理提供的 `X-Forwarded-For` 才会用于登录限流，否则所有请求共享代理地址，单个攻击者即可耗尽共享限额。代理后的管理台可从回环地址之外访问，因此启动校验会在 `EVOAGENT_TRUSTED_PROXIES` 非空但 `EVOAGENT_AUTH_REQUIRED` 未开启时直接拒绝启动。

### 3. 在 GitHub 仓库中添加 Webhook

进入目标仓库的 **Settings → Webhooks → Add webhook**，填写：

- **Payload URL**：`https://<公网域名>/webhooks/github`；
- **Content type**：`application/json`；
- **Secret**：与 `EVOAGENT_GITHUB_WEBHOOK_SECRET` 完全相同；
- **SSL verification**：保持启用；
- **Which events would you like to trigger this webhook?**：选择 **Let me select individual events**，只勾选 **Pull requests**；
- **Active**：保持勾选。

EvoReview 会处理 `opened`、`reopened` 和 `synchronize` 三种 PR 动作；其他 `pull_request` 动作会正常接收但被忽略。服务会根据 payload 中的 `diff_url` 下载 Diff，并异步创建审查任务。

### 4. 验证连接

先确认本地服务和公网地址都能访问健康检查：

```powershell
Invoke-RestMethod http://127.0.0.1:8080/health
Invoke-RestMethod https://<公网域名>/health
```

然后新建 PR、重新打开 PR，或向 PR 推送一次提交。在 GitHub 的 **Settings → Webhooks → Recent Deliveries** 中应看到 `/webhooks/github` 返回 `202`；管理台的任务中心随后会出现对应审查任务。如果失败，优先检查公网转发进程是否仍在运行、Payload URL 是否包含 `/webhooks/github`、Secret 是否一致，以及 PAT 是否有目标仓库权限。

默认只在管理台保存结果。只有 `EVOAGENT_AUTO_POST_REVIEW=true` 时才会向 PR 回写评论。

设置 `EVOAGENT_INLINE_REVIEW_COMMENTS=true` 后，每条被接受的 Finding 还会以 GitHub 内联审查评论的形式挂到对应新增行。该功能需要 `Pull requests: Read and write` 权限；内联投递是尽力而为，失败不会影响总结评论或审查结果。

设置 `EVOAGENT_AUTO_POST_CHECKS=true` 后，会为被审查的 commit 发布一个完成的 `EvoReview` Check Run。高风险 Finding 结果为 `failure`，其他 Finding 为 `neutral`，干净审查为 `success`。Check Run 需要 GitHub App 的 `Checks: write` 权限；PAT 通常无法创建。Check Run 投递同样是尽力而为。

自动修复只覆盖可确定安全的规则，例如调试输出、`shell=True` 和硬编码 Python 凭据；结果始终提交到新的 `evoagent/fix-pr-*` 分支，不直接修改源分支。未配置 `EVOAGENT_REPAIR_TEST_COMMAND` 时，修复链在静态检查后即停止，只返回建议——不提交任何 commit，也不会宣称"测试已通过"。

`EVOAGENT_REPAIR_TEST_COMMAND` 会在 PR 源仓库（可能是攻击者控制的 fork）的解压副本中执行；环境变量受限，但没有网络或容器隔离。仅对可信仓库配置该命令，或把 EvoReview 放在一次性环境中运行。设置 `EVOAGENT_TEST_EXECUTION_ALLOW_UNTRUSTED=false` 可以保留命令配置但停止执行仓库测试，编译检查仍会运行。同样的开关适用于 Agent 的 `run_repository_checks(kind="tests")` 工具；`kind="compile"` 仍然可用。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/health` | 未鉴权的存活检查（仅返回状态） |
| `GET` | `/openapi.json` | 面向公开 API 的 OpenAPI 3.0 机器可读契约 |
| `GET` | `/health/detail` | 部署详情；需要 `read` 权限 |
| `POST` | `/v1/auth/login` | 登录并获取租户绑定的短期 Bearer Token |
| `POST` | `/v1/auth/token` | 为自己签发租户绑定的长效 Bearer Token；平台管理员可为其他用户签发 |
| `POST` | `/v1/reviews` | 创建同步审查任务 |
| `POST` | `/v1/reviews?async=true` | 创建异步审查任务 |
| `GET` | `/v1/tasks/{id}` | 获取状态、执行记录和报告 |
| `GET` | `/v1/tasks/{id}/report` | 获取 Markdown 报告 |
| `GET` | `/v1/tasks/{id}/sarif` | 以 SARIF 2.1.0 获取报告 |
| `GET` | `/v1/tasks/{id}/feedback` | 获取该已完成任务的反馈历史 |
| `POST` | `/v1/tasks/{id}/fix` | 创建自动修复分支和提交 |
| `POST` | `/v1/tasks/{id}/feedback` | 回流误报、漏报或坏修复 |
| `POST` | `/v1/tasks/{id}/cancel` | 请求取消任务 |
| `POST` | `/v1/tasks/{id}/resume` | 从最近 checkpoint 续跑任务 |
| `POST` | `/v1/tasks/{id}/comment` | GitHub 故障后重新投递已保存的审查评论 |
| `GET/POST/DELETE` | `/v1/repository-grants` | 查询、授予或撤销租户的仓库访问权限 |
| `GET/POST` | `/v1/users` | 查询租户用户，或创建/更新租户成员关系 |
| `GET/POST` | `/v1/tenants` | 查询或创建租户（平台权限） |
| `GET/POST` | `/v1/tenant-quota` | 查询或配置每日审查数、Token 和成本上限 |
| `POST` | `/v1/platform/users/{username}/platform-admin` | 授予或撤销平台权限（平台权限） |
| `POST` | `/v1/users/{username}/password` | 重置租户用户密码 |
| `POST` | `/v1/users/{username}/active` | 启用或停用租户用户 |
| `POST` | `/webhooks/github` | 接收 GitHub PR webhook |
| `POST` | `/v1/skills/reload` | 动态重新加载 Skill |
| `POST` | `/v1/evolution/auto` | 从失败案例生成并评测提示词版本 |
| `POST` | `/v1/evolution/propose` | 评测指定提示词候选版本 |
| `GET/POST` | `/v1/evaluation/cases` | 查询或增加版本化评测样本 |
| `GET` | `/v1/evolution/status` | 查询模型与评测门禁就绪状态 |
| `GET` | `/v1/evolution/runs` | 查询持久化的新旧版本评测记录 |
| `GET` | `/v1/skills/{name}/versions` | 查询租户的 Prompt 版本链 |
| `POST` | `/v1/skills/{name}/versions/{version}/activate` | 激活或回滚版本 |
| `POST` | `/v1/skill-evolution/auto` | 从确认反馈生成、回放并门禁 Skill 候选 |
| `POST` | `/v1/skill-evolution/propose` | 评测指定 Agent Skill `SKILL.md` artifact |
| `GET` | `/v1/skill-evolution/status?skill_name={name}` | 查询 Skill 门禁与激活版本 |
| `GET` | `/v1/skill-evolution/runs` | 查询 Skill 进化运行与指标 |
| `GET` | `/v1/skill-evolution/{name}/versions` | 查询 Skill artifact 版本链 |
| `POST` | `/v1/skill-evolution/{name}/versions/{version}/activate` | 激活或回滚 Skill artifact |
| `GET` | `/metrics` | Prometheus 文本指标 |
| `GET` | `/api/alerts` | 查询租户告警 |
| `POST` | `/api/alerts/{id}/resolve` | 解决一条 open 状态的租户告警 |
| `GET` | `/api/audit` | 查询租户审计日志 |
| `GET` | `/api/queue/dead-letters` | 查询死信任务 |
| `POST` | `/v1/queue/dead-letters/replay` | 重放死信任务 |
| `GET/POST` | `/api/deployments/llm-review`、`/v1/deployments/llm-review` | 查询或配置灰度/影子发布 |

`POST /v1/reviews` 的 `diff` 最大默认 1 MiB；单任务默认最多 8 步、120 秒。可通过环境变量调整，详见 `.env.example`。Markdown 报告默认最多渲染 `EVOAGENT_REPORT_MAX_FINDINGS`（50）条 finding，并注明省略数量；JSON 报告仍包含全部 finding。

## 隔离与任务恢复

Prompt 版本、评测样本、演化记录和死信操作均按登录租户隔离。租户隔离引入前写入的旧数据会在首次以非 `default` 的 `EVOAGENT_DEFAULT_TENANT_ID` 启动时归属到该租户，`schema_meta` 标记记录迁移结果。如果目标租户已存在相同的唯一键（例如相同的仓库授权），该旧行会保留在 `default` 并输出警告，待冲突解决后的下次启动自动重试。

默认的分批引擎按顺序执行各个 Worker，保证 Token 预留顺序稳定。任务进入 `PAUSED_BUDGET` 后，在任务中心打开详情即可追加预算或取消。也可向 `POST /v1/tasks/{id}/resume` 提交 `{"additional_tokens": 40000}`，每次允许追加 1 至 1,000,000 个 Token。恢复失败或已取消的任务时，如无需追加预算，发送 `{}` 即可。入队成功后仍需查询任务状态确认执行结果。

每次显式恢复会生成新的投递 ID，沿用原任务及已完成批次。新建分批任务首次执行时会固定 Agent Skill 目录和版本。之后激活新版不会改变已暂停任务的审查规则。请在任务完成前保留原有磁盘技能包。未保存技能目录的旧检查点仍使用当前生效的技能。

### 数据保留

将 `EVOAGENT_TASK_DATA_RETENTION_DAYS` 设为正数后，系统会定期删除超过保留窗口的成功、失败或取消任务的原始 diff、checkpoint 与协作消息；任务记录、最终报告和 trace 事件仍保留用于审计。

另外三个独立窗口用于其余元数据：

- `EVOAGENT_FAILURE_CASE_RETENTION_DAYS`：只删除已解决的失败案例，未解决的用户反馈保留。
- `EVOAGENT_AUDIT_RETENTION_DAYS`：删除超过窗口的审计记录。
- `EVOAGENT_ALERT_RETENTION_DAYS`：只删除已解决的告警，未解决告警保留。

四项配置默认均为 `0`，表示关闭对应清理。审计记录按设计是追加写入的，只有合规策略要求限制存储时再开启审计保留。

### 租户生命周期

平台权限与租户管理员的 `manage` 权限分离。为初始运维账号设置 `EVOAGENT_BOOTSTRAP_ADMIN_PLATFORM_ADMIN=true`，通过 `POST /v1/tenants` 创建租户，并使用带 `tenant_id` 的 `POST /v1/users` 在其他租户中创建账号。平台权限可通过 `/v1/platform/users/{username}/platform-admin` 授予或撤销。

用户名全局唯一。`POST /v1/users` 遇到已存在的用户名会直接拒绝，而不是把新的成员关系挂到该账号上，因此租户管理员无法"认领"其他租户的账号并重置其全局密码。由于密码、启用状态和平台权限都存储在全球用户行上，租户管理员只能重置或禁用"仅属于本租户"的账号；跨租户共享的账号和平台管理员账号都需要平台权限，且只有平台管理员可以为其他用户签发令牌。

### 租户配额

每日审查数、Token 和成本上限默认均为 `0`（不限制），可通过 `GET/POST /v1/tenant-quota` 按租户覆盖。配额耗尽时创建审查返回 HTTP `429`；每次审查完成后记录实际 Token 和成本。

### 仓库授权

仓库授权对审查是可选的。租户没有任何授权记录时，审查保持原单租户行为（开放）；一旦存在授权记录，只有已列出的仓库可用。自动修复更严格：它会用服务端 GitHub 凭据推送分支和 Draft PR，因此 `POST /v1/tasks/{id}/fix` 始终要求一条显式的 `auto_fix=true` 授权记录，即使该租户没有其他授权。设置 `EVOAGENT_REQUIRE_AUTO_FIX_GRANT=false` 可恢复旧的开放行为；设置 `EVOAGENT_REQUIRE_REPOSITORY_GRANTS=true` 则在添加授权前拒绝所有仓库。管理员可通过 API 管理（均按租户隔离并写入审计日志）：

```bash
curl -X POST http://127.0.0.1:8080/v1/repository-grants \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"repository":"org/repo","auto_fix":true}'
curl http://127.0.0.1:8080/v1/repository-grants -H "Authorization: Bearer $TOKEN"
curl -X DELETE "http://127.0.0.1:8080/v1/repository-grants?repository=org/repo" \
  -H "Authorization: Bearer $TOKEN"
```

### GitHub App 配置

`EVOAGENT_GITHUB_SETUP_STATE` 是启用 GitHub App 配置的高熵服务端密钥，留空即禁用 setup。`/github/install` 需要 `manage` Bearer token：它会签发一次性、绑定租户的 setup state（10 分钟有效）并跳转到 GitHub（使用 `Accept: application/json` 时返回 `{"url": ...}`）。`/github/setup` 接受该 state 或已认证的 `manage` token，并在首次使用时消费 state，泄露的 URL 无法重放。未完成 setup 的 installation 会被 webhook 拒绝，除非设置 `EVOAGENT_ALLOW_UNBOUND_INSTALLATIONS=true`；`EVOAGENT_PUBLIC_BASE_URL` 用于 setup 完成后的跳转。

本地仓库工具需要管理员在服务端配置 `EVOAGENT_REPOSITORY_ROOTS_JSON`，例如 `{"default":{"org/repo":"D:/checkouts/repo"}}`。请求不能选择其他服务器目录；省略 `repository_root` 时使用该映射。未配置映射则仅审查传入的 diff，解析后指向 checkout 外部的路径会被拒绝；密钥文件（模板之外的 `.env` 变体、`.ssh/`、私钥和凭据文件）不会提供给仓库工具。

任务创建时固定实际 Prompt 版本；灰度任务执行候选版本，影子任务使用独立任务和检查点，不写入记忆或发布 GitHub 评论。重试不会切换任务版本。取消及失败任务可以恢复，运行中的任务不能重复恢复；Webhook 入队失败后保留可恢复记录，再投递时复用原任务。

Redis 投递会续租、在重投失败任务前先退避，并在 24 小时内去重已成功的逻辑消息。Stream 与死信 Stream 分别按 `EVOAGENT_QUEUE_STREAM_MAXLEN` 和 `EVOAGENT_QUEUE_DLQ_MAXLEN` 裁剪。故障或去重窗口过期后仍采用至少一次投递语义，外部副作用应保留自身幂等键。任务被取消时投递直接结束，不会重试、进入死信或触发告警。

## 架构

```text
HTTP / GitHub Webhook
        │
        ▼
 ReviewService ── TaskStore(SQLite / PostgreSQL)
        │
        ▼
        ReviewHarness (EvoReview Runtime / checkpoint / resume / budget / trace)
        │
        ├── DiffParser
        ├── Redis Streams / ACK / lease / retry / DLQ
        └── Agentic Lead/Workers
              ├── Lead：一次任务分配并判定风险；高风险时最多请求一轮返工；最终综合
              ├── Security Worker：输入/权限/敏感数据/危险调用链
              ├── Correctness/Reliability Worker：状态/异常/并发/资源/兼容性
              ├── Critic Worker：一次性盲审、反例与证据挑战
              └── Gates：格式、证据、置信度和 Finding 门禁
```

## Skills 的定位与编写方式

`evoagent/skill_assets/` 下的目录是 Agent Skill 包，不是工具连接器目录。它们目前以审查领域为中心，是因为本项目的产品目标是代码审查；Skill 的职责是把某个领域的判断标准、调查步骤和输出约束注入模型，而不是自己执行 SQL、调用 GitHub 或创建网络连接。

一个 Skill 包至少包含一个 `SKILL.md`：

```text
evoagent/skill_assets/<skill-name>/
└── SKILL.md                 # YAML 元数据 + 完整运行指令
```

`SKILL.md` 的 frontmatter 由运行时读取：

- `name`：必须与目录名一致，且只使用小写字母、数字和连字符；
- `description`：只用于目录发现和路由，应该短而明确地说明何时启用；
- `allowed-tools`：该 Skill 允许 worker 使用的工具名集合。它是权限声明，不会安装或连接工具；最终权限还会与角色权限取交集；

frontmatter 后的 Markdown 正文才是 Skill 的核心。正文会在 Lead 选中 Skill 后注入对应 worker 的上下文，因此应写成可执行的审查协议，而不是几条标签式提示词。推荐至少包含：任务边界、适用/不适用范围、逐步调查流程、边界条件清单、证据与严重性标准、误报排除规则、修复与验证要求，以及稳定的输出字段。

Skill 可以附带文本资源（例如规范摘录、查询模板或测试清单）。运行时会把资源列入 Skill 包，并仅为已选中的 Skill 注册 `read_skill_resource`；资源不能通过路径穿越或符号链接逃逸出包目录。真正的工具连接由运行时的 `RepositoryToolSuite`、外部集成或插件提供，Skill 只声明“可以使用哪些已经存在的工具”。

运行时流程如下：

```text
磁盘扫描 SKILL.md
        ↓ 只暴露 name/description 给 Lead
Lead 选择相关 Skill
        ↓ 注入 instructions，并收窄 allowed-tools
Worker 使用仓库工具取证
        ↓
Finding gate 校验格式、证据、置信度和发布条件
```

因此，把 Skill 内容直接硬编码到全局上下文并不能完全等价：那会让每个任务都携带全部领域规则，增加上下文长度和相互干扰；Skill 机制可以按任务选择、限制工具权限、热加载版本，并通过 `/v1/skill-evolution/*` 做候选评测、门禁和回滚。对于只有一两句、没有独立选择价值的规则，直接放在全局 prompt 更合适；只有当一组规则有清晰边界、需要按场景启用或需要独立演进时，才应该做成 Skill。

本仓库的内置 Skill 已按上述结构补充了完整的 Mission、Review procedure、Checklist、Evidence/severity、Remediation/verification 和 Output contract。新增 Skill 时可复制其中一个目录，再根据领域替换这些章节，并用 `POST /v1/skills/reload` 让新任务加载最新版本。
