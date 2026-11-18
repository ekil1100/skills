---
name: oh-pr
description: 'End-to-end OpenHarmony / GitCode PR workflow: squash local changes into one Conventional Commit, create a new GitCode issue, then open a PR with the repo''s own PR template body via the `oh-gc` CLI. Use whenever the user wants to "提 PR / 提个 MR / merge request" on a GitCode (gitcode.com) or OpenHarmony repo, create a new issue and PR, squash commits for submission, or anything involving `oh-gc pr create` / `oh-gc issue create`. Trigger it even when the user just says "提 PR" or "新建分支并提 PR" without naming the tooling — this skill owns the full squash→issue→PR pipeline for these repos.'
---

# oh-pr

OpenHarmony / GitCode 仓库的端到端提 PR 流程：把本地改动 squash 成一个语义化提交，创建一个新 issue（拿到链接回填到提交 trailer），再用 `oh-gc` CLI 按**仓库自带的 PR 模板**创建 PR。

适用仓库：托管在 gitcode.com 的 OpenHarmony 仓库（`openharmony/<repo>`）及其个人 fork。前置 CLI：`oh-gc`（`@oh-gc/cli`）。依赖 `squash-pr` 的提交规范（标题 ≤49 字符、Conventional Commits、`Issue`/`Co-Authored-By: Agent`/`Signed-off-by` 尾部）。

## 为什么是这个顺序

issue 必须在 squash 提交**之前**创建，因为提交 trailer 里的 `Issue:` 行需要真实链接。所以流程是：**理解改动 → 建 issue → squash 提交（带 issue 链接）→ 推 fork → 建 PR（用仓库模板）**。如果你先 squash 再建 issue，提交里就少了 trailer，得 amend 一次，多一步且容易忘。

## 前置检查

1. `git status --short`：工作区有改动（或已在 feature 分支上有提交）。当前在 `master`/`main` 上时，本 skill 会新建分支。
2. 确定 **upstream remote** 与 **fork remote**：
   - 用 `git remote -v` 核对 URL，以用户指定的目标 remote、分支为准；目标可以是 `arksteed` 等开发仓库，不能仅因存在 `openharmony` remote 就改投其主干。分别记录 PR 目标与个人 fork（推送 + PR head 来源）。
   - 若只有一个 remote 且就是 upstream，需要先在 GitCode 网页 fork 一次；本 skill 不自动 fork。
3. **CLI 默认 remote 预检**：在仓库根目录执行：
   ```bash
   cli_remote="$(oh-gc repo get-remote)"
   git remote get-url "$cli_remote"
   ```
   - 若该 remote 不存在（常见为没有 `origin`），或指向与本次目标/来源无关的仓库，优先使用官方配置入口：
     ```bash
     oh-gc repo set-remote "<upstream-remote>"
     ```
     例如目标 remote 为 `arksteed` 时使用 `oh-gc repo set-remote arksteed`。设置后重复上述检查，确认名称和 URL 正确，再继续创建流程。
   - 配置写入仓库根目录的 `.gitcode/oh-gc-config.json`，不修改 Git remote 或分支 upstream。先检查并保留已有配置改动；此文件作为本地工具配置处理，不默认纳入 PR。
   - 已在 `oh-gc 0.8.3` 确认：即使提供 `--repo` 和完整 `--head`，创建命令仍会解析本地默认 remote；`--repo` 不能代替此预检。优先配置 CLI，而不是添加/改名 `origin`、改分支跟踪关系或新建临时仓库绕过。
4. `oh-gc auth status`：未登录则用 `scripts/gitcode_login.sh`（复用 `~/.git-credentials` 里的 GitCode PAT，通过 stdin 喂给 `oh-gc auth login`——它的 `--token` flag 不可靠，仍会提示输入）。
5. 定位并读取仓库自带的 PR 模板（OpenHarmony 仓库通常为 `.gitee/PULL_REQUEST_TEMPLATE*.md`）。严格以该模板生成 PR body；模板缺失，或无法确认三个可填写部分及自测试项标题的位置时，暂停 PR 描述生成并向用户确认模板，不自拟替代模板。

## 流程

### 1. 理解改动，草拟 issue 标题与正文

`git diff`（或 `git diff <merge-base>..HEAD` 若已有提交）通读全部变更。issue 正文要写清「期望行为/要加什么」，标题写一句目标。issue 是给社区看的动机说明，PR 描述是给 reviewer 看的变更清单，两者侧重不同、不要互相照抄。

### 2. 创建新 issue（套用 GitCode issue 模板）

**关键坑**：GitCode 网页端创建 issue 时会自动套用一个平台级 Bug 报告模板（仓库里没有 `.gitee/ISSUE_TEMPLATE` 文件），但 `oh-gc issue create --body` 传入纯文本**不会**自动套模板——必须手动把模板章节写进 `--body`。否则 issue 看起来像裸文本，与社区其他 issue 格式不一致，容易被退回。

