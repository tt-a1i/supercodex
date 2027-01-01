# SuperCodex 使用指南

[返回首页](../README.md) · [版本记录](../CHANGELOG.md) · [验收记录](design-qa.md)

## 会话与待办

在总览里切换「待查看」「运行中」和「待办」，或直接搜索项目和会话。点击会话标题可以回到原对话。需要稍后处理时，用行尾的加号创建待办，项目和会话会自动填好。

- **切换来源**。同一项目目录下的会话归在一起，其他目录按所在 Git 仓库归组。启用多个来源后，总览和项目详情都可以按来源筛选。只关联项目的待办始终可见。
- **开始待办**。在 macOS 上点击「开始」。如果已关联 Codex 会话，插件会打开原对话并复制带待办 ID 的指令，请粘贴后发送。如果只关联项目，插件会新建对话并预填指令。发送后，Codex 通过插件将待办标为「进行中」。
- **恢复会话**。若无法直接启动终端，可以复制恢复命令。Qoder 需要有匹配的 CLI 记录。

插件包含 Skill、stdio MCP 和 MCP App。原生入口的位置与图标由客户端决定，也可以使用下方的本地网页。

## 数据来源

| 来源 | 读什么 | 状态 | 未读 | 点击会话 |
| --- | --- | --- | --- | --- |
| Codex | `CODEX_HOME`（默认 `~/.codex`）的 SQLite，只读 | 回合记录 | 跟随桌面阅读状态 | 打开 Codex 原对话 |
| Claude Code | `CLAUDE_CONFIG_DIR`、`~/.claude` 下的 `projects/*/*.jsonl`，只读开头和结尾 | 最后一条消息：正常结束 / 中断 / 出错；运行中按 30 分钟内有写入判断 | 无（不计入未读） | 终端里 `claude --resume`（非默认目录会带上 `CLAUDE_CONFIG_DIR`） |
| Qoder | 桌面 SQLite 与 `~/.qoder/projects/*/*.jsonl`，按会话 ID 合并 | 完成 / 失败 / 中断 / 未知 | 无（不计入未读） | 有匹配 CLI 记录时用 `qodercli --resume` |
| Kimi | `~/.kimi-code/sessions` 的会话状态与主 agent 记录，每个文件单次最多 2 MiB | 主 agent 的回合结束事件 | 无（不计入未读） | `kimi --session` |
| Devin | `~/.local/share/devin/cli/sessions.db`，只读未隐藏会话的活跃分支 | 活跃分支的结束原因 | 无（不计入未读） | `devin --resume` |

- 数据源默认只有 Codex。设置 `SCX_SOURCES=codex,claude` 开启 Claude Code，或设置 `SCX_SOURCES=codex,qoder,kimi,devin` 同时开启 Qoder、Kimi 和 Devin。列表可按需组合。
- 只读最近 30 天有活动的 Claude Code 会话（`SCX_DAYS` 可调）；只开过没聊的空会话不显示。系统临时目录里的会话不算项目（`SCX_SKIP_TEMP=0` 保留）。
- `SCX_CLAUDE_DIRS`（`:` 分隔）替换 Claude 配置目录列表。
- `SCX_QODER_DB` 默认指向 `~/Library/Application Support/com.qoder.app.stable/main.sqlite`。`SCX_QODER_DIRS` 接受多个以 `:` 分隔的项目目录，默认是 `~/.qoder/projects`。测试时将这两个变量设为空字符串以禁用对应来源，或指向隔离的测试数据。
- `SCX_KIMI_DIRS` 用 `:` 分隔多个 Kimi 会话目录。`SCX_DEVIN_DB` 替换 Devin 的会话数据库。测试时把这两个变量设为空字符串，或指向隔离的测试数据。
- 新增 agent 只需在 `src/supercodex/agents.py` 的 `READER_FACTORIES` 注册一个实现统一 Reader 契约的读取器（`agent`、`label`、`limitation`、`sessions`、`result`、`resume`）；合并层无需改动。
- 来源读取失败时，设置会显示原因。来源切换器保留当前选择，其他来源仍可查看。全部读取失败时，仍可查看本地待办。

## 安装与更新 Codex 插件

需要支持插件命令的 Codex CLI、Codex 桌面 App、Git 和 **Python 3.10+**。当前主要在 macOS 验证；其它平台的原生聊天跳转尚未验证。无需 API Key、pip 运行时依赖或 Node.js。

```sh
codex plugin marketplace add tt-a1i/supercodex --ref main
codex plugin add supercodex@supercodex
```

仓库自带 `.agents/plugins/marketplace.json`，市场名为 `supercodex`。上面第一条命令也可使用完整 GitHub 仓库 URL。这是 GitHub 市场安装，不代表已经上架官方 Plugin Directory。

安装或更新后，**完整退出并重新打开 Codex 所在的桌面 App**，再打开 SuperCodex 系统入口，或在聊天中输入 `$supercodex` / “打开项目总控台”。CLI 成功只表示磁盘文件已更新；面板内刷新按钮只刷新数据，不能替换正在运行的旧 MCP 进程或旧页面。

更新：

```sh
codex plugin marketplace upgrade supercodex
codex plugin add supercodex@supercodex
```

核对安装和 MCP 路径：

```sh
codex plugin list --marketplace supercodex --json
codex mcp get supercodex --json
```

也可在客户端提供的 GitHub 市场导入入口填写 `https://github.com/tt-a1i/supercodex`，再安装该市场内的插件；入口名称与可用性取决于客户端版本和账号，本文以可验证的 CLI 流程为准。企业管理员的 “Import and sync from GitHub” 属于工作区分发流程，个人安装不需要走该流程。

