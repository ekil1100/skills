## 安装全部 Skills

```shell
npx skills add ekil1100/skills -g
```

---

**pi-extension-maintenance** - 检查当前 Pi 扩展的代码，适配最新稳定版 Pi，更新依赖并验证扩展加载和行为。

```shell
npx skills add https://github.com/ekil1100/skills --skill pi-extension-maintenance -y -g
```

例如：“维护当前 Pi 插件，适配最新版 Pi，更新依赖并跑测试。”

**pi-extension-release** - 通过 GitHub Actions 发布 Pi 扩展到 npm。自动补齐缺失的发布流程，首次发布时给出手动发布命令和 OIDC 配置步骤。

```shell
npx skills add https://github.com/ekil1100/skills --skill pi-extension-release -y -g
```

例如：“release” 或 “帮这个 Pi 扩展配置首次 npm 发布。”

**vite-plus** - 使用 Vite+ 创建应用或库、迁移现有项目、升级已有 Vite+，保留测试与构建行为，并在验证后逐项清理兼容配置。归属 `like` 插件。

```shell
npx skills add https://github.com/ekil1100/skills --skill vite-plus -y -g
```

例如：“将这个项目迁移到 Vite+，保留现有测试和构建行为。”

**wiki-save** - 用 Obsidian CLI 保存讨论结论、总结与决策，遵循目标知识库规范，完成查重、定向写入和回读验证。

```shell
npx skills add https://github.com/ekil1100/skills --skill wiki-save -y -g
```

例如：“把刚才的结论保存到 Wiki；有相关页面就补充，保留依据和未解决问题。”

**loop-review-fix** - review changes and fix it until no issue report.

```shell
npx skills add https://github.com/ekil1100/skills --skill loop-review-fix -y -g
```

**commit-push** - create semantic commit messages, commit selected changes, and push the current branch.

```shell
npx skills add https://github.com/ekil1100/skills --skill commit-push -y -g
```

**html-plan** - render an existing plan file into a self-contained HTML view, preserving the source file's structure instead of forcing fixed sections.

```shell
npx skills add https://github.com/ekil1100/skills --skill html-plan -y -g
```

**squash-pr** - squash the current branch into one Conventional Commit and generate PR-form "修改原因/修改描述" text from an issue link.

```shell
npx skills add https://github.com/ekil1100/skills --skill squash-pr -y -g
```

**oh-pr** - end-to-end OpenHarmony / GitCode PR workflow: squash local changes, create a new issue, then open a PR via the `oh-gc` CLI. Depends on `squash-pr`.

```shell
npx skills add https://github.com/ekil1100/skills --skill oh-pr -y -g
```

**d8-binary** - download, install, or update the prebuilt V8 `d8` developer shell from the official public GCS bucket.

```shell
npx skills add https://github.com/ekil1100/skills --skill d8-binary -y -g
```

**ark-cli** - 使用 `ark` CLI 配置环境、构建 ETS Runtime、运行 JS/TS 和 PGO/AOT/JIT 流水线，包含调试、日志及安全清理指引。

```shell
npx skills add https://github.com/ekil1100/skills --skill ark-cli -y -g
```

**ets-runtime** - 独立覆盖 ETS Runtime 开发、调试和检视，包括通用运行时、汇编解释器、C++ 解释器及 ArkSteed JIT 内部开发。内置 ArkSteed 开发参考、功能与性能测试指南及运行记录脚本。旧 AOT/JIT 已废弃，仅作按需历史参考。

```shell
npx skills add https://github.com/ekil1100/skills --skill ets-runtime -y -g
```

例如：“修复属性读取在 C++ 解释器与汇编解释器中的差异，并核对 ArkSteed 调用方。”

**ets-runtime-remote-build** - 在 SSH 主机 `work` 切到同名分支、应用 Git 补丁并执行构建或测试。进程退出时自动释放锁，支持 ARM64/QEMU 环境检查。

```shell
npx skills add https://github.com/ekil1100/skills --skill ets-runtime-remote-build -y -g
```

**wiki-search** - search and read an Obsidian Wiki with source citations. Requires an available Obsidian CLI; all retrieval is read-only.

```shell
npx skills add https://github.com/ekil1100/skills --skill wiki-search -y -g
```
