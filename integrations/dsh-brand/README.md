# aimlab DSH 品牌插件

`@aimlab/dsh-brand` 为 DeepSeek Harness（DSH）提供侧边栏图标、智能体名称和首页标语。普通包保留原有界面，指定版本的包从该版配置生成。

## 在开发环境中按版本启动

按[快速启动指南](../../docs/quickstart.md#首次安装依赖)准备 API 和 Web 依赖，再安装 [DSH 知识插件](../dsh-kg/README.md)的依赖，确认已安装 DSH CLI、pnpm 和 tar。在仓库根目录运行以下命令。

```sh
pnpm --dir integrations/dsh-kg run pack
node scripts/edition.mjs dev a --dsh
```

在另一个终端执行 `node scripts/edition.mjs dev b --dsh` 可同时打开 B。首次启动需要 pnpm 安装知识插件依赖。各版均使用终端中 `dsh web` 输出的本机登录链接，请勿分享含令牌的链接。可用 `--dsh-port` 另选端口。全新知识库需在该版知识库 Web 界面完成首次登录，才能通过 DSH 检索。更新知识插件代码后需重新运行第一条命令并重启。

每个版本只使用自身数据目录下的 `dsh/`，保留独立的 Web 配置、会话和插件缓存。启动脚本按文件内容区分本地插件包，默认的 `~/.dsh` 及桌面 DSH 配置保持原样。知识插件由本版 API 提供连接，使用启动命令即可。DSH 不继承宿主的 `DEEPSEEK_*` 环境变量。需要模型问答时，请在对应版 DSH 的模型设置或其 `dsh/.env` 中单独配置。

只构建品牌包时，运行 `node scripts/edition.mjs build b --dsh`。产物位于 `integrations/dsh-brand/artifacts/b/`。替换版本 ID 即可构建其他版本。每个包的 `agent` 和 `slogan` 来自 `editions/<id>/profile.json`，旁边的 `icon.png` 同时用于侧栏和插件图标。未提供图标时沿用普通包图标。构建过程中不改写源码。

## 手动安装普通包

普通包 `0.1.3` 已在 DeepSeek Harness `0.3.0-rc.4` Web 上验证，按版本构建的品牌包已在 `0.3.0-rc.5` Web 上验证。兼容范围见 [package.json](package.json) 的 `engines.dsh`。本地打包使用 Node.js 24.22.3 和 tar。

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载 `aimlab-dsh-brand-*.tgz`，在下载目录执行 `dsh plugin --profile web add ./aimlab-dsh-brand-0.1.3.tgz`。请按实际文件名调整版本号。

本插件没有外部依赖。也可以在插件目录中自行打包后安装。

```sh
npm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-brand-0.1.3.tgz
```

也可以把压缩包路径换成插件目录的绝对路径。若已安装旧包，请先执行 `dsh plugin --profile web remove @aim-lab/dsh-brand`，再在原来的 Web profile 中执行上面的 `add` 命令。重启 DSH 后刷新页面，在侧边栏的「插件」页确认 `@aimlab/dsh-brand` 已启用。

启用普通包后，侧边栏左上角显示项目图标和名称。空会话首页隐藏大图标，标语显示为「开始本次结构设计任务」。首页的「预览版」徽章与浏览器标签页标题由 DSH 控制。

## 普通包的默认配置

界面文本与图标随包提供。开发者调整普通包时可修改以下文件。

- 在 `client.js` 中通过 `AGENT`、`MARK_LABEL` 和 `SLOGAN` 设置智能体名称、图标替代文本和首页标语。
- 在 `client.js` 中通过 `EMBLEM` 内联 PNG 图像。`npm test` 会校验其内容与 `icon.png` 一致。
- 在 `locale/zh.json` 和 `locale/en.json` 中设置「插件」页的标题和描述。

修改后执行 `npm run check`、`npm test`，重新安装或刷新页面生效。

## 卸载

执行 `dsh plugin --profile web remove @aimlab/dsh-brand`，重启 DSH 并刷新页面。若曾手动停用内置品牌插件，请在「插件」页重新启用 `@deepseek-ai/dsh-client-ui-brand-official`。