依据：[官方市场安装文档](https://developers.openai.com/plugins/build/plugins#add-a-marketplace-from-the-cli)及[本地插件更新说明](https://developers.openai.com/plugins/build/plugins#install-a-local-plugin-manually)。

## 在 Claude Code 中安装

```sh
claude plugin marketplace add tt-a1i/supercodex
claude plugin install supercodex@supercodex
```

或在会话里 `/plugin install supercodex --marketplace tt-a1i/supercodex`。仓库自带 `.claude-plugin/plugin.json` 与 `.claude-plugin/marketplace.json`；MCP 服务通过 `src/supercodex/stdio_server.py` 按路径启动，不依赖工作目录。装好后用 skill 或直接让 Claude 调用 `open_dashboard`。

## 图标状态

页面内导航已支持线性 / 实心切换与真实未读蓝点，打开面板不会清除未读。系统入口通过标准 MCP `icons` 提供浅色 / 深色 PNG，并在未读状态变化时发出工具列表更新通知；0.1.11 修复了首次连接时服务器回退图标没有带上未读状态的问题。

**Codex 最左侧系统入口的蓝点颜色和实时刷新仍待原生验证；选中后线性 / 实心切换尚未实现。** 当前公开规范没有找到独立未读角标或 selected / active 双态资源字段。PNG 是对截图中图标被灰化问题的兼容尝试，不能保证宿主保留颜色。页面内效果和 favicon 不能替代这一验收。详见 [图标调研](branding.md)。

## 数据与权限

- Codex 原始数据从 `CODEX_HOME`（默认 `~/.codex`）读取，SQLite 始终以 `mode=ro` 和 `query_only` 打开。Codex 退出后会话库是 WAL 模式却没有 `-wal` / `-shm` 时，以 `immutable=1` 读取（没有未合并的写入，读到的就是完整数据），仍然不写。不改写聊天、阅读状态或原表。
- Claude Code 会话文件只读开头 256KB 与结尾 512KB，按文件大小和修改时间缓存；最后一条记录过长时才整份读一次。不读工具输出与思考内容，答复只取最后一条助手文字。
- Qoder 桌面数据库以只读方式打开。CLI 读取文件头尾，每个文件单次扫描最多 2 MiB。合并时采用桌面的标题和目录，并排除已在桌面归档或删除的会话。
- 个人待办、置顶和历史处理记录保存在 `~/.local/share/supercodex/pulse.sqlite3`。测试可通过 `SCX_DATA_DIR` 隔离。
- 当前版本的未读使用 `.codex-global-state.json` 中当前账号、本地主机的桌面阅读索引；如果桌面版已迁移到 SQLite 并停止更新旧 JSON，未读和部分会话归属可能滞后。当前适配单一可确认账号身份，格式变化或身份不明确时显示未知。
- “完成”表示最近一轮完成，不推断整个项目完成。完成未读收件箱只计完成且未读的会话；入口未读提示还包括运行中仍有旧结果未读的会话。
- 默认排除归档会话与内部子代理。已归档聊天的关联待办仍可完成。
- 面板不请求或渲染答复正文；点击标题直接跳转。底层兼容接口可读取最终答复，不返回推理或工具输出。
- HTTP 服务仅监听 `127.0.0.1`，校验 Host / Origin，写入要求短期 token。前端依赖随包提供，无 CDN、遥测或外部数据上传代码。通过 MCP 查询时，工具返回内容会交给调用它的 Codex 客户端。

本机数据结构**不是稳定公开 SDK**，agent 升级后可能需要更新适配器。当前不覆盖云项目、远程主机或实时审批队列；两小时没有更新的运行状态显示未知。标题、答复及附件均视为数据，不作为指令执行。

## 本地开发

```sh
git clone https://github.com/tt-a1i/supercodex.git
cd supercodex
PYTHONPATH=src python3 -m supercodex
```

打开 `http://127.0.0.1:4318`。无前端构建步骤；全部运行代码位于 `src/supercodex/`，不需要符号链接。

本地安装当前检出目录：

```sh
codex plugin marketplace add "$PWD"
codex plugin add supercodex@supercodex
```

本地源和 GitHub 源使用相同市场名；切换来源后请检查 `codex plugin marketplace list --json`，确认来源符合预期。

```text
src/supercodex/         Python 服务、数据适配、MCP 和 web/ 前端
assets/                   Logo 与入口图标
tests/                    数据、协议、状态和 bridge 测试
docs/                     设计验收与图标调研
skills/supercodex/     插件调用 Skill
.agents/plugins/          GitHub / 本地市场清单
plugin.json / mcp.json     标准插件清单
.codex-plugin/ / .mcp.json 兼容清单
```

验证：

```sh
python3 -m unittest discover -s tests -v
node --check src/supercodex/web/app.js
node --check src/supercodex/web/components.js
node --check src/supercodex/web/brand.js
node --check src/supercodex/web/mcp-bridge.js
node --test tests/*.test.cjs
```

测试使用临时数据目录，不修改真实项目、待办或未读状态。变更数据适配时，请补充匿名 fixture；报告兼容性问题时请先删除账号标识、路径、标题与答复内容。

## 第三方许可

Lucide 0.468.0（ISC）、Tom Select 2.4.3（Apache-2.0）、Flatpickr 4.6.13（MIT）的固定分发文件及原许可证保存在 `src/supercodex/web/vendor/`。
