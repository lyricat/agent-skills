# Agent Skills

一组面向 Codex 的工程 Skill。每个 Skill 都是独立目录，核心说明位于各自的 `SKILL.md`。

## 可用 Skill

| Skill | 用途 |
| --- | --- |
| [`review-code`](review-code/SKILL.md) | 审查工作区、提交、分支、补丁或 PR 中的代码变更，识别具体缺陷、代码安全风险、兼容性问题和关键测试缺口。 |
| [`simplify-code`](simplify-code/SKILL.md) | 在保留行为、公开契约和安全边界的前提下，删除不必要的抽象、分支、状态、间接层、配置和依赖。 |
| [`factory`](factory/SKILL.md) | 用 `factory_board` 分支上 `.factory/` 目录中的 Markdown 文件管理功能和问题，由编码代理完成构建、审查和合并。 |
| [`ui-craft`](ui-craft/SKILL.md) | 打磨 Web 界面的细节：对齐设备像素的细线、平滑移动的选中高亮、渐隐的滚动边缘、菜单和对话框的进出动画、统一的控件高度、焦点环与性能。 |
| [`optimize-tests`](optimize-tests/SKILL.md) | 剖析、加速和精简缓慢的测试套件与检查脚本：消除空等与重复建库、并行化检查管线、拆分串行长尾测试，并在保护核心契约的前提下裁剪低价值测试。 |
| [`pwn-watch`](pwn-watch/SKILL.md) | 静态解析本地或远程仓库的 Go、Rust、npm/pnpm 依赖与声明运行时版本，对照 `pwn.watch` 检查活跃与历史漏洞及供应链投毒事件。 |

### `review-code`

- 只报告能够由代码、测试或权威资料验证的问题。
- 每条 finding 必须给出具体的触发条件和错误结果示例。
- 安全审查只覆盖变更涉及的代码和构建逻辑，不检查 DNS 等外部基础设施。
- 依赖变更只检查具体的构建、API 和运行时兼容性回归；不做供应链安全审计、依赖漏洞扫描或安全公告查询。
- 默认只审查，不修改文件、提交代码、推送分支或发布评论。

安全检查细则见 [`security-review.md`](review-code/references/security-review.md)。

### `simplify-code`

- 先确定必须保留的行为、接口、数据和安全属性。
- 删除没有实际职责的薄包装、单实现抽象、重复状态、重复规则和无依据的扩展点。
- 不以减少行数为目标，也不把复杂性转移到更隐蔽的表达式或更宽泛的抽象中。
- 修改正式代码逻辑前，先用测试固定现有行为；修改后运行相关检查。

### `factory`

- 每个条目是一个 Markdown 文件，所在的目录就是它的进度：`new/` → `review/` → `ready/` → `done/`。
- 条目的标题和正文必须用英文或日文撰写，不允许使用其他语言；factory 写入的章节、提交说明、通知和评论也只使用英文或日文（日文条目用日文，其余统一用英文，不会仅因语言将已有条目退回 `backlog/`）。
- build 构建 `new/` 中的一个条目并移入 `review/`；review 审查 `review/` 中的一个条目，没有 P0 或 P1 问题时移入 `ready/`，有问题且轮次低于 `max_rounds` 时退回 `new/`，由下一次 build 继续修复，达到上限后留在 `review/` 等所有者决定。
- ship 在所有者确认后，或由定时任务（`ITEMS: auto`）自动处理 `ready/` 中审查仍然有效的条目：依次执行 `ship` 中的动作，默认是合并进目标分支、打新标签、推送目标分支，然后移入 `done/`。自动 ship 中合并冲突或测试失败的条目退回 `review/`。定时任务示例见 [`ship-cron.md`](factory/references/ship-cron.md)。
- 对代理说 “factory clean”，它会列出 factory 在本机留下、可以删除的内容（临时目录和零散文件、已完成条目的 worktree 和已合并的本地分支、`/tmp` 中的残留、旧布局留下的目录）及其大小，经你确认后才删除。无法确认属于 factory 的 `/tmp` 文件和共享缓存不会列出。
- 运行目录默认在 `~/.factory`。在任务中设置 `ROOT`（如 `/opt/factory`）可让本机所有用户共用同一套运行目录，一个用户的锁也会挡住其他用户对同一仓库的同类运行；需要一个共享的用户组，设置方法见 skill 中的 Shared root。
- 在 Mister Morph 中可以把 `factory` 目录作为插件安装（`mistermorph plugins install ./factory`）：Console 侧边栏（及移动端 Plugins 入口）与对话侧栏都会提供基于 `morph/ui` 与 `nsh/base` 的原生 TSX 看板工作台（`canvas/Page.tsx`，`type: "native"`，`surface: "both"`，无需 WebView，自动跟随 Console 主题、浅色/深色外观与字号缩放，并在对话侧栏打开时自动定位当前会话绑定的 Git 仓库），显示每个仓库的看板、按月分组的 `done/` 归档页与条目讨论；支持在页面内直接添加/移除关注仓库（`OWNER/REPO`，对话侧栏未收录当前工作区仓库时可一键添加），勾选 `backlog/` 条目（或在详情抽屉内）直接移入 `new/` 或 `stop/`；可在插件配置中分别为 `build`、`review`、`ship` 设置默认 `coder`（留空即不指定），也可在看板各阶段动作旁查看和切换当前 `coder`，点击 build、review、ship（勾选 `ready/` 条目）和 clean 时会将当前 `coder` 作为动作参数展示并在各自独立的新对话中启动运行（运行中渲染原生 `BorderBeam` 动效，并可在看板上直接一键停止对应会话），同时在条目卡片上实时显示关联会话的状态、等待审批/提问摘要与开销（点击可跳到对应会话，会话结束后自动刷新看板）；另提供 `build`、`review`、`ship` 定时任务模板（`mistermorph plugins jobs`）。页面状态由 [`canvas.py`](factory/scripts/canvas.py) 写入。
- 目标分支由 `.factory/factory.toml` 中的 `base` 决定，默认是 `master`。构建从这个分支开始，ship 也合并进这个分支。

