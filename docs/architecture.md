# 架构与接口边界

## 当前实现

仓库根目录是插件根目录。Python 后端只依赖标准库，前端使用原生 JavaScript 和 CSS，无需构建。

| 入口 | 职责 |
| --- | --- |
| [data.py](../src/supercodex/data.py) | `CodexReader` 读取本机项目、会话与阅读状态，`Store` 单独保存个人数据 |
| [agents.py](../src/supercodex/agents.py) | `MultiReader` 合并已启用的来源，按项目归组并隔离读取错误 |
| [server.py](../src/supercodex/server.py) | `Service` 缓存快照、合并待办与置顶，处理打开会话等操作，提供本地 HTTP 接口 |
| [mcp_server.py](../src/supercodex/mcp_server.py) · [ui_resource.py](../src/supercodex/ui_resource.py) | 通过 stdio 提供 MCP 工具，打包带版本号的面板资源 |
| [web/](../src/supercodex/web/) · [Skill](../skills/supercodex/SKILL.md) | 面板通过宿主桥接或本地 HTTP 访问服务，Skill 指导宿主调用工具 |

从仓库根目录运行 `PYTHONPATH=src python3 -m supercodex`，默认访问 `http://127.0.0.1:4318`。从 `src/` 运行 `python3 -m supercodex.mcp_server` 可启动 stdio 服务。本地市场入口为 [marketplace.json](../.agents/plugins/marketplace.json)，插件来源为仓库根目录。安装与数据源配置见[使用指南](guide.md)。

### 读取会话

- 默认只读 Codex。新来源在 `READER_FACTORIES` 注册，提供 `agent`、`label`、`limitation`、`sessions(now)`、`result(id)`、`resume(id)` 和独立的会话 ID 前缀。保持合并逻辑通用。单一来源失效时保留其他来源，全部失效时仍能访问本地待办。
- Codex、Qoder、Devin 的 SQLite 用 `mode=ro` 和 `query_only`。仅在缺少旁路文件且确认没有待合并的 WAL 数据时用 `immutable=1`。有 WAL 数据却缺共享内存文件时报告不可用。
- Claude Code、Qoder、Kimi 优先读文件头尾。Kimi 单文件每次读取最多 2 MiB。只取所需数据，避免传递工具输出和推理内容。
- 只有 Codex 计入未读。账号、主机或格式无法确认时显示未知，禁止用历史 receipt 猜测。待办、置顶及处理记录保存在 `~/.local/share/supercodex/`。处理确认与桌面已读分别记录。
- 生成恢复命令前校验会话 ID 并转义目录参数。Qoder 只有匹配 CLI 记录时才生成命令。打开对话、复制命令和预填输入都不能证明任务已经开始。

## 调度设计（待验证）

先用最小的 Codex 实验验证[产品场景](vision.md)。下表描述职责划分，不要求预先创建服务、类或统一基类。

| 对象 | 应保留的信息 |
| --- | --- |
| 任务 | 用户目标、授权范围、验收条件、关联会话与结果 |
| 会话 | 来源、项目、原生会话 ID 和必要的上下文引用 |
| 一次执行 | 任务与目标会话、执行引擎、轮次标识和实际状态 |
| 事件 | 对应执行、事件标识、状态变化和可核验的证据 |

**查询与控制分开。** 读取器继续只读。执行适配器按宿主能力分别验证新建、续接、追加指令、中断和结果接收。先验证插件实际能调用的接口，不把开发环境里的工具当作插件权限。缺少能力时明确说明，并提供打开原会话或复制命令等可用操作。

**调度与展示分开。** 任务可以关联多个会话，同一会话也可能被多次复用。追加和中断前核对目标与轮次，避免旧操作影响新任务。断线后先核对执行状态，对重复事件去重，避免盲目重发。列表与图谱读取同一份状态，用户可以追溯来源并接管。

**验证时分层记录。** 分别确认指令已送达、目标已执行、结果已返回、用户目标已满足。面板收到事件与主对话收到回复需要分别验证。记录宿主版本、权限、验证步骤和失败时的行为。