先获取模板内容：`oh-gc issue list --repo <upstream-owner>/<repo> --state open --limit 1` 拿一个最近 issue 编号，再 `oh-gc issue view --repo <upstream-owner>/<repo> <编号>` 看它的 body——GitCode 平台模板的章节结构即从已有 issue 的正文里抄。OpenHarmony 仓库的 issue 模板通常包含以下章节（以实际 issue 为准）：

```
感谢对OpenHarmony社区的支持与关注，欢迎反馈缺陷。

### 发生了什么问题？
<描述当前问题/现状>
### 期望行为是什么？
<描述期望行为/要加什么>
### 如何复现该缺陷
<复现路径，代码审查类可写「查看 xx 文件 xx 函数」>
### 其他补充信息
<对应 PR 链接等补充>
### 版本或分支信息
- [x] master
- [ ] Release 7.0
- [ ] Beta 7.0
- [ ] Release 6.1
- [ ] Release 6.0
- [ ] Release 5.1.0
- [ ] Release 5.0.3
- [ ] Release 4.1
- [ ] Other
```

把填好的 body 写到临时文件再创建 issue（body 较长时用文件避免 shell 转义问题）：

```bash
oh-gc issue create \
  --repo <upstream-owner>/<repo> \
  --title "<issue 标题，中文>" \
  --body "$(cat /tmp/issue-body.md)"
```

成功输出形如 `Created issue #13501`。记下 issue 编号与 URL（`https://gitcode.com/<upstream-owner>/<repo>/issues/<编号>`）。若 issue 已存在则跳过这一步，直接用已有链接。

若建好后发现 body 没套模板（忘了看已有 issue），用 `oh-gc issue update <编号> --repo <upstream-owner>/<repo> --body "$(cat /tmp/issue-body.md)"` 覆盖更新。

### 3. squash 提交（遵循 squash-pr 规范）

1. 当前在 `master`/`main`：`git checkout -b <分支名>`（分支名用 `docs/`、`fix/`、`perf/` 等前缀 + 简短主题，与仓库已有分支风格一致）。
2. `git add` 相关文件。
3. 单次提交，信息格式（详见 `squash-pr` skill）：
   - 标题 `type(scope): summary`，英文，**≤49 字符**（用 `git log -1 --format='%s' | awk '{print length}'` 自查）。
   - 正文英文：一段概述 + 列表补充次要变更。
   - 尾部三行，顺序固定，`<issue链接>` 替换为第 2 步的真实 URL；`Co-Authored-By: Agent` 是字面值照写、不补邮箱；`Signed-off-by` 取 `git config user.name`/`user.email`：
     ```
     Issue: <issue链接>
     Co-Authored-By: Agent
     Signed-off-by: <user.name> <user.email>
     ```
   - 仓库 commit-msg 钩子若自动追加 `Change-Id` 或 AI 标注行，保留即可。
4. 多提交需 squash 时按 `squash-pr` 的 `git reset --soft <merge-base>` + 备份分支流程，但本 skill 触发时通常改动一次成型，可直接单提交。

### 4. 推送到 fork

```bash
git push <fork-remote> <分支名>
```

upstream 通常受保护不能直接推；推到个人 fork。push 成功后远端会回显一个 merge request 创建链接，**不要用它**——那是 fork 内部 MR，我们要的是 upstream 上的跨 fork PR。

### 5. 用仓库 PR 模板填充 body 并创建 PR

先读取 `.gitee/PULL_REQUEST_TEMPLATE.zh-CN.md`（或仓库实际模板文件），以模板原文为基础，仅填写以下三个部分，保留模板的标题和结构：

| 可填写部分 | 允许生成的内容 |
|---|---|
| 关联的 Issue | 关联 issue 的真实链接 |
| 修改原因 | 变更动机、待解决的问题与目标 |
| 修改描述 | 代码改动及其行为说明；可补充与本次改动直接相关的性能数据 |

**从「自测试项（测试结果截图，直接贴到每一个测试项底下）」标题开始到模板末尾，逐字保留模板原文。** 保留范围包含该标题及其后的所有章节、选项、勾选状态、示例、说明、图片链接、空行和格式，遇到后续同级或更高级标题也不结束。其他位于三个可填写部分之外的模板内容同样原样保留。无论改动类型和实际验证结果如何，都不填写自测试项、L0 用例、变更行数自检等字段，不修改选项状态，也不在模板末尾追加内容。

生成内容仅包含关联链接、变更动机、代码改动说明，以及可选的性能数据。性能数据仅放在“修改描述”下，展示基准名称、改动前后数值、单位或变化比例即可，无需附上测量依据、版本、配置或测量过程。使用已有或用户提供的数据，如实展示，不编造数据或将未验证事项表述为已通过。无需为填写 PR 自动启动性能测试。