要让完成的条目合并进 `develop` 而不是 `master`，在该仓库看板的 `factory.toml` 中设置：

```toml
base = "develop"
```

`base` 对整个仓库生效，不能为单个条目另行指定。修复轮次、ship 动作和看板形式也在这里设置：

```toml
max_rounds = 3                       # 默认 1：每次 P0/P1 审查都等所有者决定
ship = ["merge", "tag", "push"]      # 默认值；去掉 tag 不打标签，去掉 push 只检查不推送；加上 clean 删除已合并的 factory/ 分支
board = "web"                        # 默认值；web 由 board-pages.yml 发布到 GitHub Pages，text 由 factory 写入 .factory/board.txt，off 都不生成
```

新标签在最高的 `vX.Y.Z` 标签上把补丁号加一，没有时从 `v0.1.0` 开始。全部配置项见 [`factory.toml`](factory/references/factory.toml)。

配套只读 CLI / TUI 管理工具位于 [`factory-cli`](factory-cli/README.md)（基于 Go + Bubble Tea），可在不切换工作区的前提下自动发现 `factory_board` 分支、查看各阶段任务与详情并后台自动刷新。

### `optimize-tests`

- 先量化测量各阶段与单包/单文件的真实耗时与 CPU 饱和度（区分等待受限、串行长尾与多核跑满），不凭猜测改动。
- 第一档（零覆盖损失提速）：注入短超时替代生产级超时等待、测试默认开启 `reducedMotion` 与虚拟时钟、用模板库克隆（`CREATE DATABASE ... TEMPLATE`）替代重复执行迁移、并发运行相互独立的静态检查/类型检查/测试/构建，并把耗时的发布压缩（如 Brotli 打包）拆到 `--package` 或发布脚本。
- 第二档（按契约价值瘦身）：识别纯像素坐标/颜色断言、迁移期冷启动路由遍历、重复慢竞态用例等高成本低收益测试，给出耗时收益并在确认后裁剪；绝不删减权限、会话与租户隔离、资金与状态机锁等核心契约测试。

常见技术栈（Go / PostgreSQL、前端与 NSH、Python / Node 校验脚本）的剖析命令与避坑指南见 [`stack-playbooks.md`](optimize-tests/references/stack-playbooks.md)。

### `pwn-watch`

- 支持本地目录及远程 Git 仓库（GitHub URL、`tree/<branch>` 链接或 `owner/repo[@ref]`，仅稀疏拉取依赖清单与 lockfile 并自动清理临时目录）。
- 静态解析 Go（`go.mod` / `go.work` / `go.sum`，处理 `replace` 与 `/vN` 主版本模块路径）、Rust（`Cargo.lock` / `Cargo.toml` / `rust-toolchain*`）及 npm/pnpm 系列（`pnpm-lock.yaml` v5–v9、`package-lock.json`、`npm-shrinkwrap.json`、`package.json`、`.nvmrc` 等）的直接依赖、传递依赖与声明的 Go / Rust / Node.js / pnpm 版本，不执行任何包管理器安装钩子。
- 对照 `https://pwn.watch/incidents.json` 与 `/i/{slug}.json` 同时检查 `live` 与 `closed` 状态的 `patch` 和 `supply-chain` 事件，并结合仓库代码核实触发条件与可达性。
- 默认只读输出按风险排序的审计与修复建议报告，不修改项目文件。

接口字段与各生态解析细则见 [`ecosystems-and-api.md`](pwn-watch/references/ecosystems-and-api.md)。

## 安装

Codex 可以从 `~/.codex/skills` 加载个人 Skill。在本仓库根目录执行：

```bash
mkdir -p ~/.codex/skills
cp -R review-code simplify-code optimize-tests pwn-watch ~/.codex/skills/
```

只需要其中一个 Skill 时，仅复制对应目录。

## 使用

Codex 可以根据 Skill 的描述自动选择，也可以在提示词中显式调用：

```text
$review-code 审查当前工作区相对 master 的变更。

$simplify-code 在不改变行为的前提下简化 src/example.go。

$pwn-watch 检查当前仓库（或 owner/repo）的依赖有没有命中 pwn.watch 上的安全问题。
```

更多格式与工作方式见 [Codex Skills 官方文档](https://developers.openai.com/plugins/concepts/skills)。
