<p align="center">
  <img src="assets/supercodex.png" width="100%" alt="SuperCodex">
</p>

<p align="center">
  <strong>把分散在各个项目里的 AI 会话放在一起，随时回到上次停下的地方。</strong><br>
  A local dashboard for Codex and Claude Code. Track active sessions, review results, and pick up where you left off.
</p>

<p align="center">
  <a href="#快速安装">快速安装</a> ·
  <a href="#使用与配置">使用与配置</a> ·
  <a href="CHANGELOG.md">版本记录</a> ·
  <a href="LICENSE">MIT</a>
</p>

## 打开面板，接着做

- **看进度**　按项目查看哪些会话还在运行，哪些 Codex 回复等你看。
- **回到现场**　搜索项目或会话，点击标题回到原对话。
- **记下下一步**　点会话旁的加号，把待办、优先级和截止日期留在一起。

<details>
<summary>查看项目总览与关联待办截图</summary>

![项目总览，按项目查看会话状态](assets/project-overview.png)

![关联待办，设置优先级和截止日期](assets/linked-todos.png)

</details>

## 快速安装

需要 Git、Python 3.10+ 和仓库访问权限。主要在 macOS 上验证。

**Codex**

```sh
codex plugin marketplace add tt-a1i/supercodex --ref main
codex plugin add supercodex@supercodex
```

完全退出并重新打开 Codex 桌面应用，在对话里输入 `$supercodex`。

<details>
<summary>在 Claude Code 中安装</summary>

```sh
claude plugin marketplace add tt-a1i/supercodex
claude plugin install supercodex@supercodex
```

安装后让 Claude 调用 `open_dashboard`。要同时显示 Claude Code 会话，请为插件进程设置 `SCX_SOURCES=codex,claude`。

</details>

## 使用与配置

默认只读本机 Codex 会话。待办和置顶单独保存在 `~/.local/share/supercodex/`。通过 MCP 查询时，调用工具的客户端会收到查询结果。

<details>
<summary>接入 Claude Code、Qoder、Kimi 和 Devin</summary>

为插件进程设置环境变量 `SCX_SOURCES=codex,claude,qoder,kimi,devin`，只保留需要的来源，重启插件后按来源筛选。只有 Codex 计入未读。

点击标题可回到 Codex 原对话，其他来源可在终端恢复。Qoder 需要匹配的 CLI 记录。若 Codex 桌面端已停止更新旧版 JSON，未读和部分会话归属可能滞后。

</details>

<details>
<summary>在 macOS 上从待办继续工作</summary>

在项目详情点「开始」。关联了 Codex 会话时，插件会打开原对话并复制指令，粘贴后发送即可。只关联项目时，插件会新建对话并预填指令。发送后，Codex 通过插件将待办标为进行中。

</details>

<details>
<summary>更新 Codex 插件或在本地预览</summary>

```sh
codex plugin marketplace upgrade supercodex
codex plugin add supercodex@supercodex
```

更新后完整重启桌面应用。也可以在仓库根目录运行 `PYTHONPATH=src python3 -m supercodex`，在浏览器打开 `http://127.0.0.1:4318`。

</details>

## 下一步

我们想让你只用一段对话就能接着做多个项目。比如说「继续昨天的视频，顺便看看那个 PR」，由 SuperCodex 找到对应的会话、分派任务，再把结果带回来。这是我们正在探索的方向。

---

基于 [Project Pulse](https://github.com/saberc8/codex-project-pulse)（MIT）独立开发，与 OpenAI 无隶属关系。 [第三方许可](src/supercodex/web/vendor/README.md)