性能数据是执行结果的唯一描述例外，仅允许上述数据及解释其含义所需的信息；性能测试命令、日志、本地路径和运行记录仍仅在对话交付摘要中报告。除此之外，以下信息只在对话交付摘要中报告，不新增到 PR body 的任何部分（包括上述三个部分）：

- 构建、测试或静态检查命令及结果；
- 当前版本或历史版本的验证说明；
- 日志、构建记录、session ID 或本地路径；
- AI 辅助代码声明、门禁触发命令及状态；
- 未验证项、Review 提醒或额外“补充说明”。

模板原文已有的上述文字或示例仍按保留规则原样保留，不视为本次生成的说明。保留模板中的勾选状态也不构成验证已通过的证据。

这些规则仅约束 PR 描述，不改变提交消息规范、实际验证要求或门禁触发流程。按原有要求执行相关流程，在对话交付摘要中如实报告结果与限制；未验证事项始终标为未验证。

把填好的 body 写到临时文件。创建前逐字核对自测试项标题至文末与模板一致，确认其余差异仅限三个可填写部分，且新增内容符合上表及排除规则，再创建 PR：

```bash
oh-gc pr create \
  --repo <upstream-owner>/<repo> \
  --base master \
  --head "<fork-owner>:<分支名>" \
  --title "<与 commit 标题一致>" \
  --body "$(cat /tmp/pr-body.md)" \
  --close-related-issue
```

**关键坑**：fork PR 显式使用 `--head "<fork-owner>:<分支名>"`（如 `ekil:docs/agents-checklist`），即使已经配置 CLI 默认 remote 也保留此前缀。裸分支名可能触发依赖 `origin` 的 fork 推断，或被 API 当作 upstream 仓内分支而报 `403 Forbidden`。

`--base` 默认 `main`，OpenHarmony 多数仓库主干是 `master`，需显式传 `--base master`。`--close-related-issue` 让 PR 合并时自动关闭关联 issue。

### 6. 校验

```bash
oh-gc pr view --repo <upstream-owner>/<repo> <PR编号>
```

确认 State=open、Head/base 正确、关联 issue 出现，并按第 5 步核对返回的 body：使用仓库模板，仅三个部分含有填写内容，自测试项标题至文末与模板原文一致，新增内容除“修改描述”下符合规则的性能数据外，没有执行记录或限制说明。

需要修正 PR body 时，先读取当前 body，再按第 5 步从仓库模板重新生成并核对；保留区域的唯一基准是模板原文，而非已有 PR 的改写内容。获得该 PR 的更新授权后，使用 `oh-gc pr update <编号> --repo <upstream-owner>/<repo> --body "$(cat /tmp/pr-body.md)"` 更新，再读取核对。仅修改 skill 的任务不构成更新现有 PR 的授权。

## 常见修正

- **Issue 没套模板**：`oh-gc issue create --body` 不会自动套 GitCode 平台 issue 模板，必须手动把模板章节写进 body。先 `oh-gc issue view` 一个最近 issue 抄模板结构，再填章节。建好后发现没套模板的，用 `oh-gc issue update --body` 覆盖。
- **PR 描述不符合模板规则**：统一按第 5 步生成和核对；模板缺失时先确认模板。已有 PR 的修正按第 6 步执行，不沿用旧 body 中对保留区域的修改。
- **`Remote "origin" not found`**：先执行前置检查第 3 项，使用 `repo set-remote` 修正 CLI 默认 remote，再判断是否需要重试。
- **怀疑需要升级 CLI**：先用 `oh-gc --version` 和 `npm view @oh-gc/cli version` 查询实际版本；有新版不等于已修复，确认相关修复并获得升级授权后再更新。
- **创建失败或响应缺少链接/分支字段**：重试前用 `oh-gc pr list --repo <目标仓库> --author <当前用户>` 按来源/目标分支查重，再用 `pr view` 确认。已存在的 PR 只校验或更新，不重复创建。
- **`--head` 裸分支名 → 403**：fork PR 改成 `fork-owner:branch`。
- **oh-gc `--token` 不生效**：stdin 喂 token（见 `scripts/gitcode_login.sh`）。
- **标题超长**：把专有类名换成通用说法，具体名留正文第一句。
- **提交 trailer 缺 Issue 行**：说明第 2 步建 issue 漏了或顺序错了；用 `git commit --amend` 补上 `<issue链接>`。

## 输出

完成后向用户回报：
- 新建的 issue 编号 + URL
- 分支名 + fork 推送位置
- PR 编号 + URL + mergeable 状态
- 实际执行的构建、测试、静态检查及门禁结果，以及未验证项、阻塞和其他限制；所需日志、记录、session ID 或本地路径仅在此摘要中提供。区分当前与历史证据，按事实报告，未验证事项不得表述为已通过。除第 5 步允许放入“修改描述”的性能数据外，这些信息不回填到 PR 描述。

不要在 skill 末尾重复贴 PR 全文——`oh-gc pr view` 已是事实来源，给链接即可。
