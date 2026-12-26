# aimlab DSH 品牌插件

`@aimlab/dsh-brand` 为 DeepSeek Harness（DSH）提供自定义界面：侧边栏显示项目标识与名称，首页不再显示大图标，首页标语替换为「开始本次结构设计任务」。

## 安装

插件 `0.1.3` 已在 DeepSeek Harness `0.3.0-rc.4` Web 上验证。安装本版后，从 `0.3.0-rc.1` 升级到后续 0.x 版本（含预发布版）时，无需同步升级插件。本地打包使用 Node.js 24.22.3。

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载 `aimlab-dsh-brand-*.tgz`，在下载目录执行 `dsh plugin --profile web add ./aimlab-dsh-brand-0.1.3.tgz`。请按实际文件名调整版本号。

本插件没有外部依赖。也可以在插件目录中自行打包后安装。

```sh
npm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-brand-0.1.3.tgz
```

也可以把压缩包路径换成插件目录的绝对路径。若已安装旧包，请先执行 `dsh plugin --profile web remove @aim-lab/dsh-brand`，再在原来的 Web profile 中执行上面的 `add` 命令。重启 DSH 后刷新页面，在侧边栏的「插件」页确认 `@aimlab/dsh-brand` 已启用。

## 使用

启用后界面立即按以下方式呈现：

- 侧边栏左上角显示项目图标和名称；
- 首页（空会话）不再显示大图标；
- 首页标语显示为「开始本次结构设计任务」。

首页的「预览版」徽章由 DSH 自身提供，本插件不修改。

## 配置

本插件没有运行时配置项，界面文本与图标随包提供。需要调整时直接修改包内文件：

- 名称文案：`client.js` 中 `BrandName` 组件的文本；
- 首页标语：`client.js` 中的 `SLOGAN` 常量；
- 标识图片：`client.js` 中的 `EMBLEM` 内联 `data:image/png;base64` 图片，需与 `icon.png` 保持一致（`npm test` 会校验两者一致）；
- 「插件」页中的标题和描述由 `locale/zh.json`、`locale/en.json` 提供。

修改后执行 `npm run check`、`npm test`，重新安装或刷新页面生效。

## 卸载

执行 `dsh plugin --profile web remove @aimlab/dsh-brand`，重启 DSH 并刷新页面。若曾手动停用内置品牌插件，请在「插件」页重新启用 `@deepseek-ai/dsh-client-ui-brand-official`。
