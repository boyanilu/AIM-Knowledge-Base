# aimlab DSH 品牌插件

`@aimlab/dsh-brand` 为 DeepSeek Harness（DSH）提供侧边栏图标、智能体名称和首页标语。品牌插件 `0.1.4` 使用 DSH 0.4 的首页标题插槽。已在 `0.4.0-rc.2` Web 验证，支持范围见 [package.json](package.json)。

## 同时安装多个甲方的界面

从仓库根目录构建所需的包。使用 Node.js 24.22.3、npm 和 tar。

```sh
node scripts/edition.mjs build a --dsh
node scripts/edition.mjs build b --dsh
node scripts/edition.mjs build default --dsh
```

| DSH 插件页名称 | 包名 | `integrations/dsh-brand/artifacts/` 下的文件 |
| --- | --- | --- |
| 火箭结构设计智能体界面 | `@aimlab/dsh-brand-a` | `a/aimlab-dsh-brand-a-0.1.4.tgz` |
| 钻铆工艺智能体界面 | `@aimlab/dsh-brand-b` | `b/aimlab-dsh-brand-b-0.1.4.tgz` |
| AIDesigner界面 | `@aimlab/dsh-brand-default` | `default/aimlab-dsh-brand-default-0.1.4.tgz` |

1. 在 DSH 桌面端或 Web 的 **插件 → 添加插件** 中，逐个添加上述文件的绝对路径。将安装包留在稳定的位置。桌面端和 Web 分别管理自己的插件列表。
2. 在 **插件 → 已安装** 中，打开当前品牌包，点击详情顶部的 **停用插件**。若已启用普通包 `@aimlab/dsh-brand`，也将它停用。然后打开目标品牌包，点击 **启用插件**。停用会保留安装包，之后可以再切回来。
3. 回到新会话，核对左上角图标、智能体名称和首页标语。若宿主提示需要重启，重启对应的 DSH。

也可用命令行一次安装 A、B。命令行会默认启用新装的包，请在插件页停用多余的品牌包，仅保留需要的一个。

```sh
dsh plugin --profile web add ./integrations/dsh-brand/artifacts/a/aimlab-dsh-brand-a-0.1.4.tgz ./integrations/dsh-brand/artifacts/b/aimlab-dsh-brand-b-0.1.4.tgz
```

**切换界面会保留当前知识库连接和会话。** 同一个 profile 只需一份 [AIM 知识库插件](../dsh-kg/README.md)和可选的[无联网搜索预设](../dsh-no-web-search-preset/README.md)。涉及不同甲方数据时，使用下方的独立启动方式，或分别配置各自的 `DSH_HOME` 和后端。请在提问前核对知识库连接。

