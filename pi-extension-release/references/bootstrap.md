# 手动首发与 OIDC

向用户直接打印适用的编号步骤。用当前仓库的真实值替换所有尖括号内容，给路径和包名加 shell 引号。已有包只输出第 2、3 节。用户在自己的终端完成登录、浏览器确认和双因素验证，凭据留在本机。

## 1. 手动发布第一个版本

给出已验证压缩包的绝对路径、包名、版本、渠道及摘要。确保文件在交接后仍可用。用户在另一台机器操作时，补充从同一提交安装依赖、构建及打包的准确命令。根目录为私有项目时使用构建产物生成的压缩包。

```bash
cd '<项目绝对路径>'
npm login --registry=https://registry.npmjs.org/
npm whoami --registry=https://registry.npmjs.org/
npm publish '<压缩包绝对路径>' --dry-run --access public --tag '<渠道>' --registry=https://registry.npmjs.org/
```

确认登录账号有目标 scope 的发布权限，预览中的包名、版本、文件及公开范围正确。然后单独运行下列命令，按终端提示完成验证。

```bash
npm publish '<压缩包绝对路径>' --access public --tag '<渠道>' --registry=https://registry.npmjs.org/
```

等待 npm 处理完成，再查询版本。短暂的 404 可稍后重查，避免重复发布。

```bash
npm view '<完整包名>@<版本>' version dist.shasum --prefer-online --registry=https://registry.npmjs.org/
```

## 2. 配置 npm Trusted Publisher

1. 打开 `https://github.com/<所有者>/<仓库>/actions`，确认默认分支已有目标工作流。若发布任务指定环境，在仓库 **Settings → Environments** 中确认同名环境存在，必要时创建，允许目标发布分支或标签部署。
2. 打开 `https://www.npmjs.com/package/<完整包名>/access`，或从 npm 包页面进入 **Settings → Trusted publishing → Add trusted publisher → GitHub Actions**。使用有包管理权限的账号。
3. 逐项打印下表的实际值。大小写要完全一致。使用可复用工作流时按调用方填写工作流名，并检查两端的 OIDC 权限。

| npm 表单字段 | 填写内容 |
| --- | --- |
| Organization or user | GitHub 所有者，取自 `nameWithOwner` 的第一段 |
| Repository | GitHub 仓库短名，取自第二段 |
| Workflow filename | 实际文件名，含 `.yml` 或 `.yaml`，例如 `publish-npm.yml`，省略目录 |
| Environment name | 发布任务的 `environment` 名称，模板填 `npm`，未声明则留空 |
| Allowed actions | 直接发布勾选 **Allow npm publish**。只有工作流另行执行 `npm dist-tag` 时才启用对应权限 |

4. 保存并按页面要求完成双因素验证。GitHub 托管运行器需具备 `contents: read` 和 `id-token: write`，使用 Node.js ≥ 22.14.0 和 npm ≥ 11.5.1。OIDC 发布无需设置 `NPM_TOKEN`。核对发布清单的 `repository.url` 指向同一仓库。

## 3. 验证下一次发布

保存配置后，新绑定需要在 **2 天内**完成首次成功的可信发布。若下一版尚未准备好，可等临近发布时再创建绑定。已过期的绑定需重新创建。以 [npm 官方说明](https://docs.npmjs.com/trusted-publishers/) 为准。

- 手动首版已发布时，提示用户在下一次有新版本时说 `release`。首版号已经用过。避免为了验证绑定擅自发布额外版本。
- 已有包正等待配置时，提示用户配置后回复“已配置，继续发布”。沿用待发版本和原提交，先确认 npm 尚无该版本，再续跑或触发一次。
- 记录页面已保存与 Actions 实际发布成功两种状态。只有后者能验证 OIDC。
