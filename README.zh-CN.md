# gh-mcp

[English](README.md) | [中文](README.zh-CN.md)

一个只读的 [MCP](https://modelcontextprotocol.io) 服务器，让 agent 搜索**公开**的 GitHub 仓库、代码、commit、issue 和 pull request，并读取搜索结果——文件、带评论串的 issue、带 diff 和 review 的 pull request、单个 commit。本地以 stdio 运行，也可作为 Docker 容器以 Streamable HTTP 提供远程 MCP 接入。共九个 GitHub 只读工具（另有三个可选图谱工具），没有任何写操作。

```text
search_repositories   关键词 + 限定符     →  公开仓库
search_code           关键词 + 限定符     →  公开仓库中的代码
search_commits        关键词 + 限定符     →  公开仓库中的 commit
search_issues         关键词 + 限定符     →  公开仓库中的 issue
search_pull_requests  关键词 + 限定符     →  公开仓库中的 pull request
get_file_contents     owner/repo + 路径  →  文件、目录列表或仓库树
get_issue             owner/repo + 编号  →  单个 issue 及其描述，可选评论串
get_pull_request      owner/repo + 编号  →  单个 pull request，可选文件清单、diff、review 评论与 review
get_commit            owner/repo + sha   →  单个 commit：消息、作者、改动文件、补丁

graph_build           owner/repo         →  仓库的知识图谱（可选）
graph_query           句柄 + 问题        →  相关子图，作为回答
graph_list            —                  →  已建图谱清单
```

## 舰队

gh-mcp 与 pve-mcp、vuln-db-server 运行在同一个家庭实验室，曾是 [ohmymcp 舰队](https://github.com/raystyle/ohmymcp)的成员——该控制平面已于 2026-12 退役。部署现为本仓自管：`deploy/compose.yml` 即 LAN 主机上运行的线上定义。

## 为什么做这个

如果你想让 agent 拥有 GitHub 的全部能力，GitHub 官方的远程 MCP 服务器是正确选择。如果你只想要“搜索公开仓库、代码、issue 和 PR，然后读取它们”，官方服务器会把 40 多个工具（建仓库、推文件、合并 PR 等）带进每一次对话。本服务器是窄版本：

- **十二个工具，全部只读。** 九个 GitHub 读取工具加三个可选图谱工具，对 GitHub 全部标注 `readOnlyHint`，没有任何写入 GitHub 的代码路径。
- **只服务公开数据。** 仓库、issue 和 PR 查询总是携带 `is:public`，由 GitHub 在服务端过滤；代码搜索中来自私有仓库的结果会在模型看到之前被丢弃；所有读取工具——`get_file_contents`、`get_issue`、`get_pull_request`、`get_commit`——在请求内容之前会先确认仓库是公开的，否则拒绝。
- **输出精简。** 结果渲染成紧凑的 markdown 而不是原始 API JSON；过长的描述会被截断。
- **异步、标准技术栈。** 基于官方 Python SDK（`mcp`）和 `httpx.AsyncClient`。

## 安装

发布历史见 [CHANGELOG.md](CHANGELOG.md)。需要 [uv](https://docs.astral.sh/uv/)。

```bash
uv tool install git+https://github.com/raystyle/gh-mcp
gh-mcp --version
```

也可以免安装直接运行：

```bash
uvx --from git+https://github.com/raystyle/gh-mcp gh-mcp --version
```

服务器本身不接受参数，在 stdin/stdout 上讲 MCP。

## 令牌

服务器启动时从环境变量读取令牌：优先 `GITHUB_PAT`，其次是 `GITHUB_TOKEN`。

| 工具                  | 无令牌                            | 有令牌 |
| --------------------- | --------------------------------- | ------ |
| `search_repositories` | 可用（速率限制更低）              | 可用   |
| `search_code`         | 拒绝并给出说明性错误              | 可用   |
| `search_commits`      | 可用（GitHub 速率限制较低）        | 可用   |
| `search_issues`       | 可用（速率限制更低）              | 可用   |
| `search_pull_requests`| 可用（速率限制更低）              | 可用   |
| `get_file_contents`   | 可用（速率限制更低）              | 可用   |
| `get_issue`           | 可用（速率限制更低）              | 可用   |
| `get_pull_request`    | 可用（速率限制更低）              | 可用   |
| `get_commit`          | 可用（速率限制更低）              | 可用   |

GitHub 要求代码搜索必须认证，所以该工具无法匿名运行。令牌决定可见范围：仅限公开仓库的令牌永远看不到私有匹配；权限更宽的令牌产生的私有匹配，在 API 允许的范围内由本服务器剔除（仓库和代码搜索结果带有可见性标志；issue 搜索结果不带，因此过滤依赖 `is:public` 限定符，由 GitHub 在服务端生效）。

## 在 MCP 客户端中使用

Claude Code：

```bash
claude mcp add-json gh-mcp '{"command":"gh-mcp","env":{"GITHUB_PAT":"<你的令牌>"}}'
```

任何接受 stdio 服务器命令的客户端：

```json
{
  "mcpServers": {
    "gh-mcp": {
      "command": "gh-mcp",
      "env": { "GITHUB_PAT": "<你的令牌>" }
    }
  }
}
```

如果令牌已在服务器进程的环境中，可省略 `env` 块。

## 以 Docker 服务运行（远程 MCP）

同一服务器也提供 Docker 镜像，以 Streamable HTTP 提供远程 MCP 接入，供不本地拉起进程的智能体连接。

```bash
docker build -t gh-mcp .
docker run -d --name gh-mcp -p 8080:8080 \
  -e GITHUB_PAT=<你的令牌> \
  -e GH_MCP_BEARER_TOKEN=<自定义接入令牌> \
  gh-mcp
```

或用 `docker compose up -d`（从环境或 `.env` 文件读取 `GITHUB_PAT` 与 `GH_MCP_BEARER_TOKEN`；未设置接入令牌时 compose 会拒绝启动）。

服务器监听 `0.0.0.0:8080`，MCP 端点为 `/mcp`（无状态，前面可放任意 HTTP 负载均衡）。这里有相互独立的两层凭据：

- **`GH_MCP_BEARER_TOKEN`**——守卫*本服务器*的接入。所有客户端必须携带 `Authorization: Bearer <token>`。仅在你信任的网络中才可留空；否则任何能访问该端口的人都在消耗你的 GitHub 令牌速率额度。
- **`GITHUB_PAT` / `GITHUB_TOKEN`**——服务器自身访问 GitHub 用的凭据，用于全部上游请求。可选，行为与 stdio 模式一致。

远程 MCP 客户端接入示例：

```bash
claude mcp add --transport http gh-mcp http://<主机>:8080/mcp --header "Authorization: Bearer <接入令牌>"
```

或写入项目的 `.mcp.json`：

```json
{
  "mcpServers": {
    "gh-mcp": {
      "type": "http",
      "url": "http://<主机>:8080/mcp",
      "headers": { "Authorization": "Bearer <接入令牌>" }
    }
  }
}
```

### 部署到局域网机器（一次真实部署的记录）

发布 tag 会自动构建并推送 `ghcr.io/raystyle/gh-mcp`（多架构），部署只需拉镜像，不必本地构建。在装有 Docker 的 Ubuntu 主机上：

```bash
mkdir -p ~/srv/gh-mcp/data
printf 'GH_MCP_BEARER_TOKEN=%s
' "$(openssl rand -hex 24)" > ~/srv/gh-mcp/.env
docker run -d --name gh-mcp --restart unless-stopped -p 8080:8080   -v ~/srv/gh-mcp/data:/app/data --env-file ~/srv/gh-mcp/.env ghcr.io/raystyle/gh-mcp:0.4
```

更新是手动的（`docker compose pull && docker compose up -d`——舰队共享的 watchtower 已退役）。`:0.4` 次版本标签意味着拉取即得补丁版本、次版本不漂移；要冻结更新就钉死精确 tag（如 `:0.4.2`）。

首次部署容易踩的两个坑，部署后值得核对：

- **绑定挂载属主。** 挂载目录属主是宿主机用户（常见 uid 1000），而容器以非 root 的 `gh-mcp` 用户（uid 999）运行，`/app/data` 初始不可写，图谱工具会报错拒绝。在宿主机 `chown -R 999:999 ~/srv/gh-mcp/data` 即可；镜像本身已内置 `GH_MCP_DATA_DIR=/app/data`。
- **可达地址。** 多网卡主机只在其中一个接口上可达——在客户端机器用 `curl -X POST http://<ip>:8080/mcp ...` 先探测，再写进 `.mcp.json`。

启动后验证鉴权：不带令牌的 POST 必须返回 401，带令牌返回 200。

## 工具

### `search_repositories`

搜索公开仓库。`query` 接受 GitHub 仓库搜索语法，例如 `mcp server stars:>100 language:python`、`topic:openwrt`，或普通关键词。

| 参数    | 类型   | 默认值  | 说明                                              |
| ------- | ------ | ------- | ------------------------------------------------- |
| `query` | string | —       | 必填，最多 256 字符                               |
| `sort`  | string | `best`  | `best`、`stars`、`forks`、`help-wanted-issues`、`updated` |
| `order` | string | `desc`  | 仅当 `sort` 不是 `best` 时生效                    |
| `limit` | int    | 20      | 1–50                                              |
| `page`  | int    | 1       | 从 1 开始                                          |

### `search_code`

搜索公开仓库中的代码。`query` 接受 GitHub 代码搜索语法，例如 `O_NOFOLLOW language:python` 或 `create_connected_server_and_client_remote_streams repo:modelcontextprotocol/python-sdk`。每条结果最多返回两段匹配文本。

| 参数    | 类型   | 默认值 | 说明              |
| ------- | ------ | ------ | ----------------- |
| `query` | string | —      | 必填，最多 256 字符 |
| `limit` | int    | 20     | 1–50              |
| `page`  | int    | 1      | 从 1 开始          |

### `search_commits`

搜索公开仓库中的 commit——一个功能是怎么落地的，一个 bug 是怎么修的。`query` 接受 GitHub 的 commit 搜索语法：`fix memory leak repo:golang/go`、`add windows support language:go`、`author:torvalds`。部分纯限定符查询会被 GitHub 拒绝，稳妥起见至少带一个搜索词。

| 参数    | 类型   | 默认值 | 说明                                          |
| ------- | ------ | ------ | --------------------------------------------- |
| `query` | string | —      | 必填，最多 256 字符                           |
| `sort`  | string | `best` | `best`、`author-date`、`committer-date`       |
| `order` | string | `desc` | 仅当 `sort` 不是 `best` 时生效                |
| `limit` | int    | 20     | 1–50                                          |
| `page`  | int    | 1      | 从 1 开始                                     |

### `search_issues` / `search_pull_requests`

搜索公开仓库中的 issue（或 pull request）。`query` 接受 GitHub 的 issue 搜索语法：`memory leak repo:python/cpython state:open`、`docker label:good-first-issue`、`fuzz repo:rust-lang/rust is:merged` 等。工具会自动加上 `is:issue`（或 `is:pr`）和 `is:public`；每条结果显示状态、标签、评论数和一行描述摘要。

| 参数    | 类型   | 默认值  | 说明                                       |
| ------- | ------ | ------- | ------------------------------------------ |
| `query` | string | —       | 必填，最多 256 字符                        |
| `sort`  | string | `best`  | `best`、`comments`、`reactions`、`created`、`updated` |
| `order` | string | `desc`  | 仅当 `sort` 不是 `best` 时生效             |
| `limit` | int    | 20      | 1–50                                       |
| `page`  | int    | 1       | 从 1 开始                                   |

### `get_issue` / `get_pull_request`

读取公开仓库中的单个 issue 或 pull request：标题、状态、标签、作者、评论数，以及最多 100 行描述。`get_issue` 的 `comments` 参数可附带对话评论（最多 100 条，正文与描述同样裁剪）。传入 PR 编号时，这些是它的对话评论；diff 行上的评论是 review 评论，由 `get_pull_request` 的 `review_comments=true` 读取。`get_pull_request` 用 `detail` 分级读取改动——`none`（默认）只读描述，`stats` 加改动文件清单（文件名、状态、每文件 +增/-删行，最多 100 个文件，无 patch 文本），`full_patch` 再加完整 diff 原文本（diff 代码块，2 万字符裁剪）；另有 `review_comments=true` 读 diff 上的行内评论（文件、行号、作者、正文），`reviews=true` 读已提交的 review（状态、作者、摘要）。

| 参数                        | 类型   | 默认值 | 说明                                    |
| --------------------------- | ------ | ------ | --------------------------------------- |
| `owner`                     | string | —      | 必填                                    |
| `repo`                      | string | —      | 必填                                    |
| `issue_number` / `pull_number` | int | —      | 必填；issue/PR URL 中的编号             |
| `comments`（get_issue）     | bool   | `false` | 附带对话评论，最多 100 条              |
| `detail`（get_pull_request）| string | `none`  | `none`、`stats`、`full_patch`          |
| `review_comments`（get_pull_request） | bool | `false` | 附带 diff 行内评论，最多 100 条 |
| `reviews`（get_pull_request） | bool  | `false` | 附带已提交的 review，最多 100 条      |

### `get_commit`

读取公开仓库中的单个 commit：消息、作者、日期和改动的文件。SHA 用 `search_commits` 找到（或从 PR 中取）；`sha` 也接受分支名或标签名，GitHub 会解析。

| 参数     | 类型   | 默认值  | 说明                                                  |
| -------- | ------ | ------- | ----------------------------------------------------- |
| `owner`  | string | —       | 必填                                                  |
| `repo`   | string | —       | 必填                                                  |
| `sha`    | string | —       | 必填；commit SHA 或可解析的分支/标签名                |
| `detail` | string | `stats` | `stats`：文件清单带 +增/-删，无 patch。`full_patch`：再加每文件 patch，共用 2 万字符预算。`none`：仅消息与元数据 |

### `get_file_contents`

读取公开仓库中的文本文件、列目录或查看仓库树。返回内容取决于 `path`：

| `path` 指向      | `recursive`        | 结果                               |
| ---------------- | ------------------ | ---------------------------------- |
| 文件             | —                  | 文件内容，每次最多 400 行          |
| 目录             | `false`（默认）    | 目录下一层的条目                   |
| 目录或空（根）   | `true`             | 整棵子树，缩进树形展示             |

| 参数         | 类型           | 默认值  | 说明                                        |
| ------------ | -------------- | ------- | ------------------------------------------- |
| `owner`      | string         | —       | 必填                                        |
| `repo`       | string         | —       | 必填                                        |
| `path`       | string         | `""`    | 空表示仓库根目录                            |
| `ref`        | string 或 null | `null`  | 分支、标签或 commit SHA；缺省为默认分支     |
| `recursive`  | bool           | `false` | 显示目录整棵子树而不是一层                  |
| `start_line` | int            | 1       | 起始行；目录时忽略                          |
| `end_line`   | int 或 null    | `null`  | 结束行；目录时忽略                          |

搜索类工具返回 markdown：头部是结果窗口和总数，每条结果一段，结尾在有更多页或隐藏了私有匹配时给出提示。大文件按窗口返回：头部说明当前显示的行以及续读所需的 `start_line`。二进制文件和超过 1 MB 的文件（GitHub 该端点的上限）会被拒绝并说明原因。递归树最多显示 400 个条目；可用 `path` 收窄。issue 或 pull request 的描述最多显示前 100 行，其余部分可按提示访问 URL 阅读；评论正文同享 100 行纪律。diff 文本——PR 的 `full_patch`、commit 的每文件 patch——是 diff 代码块里的原文本（绝不 JSON 转义），2 万字符预算，裁剪时提示去 URL 读取、且 `detail=stats` 的文件清单不受影响；每条截断提示都写明缺了什么、去哪里读。

## 图谱工具（可选）

另有三个工具把公开仓库变成可查询的知识图谱，基于 [Graphify](https://github.com/Graphify-Labs/graphify) 库（PyPI 包名 `graphifyy`，Apache-2.0）构建。需要可选依赖和 PATH 上的 `git`：

```bash
uv tool install "gh-mcp[graph]"   # 或：uv tool install gh-mcp && uv tool install "graphifyy"
```

| 工具          | 作用 |
| ------------- | ---- |
| `graph_build` | 浅克隆公开仓库，用 tree-sitter 把代码解析成知识图谱，注册到不透明句柄（如 `graph_a3f9x2mq`）下。重建需显式 `rebuild: true`。 |
| `graph_query` | 用自然语言提问——如 `认证如何连接到存储`——返回相关子图，带 token `budget`（默认 2000）和遍历 `depth`（1–6，默认 2）。 |
| `graph_list`  | 列出已建图谱的句柄、仓库和 commit。 |

服务器其余部分保持无状态：句柄只是模型传回的普通参数，图谱所需的一切（克隆、graph JSON、句柄库）都在一个数据目录下——默认 `~/.gh-mcp`，用 `GH_MCP_DATA_DIR` 覆盖，Docker 镜像中为 `/app/data`。代码解析本地且确定性（tree-sitter，无 LLM，数据不离开机器）。克隆和图谱仅限公开仓库；`graph_build` 在克隆前就拒绝非公开仓库，与其他工具一致。

### S3 持久化（可选）

配置 S3 后，每次构建都会镜像到对象存储——一个仅含 HEAD 的 git bundle 加上 graph.json，按 `owner/repo/<commit>` 寻址——之后构建同一 commit（含 rebuild）时直接从镜像还原：不打 GitHub 克隆、不重跑解析。`graph_list` 与构建输出会给已镜像的图谱打 `[s3]` 标记。

四个环境变量齐备且装了 `[s3]` extra（boto3）时启用；缺任何一个则完全退化为纯本地行为，功能不受影响：

```bash
uv tool install "gh-mcp[graph,s3]"
export AWS_ACCESS_KEY_ID=… AWS_SECRET_ACCESS_KEY=… AWS_ENDPOINT_URL=https://… AWS_DEFAULT_REGION=us-east-1
```

任何支持 SigV4 path-style 请求的 S3 兼容存储都可用。下载校验内容 SHA-256；上传走单对象 PUT。

本地磁盘占用有界：`GH_MCP_REPO_CACHE_MB`（默认 2048，`0` 禁用）在缓存超限时按最久未用淘汰已镜像的克隆——`graph_query` 会按需从 S3 重取缺失的 graph.json。存储侧 `GH_MCP_S3_KEEP_COMMITS`（默认 3，`0` 禁用）每仓库只保留最近 N 个 commit。

## Agent skill

[`skills/gh-research/`](skills/gh-research/) 是标准 [Agent Skills](https://agentskills.io) 格式的技能，把十二个工具组织成先例研究工作流：搜索定位 → 读取理解 → 图谱分析，附测试用例分析与错误恢复模式。可装进任何兼容 skills 的 agent（Claude Code、Cursor 等）：

```bash
npx skills add raystyle/gh-mcp
```

或把 `skills/gh-research/` 目录复制进 agent 的 skills 目录；加载器只需要 `SKILL.md`。

## 可观测性（可选）

设置了 `OPENOBSERVE_URL` 时，日志、指标和追踪发送到 [OpenObserve](https://github.com/openobserve/openobserve) 实例；不设置则服务器行为与从前完全一致（不会导入任何 OTLP SDK）。启用需装 `[observability]` extra：

```bash
uv tool install "gh-mcp[observability]"
```

```bash
OPENOBSERVE_URL=http://observe.internal:5080
OPENOBSERVE_ORG=gh_mcp
OPENOBSERVE_AUTH_TOKEN=Basic <email:password 的 base64>
OTEL_SERVICE_NAME=gh-mcp            # 区分共用同一后端的各服务
```

数据去向：

- **Traces**——每条 MCP 消息一个 span（`tools/call search_repositories …`），带工具名、协议版本和错误状态；其下的 GitHub API 调用由 httpx span 覆盖。
- **Metrics**——`mcp_requests`（按方法/工具统计调用与错误）和 `mcp_request_duration`（按工具的时延直方图）。以 `isError` 形式返回的工具错误计为错误而非成功。
- **Logs**——整个进程 WARNING 及以上的日志记录，经标准 `logging` 桥接。

后端是局域网公用服务：所有服务（本服务、`vuln-db-server` 等）指向同一 OTLP 端点、共用同一 Basic 令牌，以 `OTEL_SERVICE_NAME` 区分。部署一个：

```bash
docker run -d --name openobserve --restart unless-stopped -p 5080:5080 \
  -v ~/srv/openobserve/data:/data \
  -e ZO_ROOT_USER_EMAIL=observe@your.domain \
  -e ZO_ROOT_USER_PASSWORD="$(openssl rand -base64 18)" \
  public.ecr.aws/zinclabs/openobserve:latest
```

（注意邮箱域名必须是语法合法的——不带 TLD 的 `root@host` 会让服务启动时 panic。）

## 速率限制

GitHub 对搜索类 API 与一般 API 分别限速：有令牌时仓库搜索每分钟 30 次、issue/PR 搜索每分钟 30 次、commit 搜索每分钟 30 次、代码搜索每分钟 10 次（无令牌均为每分钟 10 次）。文件、目录树、issue、PR 和 commit 端点走一般限速：有令牌每小时 5,000 次，无令牌每小时 60 次。触发限速时，工具返回的错误会说明还需等待多久。每次搜索是一个 GitHub 请求。每个读取工具（`get_file_contents`、`get_issue`、`get_pull_request`、`get_commit`）并发发出可见性检查与内容请求（每个要求的视图一个请求），并优先返回可见性错误，因为这些端点不告知仓库是否私有。

## 开发

```bash
uv sync --group dev
uv run pytest
uv run python -m gh_mcp   # 从工作树运行服务器
```

测试使用内存中的 GitHub API 假实现，无需网络和令牌。`src/gh_mcp/github.py` 是 API 客户端，`render.py` 把结果渲染成 markdown，`server.py` 负责接入 MCP。

## 许可证

MIT