新增甲方只需准备 [版本配置](../../docs/edition-implementation-plan.md#从配置到运行进程)。包名、配置行 ID 和浏览器模块名按版本 ID 生成。修改智能体名称或问答技能后仍可按相同包名升级。若包版本号没有变化，请从新路径安装，避免复用旧内容。

## 按甲方加载问答技能

在桌面端和 Web 中启用一个版本的品牌包，配合知识库插件使用。新会话可直接提问，也可输入 `/kg-knowledge-qa` 加问题。构建时只合入对应版本的专属内容和[通用检索与引用规则](../../skills/kg-knowledge-qa/SKILL.md)。

| 版本 | 技能内容 | 示例 |
| --- | --- | --- |
| [A 版](../../editions/a/skills/kg-knowledge-qa/SKILL.md) | 火箭结构设计，核对载荷工况、材料取值、公式与计算依据 | 手册给出的公式适用于哪些边界条件？ |
| [B 版](../../editions/b/skills/kg-knowledge-qa/SKILL.md) | 飞机制造工艺，区分 PCD 工况检索和 CPS 标准正文 | 只查 CPS2010，能确定窝径上下限吗？ |
| default 或没有专属文件的版本 | 通用知识库问答 | 比较两份资料的说法并列出出处。 |

切换时先停用旧品牌，再启用目标品牌并新建会话。可在技能列表中核对 `kg-knowledge-qa` 的英文说明。切换不会改变知识库连接或授予工具权限。按版本启动时，和 `AIM_EDITION_ID` 不一致的品牌跳过注册。PCD 精确查询仍需连接已启用该功能的 B 版。

项目目录下的 `.dsh/skills`、`.agents/skills` 中的同名技能优先于品牌包，品牌包优先于用户目录的同名技能。升级时请留意项目中的旧副本。插件停用后，DSH 会卸载它注册的技能，保留用户文件。

新增专属规则时，在 `editions/<id>/skills/kg-knowledge-qa/SKILL.md` 中沿用现有的两行元数据格式。保持名称不变，用单行英文 `description` 描述适用范围和触发条件，正文只写该甲方的规则。执行上方构建命令后，安装包的 `skills/kg-knowledge-qa/SKILL.md` 包含完整技能。不要在技能中写入客户原文、信源 ID 或连接信息。

## 在开发环境中按版本启动

按[快速启动指南](../../docs/quickstart.md#首次安装依赖)准备 API 和 Web 依赖，再安装 [DSH 知识插件](../dsh-kg/README.md)的依赖，确认已安装 DSH CLI、pnpm 和 tar。在仓库根目录运行以下命令。

```sh
pnpm --dir integrations/dsh-kg run pack
node scripts/edition.mjs dev a --dsh
```

在另一个终端执行 `node scripts/edition.mjs dev b --dsh` 可同时打开 B。首次启动需要 pnpm 安装知识插件依赖。各版均使用终端中 `dsh web` 输出的本机登录链接，请勿分享含令牌的链接。可用 `--dsh-port` 另选端口。全新知识库需在该版知识库 Web 界面完成首次登录，才能通过 DSH 检索。更新知识插件代码后需重新运行第一条命令并重启。

每个版本只使用自身数据目录下的 `dsh/`，保留独立的 Web 配置、会话和插件缓存。启动脚本按文件内容区分本地插件包，默认的 `~/.dsh` 及桌面 DSH 配置保持原样。知识插件由本版 API 提供连接，使用启动命令即可。DSH 不继承宿主的 `DEEPSEEK_*` 环境变量。需要模型问答时，请在对应版 DSH 的模型设置或其 `dsh/.env` 中单独配置。

启动器在该版专用的 Web 配置中启用对应的品牌包和知识库插件，保留已安装的其他品牌包并停用它们。每个包的 `agent` 和 `slogan` 来自 `editions/<id>/profile.json`，旁边的 `icon.png` 同时用于侧栏和插件图标。未提供图标时沿用普通包图标。构建过程中不改写源码。

## 手动安装普通包

普通包 `@aimlab/dsh-brand` 的侧边栏显示「火箭结构设计智能体」。使用 DSH 0.3 的用户可继续使用品牌插件 `0.1.3`，升级 DSH 后再安装新版。

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载 `aimlab-dsh-brand-*.tgz`，在下载目录执行 `dsh plugin --profile web add ./aimlab-dsh-brand-0.1.4.tgz`。请按实际文件名调整版本号。

本插件没有外部依赖。也可以在插件目录中自行打包后安装。

```sh
npm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-brand-0.1.4.tgz
```

也可以把压缩包路径换成插件目录的绝对路径。若已安装旧包，请先执行 `dsh plugin --profile web remove @aim-lab/dsh-brand`，再在原来的 Web profile 中执行上面的 `add` 命令。重启 DSH 后刷新页面，在侧边栏的「插件」页确认 `@aimlab/dsh-brand` 已启用。

启用普通包后，侧边栏左上角显示项目图标和名称。空会话首页隐藏大图标，标语显示为「开始本次结构设计任务」。首页的「预览版」徽章与浏览器标签页标题由 DSH 控制。

## 普通包的默认配置

界面文本与图标随包提供。开发者调整普通包时可修改以下文件。

- 在 `client.js` 中通过 `AGENT` 和 `SLOGAN` 设置智能体名称和首页标语。图标替代文本跟随智能体名称。
- 在 `client.js` 中通过 `EMBLEM` 内联 PNG 图像。`npm test` 会校验其内容与 `icon.png` 一致。
- 在 `locale/zh.json` 和 `locale/en.json` 中设置「插件」页的标题和描述。

修改后执行 `npm run check`、`npm test`，重新安装或刷新页面生效。

## 卸载

执行 `dsh plugin --profile web remove @aimlab/dsh-brand`，重启 DSH 并刷新页面。若曾手动停用内置品牌插件，请在「插件」页重新启用 `@deepseek-ai/dsh-client-ui-brand-official`。
