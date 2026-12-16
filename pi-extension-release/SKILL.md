---
name: pi-extension-release
description: 在 Pi 扩展仓库中执行 release、发版或发布到 npm。复用已有 GitHub Actions 发布流程，缺失时创建。首次发布时打印手动发布与 npm Trusted Publisher（OIDC）配置步骤。也适用于单独配置发布流程或排查发布失败。
---

# 发布 Pi 扩展

默认目标是当前扩展对应的 GitHub 仓库和公共 npm 注册表。用户只要求检查、配置或演练时，按指定范围执行，跳过真实发布。只要求发布时，直接完成必要的版本变更、验证、提交、推送、触发和验收。

## 确认目标

1. 读项目指引、`git status --short --branch`、暂存及未暂存差异、远端、最近标签和 `gh repo view --json nameWithOwner,defaultBranchRef`。确认待发提交和发布分支。保留无关改动。多包仓库按用户指定的扩展定位工作区，多个候选无法区分时询问。
2. 检查 `package.json`、锁文件、构建脚本和 `pi.extensions`。区分项目根目录、构建目录和实际打包目录。根清单为 `private` 时检查构建生成的清单。只发布明确面向公共 npm 的非私有产物。核对 `repository.url` 与 GitHub 仓库一致。
3. 读 `.github/workflows/*.yml`、`*.yaml` 及其调用的脚本和可复用工作流。按实际发布目标识别流程，普通测试 CI 不算。记录工作流文件名、触发条件、版本来源、输入、环境、包路径和认证方式。
4. 分开查询包及目标版本。使用项目指定的 npm 版本。先查 `npm view "$name" versions dist-tags repository --json --prefer-online --registry=https://registry.npmjs.org/`。只有包级 E404 且确认名称、可见性和新包意图后才走首发。已有包要确认归属。目标版本缺失属于正常发版。网络错误、权限错误或注册表延迟时先核实，避免误判。

## 选择流程

- **已有发布工作流**。沿用项目现有触发方式及版本规则。保留文件名和环境名，避免破坏 OIDC 绑定。若有多个流程，选与该包、渠道匹配的一个。
- **缺少发布工作流**。从 [发布模板](assets/publish-npm.yml) 创建 `.github/workflows/publish-npm.yml`，已有同名文件另选文件名。模板默认单包、npm 锁文件、Node 24、根目录打包和 `npm` 环境。按项目替换运行时、安装、测试、构建、工作目录和 `npm pack` 路径。无锁文件时调整安装命令，其他包管理器沿用其冻结安装。检查项目是否另有版本生成器或默认占位测试。保留真实检查。构建后核对压缩包中的名称、版本、入口和发布权限。用 `actionlint` 或等价检查验证工作流。先让工作流进入默认分支，遵循仓库保护规则。
- **首次发布**。无论是否已有工作流，准备并验证首版产物后，按 [手动首发与 OIDC](references/bootstrap.md) 打印完整操作步骤，交给用户手动发布。避开发版标签、自动发布分支及其他发布触发器。用户完成后核对 npm，结束本次首发。
- **已有包缺少可信发布配置**。若已知缺少绑定或新建了 OIDC 工作流且尚未绑定，只打印上述指引的 OIDC 部分。用户配置后继续同一目标版本。已有正常发布记录的流程直接使用。普通版本查询无法证明绑定状态。

## 准备产物

优先使用用户指定的版本和项目规则。首发保留清单版本。常规发布已有未发布的新版本时沿用。若当前稳定版已发布且有新改动，默认补丁升级，例如 `npm version patch --no-git-tag-version`，同步锁文件。预发布沿用项目预发布渠道，模板默认 `next`。显式目标已存在、同一提交正在发布或用户重试时，先核验原发布，避免额外升版或覆盖标签。

按 CI 执行项目检查及构建，使用实际目录执行 `npm pack <目录> --pack-destination <临时目录>`。检查文件清单、入口、相邻 worker、类型声明和许可证，排除本地配置与无关文件。将压缩包安装到临时消费项目，用目标 Pi 离线加载安装后的包，核对注册项和关键行为。优先复用项目的发布冒烟测试。检查 `git diff --check` 和实际暂存范围，按仓库规范提交本次变更。

## 触发和验收

1. 按选定工作流只触发一次。标签模式先确认远端标签空闲，再把发布提交和匹配的标签推到目标仓库。手动模式先核对远端分支 SHA，再按实际输入执行 `gh workflow run`。模板可用 `gh workflow run publish-npm.yml --ref "$branch" -f version="$version"`。已有发布触发器随推送启动时直接跟踪该运行。
2. 用 `gh run list --workflow "$workflow" --commit "$sha"` 结合事件和分支或标签确认运行，等待 GitHub 建立记录。执行 `gh run watch "$run_id" --exit-status`。失败时查看 `gh run view "$run_id" --log-failed`，先查 npm 是否已接收版本。OIDC 错误按配置指引核对。保留原标签，避免强推和重复发布。
3. 用 `npm view "$name@$version" version dist.shasum --prefer-online --registry=https://registry.npmjs.org/` 和 `npm view "$name" dist-tags --json --prefer-online --registry=https://registry.npmjs.org/` 核对版本和渠道。npm 处理和缓存可能持续数分钟，间隔重查。必要时直接查官方版本端点。查询仍失败时报告待确认状态及运行链接，保留原版本。
4. 从 npm 安装目标版本，复用产物检查。能获取 CI 压缩包摘要时与注册表核对。自动发布以发布步骤实际执行、运行成功、版本和渠道可查为准。报告包名、版本、提交、标签或分支、运行链接、npm 链接、验证结果与剩余改动。手动首发分别说明 npm 可见性和 OIDC 是否已经过真实发布验证。
