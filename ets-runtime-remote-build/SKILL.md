---
name: ets-runtime-remote-build
description: 构建或测试 OpenHarmony arkcompiler/ets_runtime 时使用，包括局部验证、x64 debug、单个 JS/TS 用例、原生 GTest 和 ARM64/QEMU。默认在 SSH 主机 work 执行。远端专用工作区已有暂存改动时仍直接运行 prepare。仅当用户明确指定本机执行时使用本地构建。只读分析或仅修改源码时跳过构建流程。
---

# ets_runtime 远程构建

根据用户请求和组件文档确定构建目标或测试用例。用户只指定 `x64 debug` 等构建配置时，在 `work` 上执行。即使远端专用工作区位于其他分支，或含已暂存、未暂存、未跟踪的源码改动，也直接运行 `prepare`。脚本负责清理源码并切到本地同名分支。核对补丁预览后执行 `apply`，再以 `run` 构建或测试。遇到错误时按远端会话记录排查，只有用户明确指定本机执行时才切换到本地。

以下命令中 `$runner` 是本技能 `scripts/remote_build.py` 的绝对路径，`$session` 是 `prepare` 输出的本地会话目录。

## 准备分支与补丁

两端需要 Git 和 Python 3.9+，本地需要 SSH，`work` 需要 Linux、`/proc` 和 Bash。运行 `ark` 命令时使用远端登录环境。本地仓库应处于命名分支。默认按各自家目录的相对路径映射到已有的 `ets_runtime` 仓库。使用其他工作区时，把相对于远端家目录的路径传给 `--remote-relative`。

```bash
python3 "$runner" prepare --repo "$(git rev-parse --show-toplevel)"
```

1. `prepare` 记录两端分支、提交和工作区状态。**远端目标是专用构建工作区。准备阶段会丢弃原有暂存、未暂存和未忽略的未跟踪源码改动。** 已忽略的产物和受保护的元数据由脚本保留。
2. 远端切到与本地同名的分支。已有分支以其 tip 作为补丁基线，本地需要能读取该提交。远端缺少同名分支时，在双方共有的提交上创建。分支经过 rebase 时，补丁可以包含新旧提交之间的源码差异，远端原分支指针保留。
3. 脚本在本地临时索引中生成 `source.patch` 和 `preview.txt`。补丁包括基线到本地工作区的最终内容、删除、未忽略的新文件、二进制文件、符号链接和 Git 执行位。普通读写权限差异不会进入预览。
4. 阅读 `run.json` 中的 `aligned.head`、`preview.txt` 和必要的补丁内容。按 `git diff --name-status --no-renames <aligned.head>` 核对已跟踪文件，按 `git ls-files --others --exclude-standard` 核对新文件。解释每项删除。`.git`、`.agent`、`.agents`、`.pi`、`.claude`、`CLAUDE.local.md` 属于受保护路径。预览与本地预期一致后执行 `apply`。

```bash
python3 "$runner" apply --session "$session"
```

`apply` 复核会话、补丁摘要及两端状态，然后在远端执行 `git apply --index`，校验索引与工作区。补丁结果保留为远端暂存改动。已有忽略文件发生路径冲突时，按报错检查目标路径。审核后源码变化或旧版会话尚待执行时，重新 `prepare` 并审核新预览。

## 执行与记录

```bash
python3 "$runner" run --session "$session" --command 'ark build'
python3 "$runner" run --session "$session" --command 'ark build ut'
```

使用用户选定或任务所需的命令。`run` 在远端复核源码，随后在仓库根目录执行命令。多个命令顺序运行。ARM64 模拟执行时添加 `--qemu`，由脚本检查登录环境中的 `qemu-aarch64-static` 或 `qemu-aarch64`。用例运行器的 sysroot 和库路径仍按组件要求设置。

每次 `prepare` 在两端各自的 `${XDG_STATE_HOME:-$HOME/.local/state}/ark-runtime/runs/` 下创建持久会话。每次 `run` 写入独立的 `commands/<序号>/`。使用 `ARK_RESULTS_DIR` 保存命令产物。`summary.md`、`run.json` 和 `logs/` 记录源码版本、操作、命令、退出码和日志。报告实际执行的目标、结果和证据路径，区分远端原始产物与本地日志副本。旧缓存中的已结束会话可用 `python3 "$runner" archive-history` 归档。

## 并发与中断

每次操作由内核 `flock` 互斥。持久 SSH 连接覆盖同一次操作的多个请求。审核阶段释放锁。SSH 中断后，空闲事务会随连接退出释放锁。远端命令或其后代仍运行时，监护进程继续持锁，最后一个后代退出后释放。锁文件可常驻，是否占用以实际取锁结果为准。保留这些文件，避免两个进程锁住不同的 inode。

首次从旧版升级时先结束使用旧脚本的控制端。脚本检测到旧锁且相关进程已退出时会自动迁移。发现活动旧进程时，等待其结束，再执行原操作。命令结果为 `unknown` 时先查看远端命令记录及进程，确认真实结果后决定是否重跑。

## 构建失败与技能验证

保留失败命令、首个错误及依赖版本。修复源码后重新 `prepare`、审核、`apply`，再运行原命令。只有构建已失败且证据指向依赖未同步时，才在远端清洁的 `master` 上执行 `ark sync`，记录变更的版本后重新准备任务分支。`ark sync force` 需要用户明确要求。

维护技能后运行 `python3 -B -m unittest discover -s <技能目录>/tests -v`，把输出和退出码保存在持久验证目录。离线回归使用真实 Git、临时仓库和模拟 SSH。需要真实 SSH 冒烟时执行 `python3 -B <技能目录>/tests/smoke_work.py --confirm-work`，脚本在隔离仓库中验证成功、失败和产物记录。真实组件构建另行报告目标和退出码。
