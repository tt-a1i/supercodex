<p align="center">
  <img src="docs/images/supercodex.png" width="100%" alt="SuperCodex">
</p>

<p align="center">
  <strong>把分散在各个项目里的 AI 会话放在一起，随时回到上次停下的地方。</strong><br>
  A local dashboard for Codex and Claude Code. Track active sessions, review results, and pick up where you left off.
</p>

<p align="center">
  <a href="#快速安装">快速安装</a> ·
  <a href="docs/guide.md">使用指南</a> ·
  <a href="CHANGELOG.md">版本记录</a> ·
  <a href="LICENSE">MIT</a>
</p>

## 打开面板，接着做

- **看进度**　按项目查看哪些会话还在运行，哪些 Codex 回复等你看。
- **回到现场**　搜索项目或会话，点击标题回到原对话。
- **记下下一步**　点会话旁的加号，把待办、优先级和截止日期留在一起。

<details>
<summary>查看项目总览与关联待办截图</summary>

![项目总览，按项目查看会话状态](docs/images/project-overview.png)

![关联待办，设置优先级和截止日期](docs/images/linked-todos.png)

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

默认只读取 Codex，可按需[启用 Claude Code、Qoder、Kimi 和 Devin](docs/guide.md#数据来源)。插件只读访问会话，待办和置顶信息单独保存在本机。

## 下一步

我们想让你只用一段对话就能接着做多个项目。比如说「继续昨天的视频，顺便看看那个 PR」，由 SuperCodex 找到对应的会话、分派任务，再把结果带回来。这是我们正在探索的方向。

---

基于 [Project Pulse](https://github.com/saberc8/codex-project-pulse)（MIT）独立开发，与 OpenAI 无隶属关系。
