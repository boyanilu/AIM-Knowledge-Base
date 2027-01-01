# AIM-KB 个人版 CLI

[English](README.en.md) · [检索与文档操作](docs/aimkb-personal-agent.zh-CN.md)

Codex 和 Claude Code 可在终端调用 `aimkb` 并读取 JSON 结果。使用 Node.js 24 和 npm，从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 选择包含 `aimlab-aimkb-cli-*.tgz` 的版本。若全局安装过 `@aim-lab/aimkb-cli`，请先运行 `npm uninstall -g @aim-lab/aimkb-cli`，避免两个包争用 `aimkb` 命令。下载后在文件所在目录运行该版本说明中的安装命令。以 CLI 0.11.2 为例。

```sh
npm install -g --ignore-scripts ./aimlab-aimkb-cli-0.11.2.tgz
aimkb --json version
aimkb --json auth status
```

核对 `data.name` 为 `aimkb`，`data.version` 与下载文件的版本一致。CLI 独立编号，随包提供 Skill，无需安装 DSH 或桌面端。使用知识库功能时需要连接运行中的 AIM 服务。

从旧版升级时，把脚本里的命令名从 `sag` 换成 `aimkb`，子命令和参数不变。现有配置目录、`SAG_CLI_CONFIG`、命名配置（profile）和操作记录继续生效。

CLI 在系统钥匙串中使用 `@aimlab/aimkb-cli`。若当前连接没有登录记录，CLI 会依次查找 `@aim-lab/aimkb-cli` 和 `@zleap-ai/sag-cli`，写入新条目并回读确认后才删除匹配的旧条目。执行 `auth logout` 会清除当前连接在三个服务名下的登录，其他 profile 不受影响。显式指定的会话文件和 `SAG_TOKEN` 不参与迁移。

请同步更新 Skill 和校验 `schema` 的脚本。`--json` 现在返回 `aimkb.cli.v1`，`--output ndjson` 的每条记录使用 `aimkb.skill.ndjson.v1`。

## 从源码运行

在仓库的 `integrations/aimkb-cli` 目录下使用 Node.js 24 和 npm。若 PowerShell 禁止运行 `npm.ps1`，可改用 `npm.cmd`。

```sh
npm ci --ignore-scripts
npm run build
node ./dist/cli.js --json version
node ./dist/cli.js --json auth status
```

在 Windows 上，后端启动时会写入 `%APPDATA%\AIM-KB\connection.json`。CLI 和 DSH 插件共用这份文件自动发现本机服务。CLI 只读取 `apiUrl`，不会使用插件的访问令牌。请勿分享此文件。

启动本机 AIM 知识库后检查授权。未登录时，由用户在同一系统账号下运行 `node ./dist/cli.js auth login`。本地模式输入已有用户名，密码模式在浏览器批准设备。若需要手动打开审批页，使用 `--no-browser`。执行 `auth status` 核对身份后再查询。更换桌面账号不会自动切换 CLI 身份。

```sh
node ./dist/cli.js --json source list
node ./dist/cli.js --json search "标签说明" --source A
node ./dist/cli.js --json read-chunk --evidence-ref REF
```

将 `A` 替换为已核对的库 ID，将 `REF` 替换为同次检索返回的 `evidence_ref`。业务命令返回退出码 0、`schema="aimkb.cli.v1"` 且 `ok=true` 时读取 `data`。

用 `aimkb --json document status D1 --source A` 检查单份文档。`searchable` 表示已有可检索的正文，图片索引失败时仍可能为 `true`。库级汇总要求库非空且所有文档均可检索。经授权执行本机 `document reprocess` 时，CLI 对图片索引失败的文档只重试图片，其他失败任务请求从断点恢复。需要从原文件重新解析失败文档时，请在 AIM 知识库界面确认。

## 连接指定版本

先构建 CLI 并启动目标版本，在仓库根目录运行以下命令。每个版本、数据目录和 API 端口分别登录。更换版本时只需把 `b` 改为 `a`，使用该版已有用户名。

```sh
node scripts/edition.mjs aimkb b -- auth login
node scripts/edition.mjs aimkb b -- --json auth status
node scripts/edition.mjs aimkb b -- --json source list
node scripts/edition.mjs aimkb b -- --json pcd search PCD-T1-FX5-RI-07-001 --source ID
node scripts/edition.mjs aimkb b -- pcd search --device R-020-L01 --layer-count 2 --entry M1-T8 --entry-mm 1.80 --exit M2-T3 --exit-mm 1.6 --source ID
```

后两条是 B 版的虚构查询示例。将 `ID` 换为可见信源的 ID。设备授权模式必须指定信源，本机用户名登录时可省略以查询全部可见信源。

`--source ID1 ID2` 会将后续连续参数都当作信源。请用 `--identifier PCD-X-07`、`--device R-020-L01` 或 `--ref CPS2003` 传入筛选条件。文号也可放在 `--source` 之前，或用 `--source ID -- PCD-X-07`。若把这些常见编号直接接在信源 ID 后面，CLI 会在请求前提示改写。若编号就是信源 ID，可逐个指定，如 `--source-id ID1 --source-id CPS2003`。使用 `--source` 传入多个 ID 且未指定完整编号时，CLI 会向标准错误输出提示，JSON 仍写入标准输出。

默认按文件分页。加 `--group-by row` 查看工况明细，或加 `--group-by total_mm` 列出不同的总厚度。保持分组和筛选条件，用 `--offset` 传入上页的 `next_offset` 继续查询。核对文件、页码、行号和模拟标记后再使用结果。运行 `pcd search --help` 查看筛选项。

启动时若指定了 `--data-home`、`--api-port` 或 `--web-port`，调用 CLI 时也在双横线前加上相同参数。版本模式会校验本机连接和服务端功能，拒绝切换到其他 URL、profile 或临时令牌。

## 让 Agent 调用

在仓库根目录可以直接要求 Agent 读取 `skills/aimkb-cli/SKILL.md`。构建时会把同一份说明复制到 `dist/skills/aimkb-cli/SKILL.md`，随安装包交付。若希望自动发现，将 `aimkb-cli` 技能目录复制到目标项目的 `.agents/skills/`（Codex）或 `.claude/skills/`（Claude Code），并检查 Agent 有权运行 Node.js 和访问目标服务。

## 开发与交付

| 命令 | 用途 |
| --- | --- |
| `npm run typecheck` | 严格检查 TypeScript |
| `npm run pack` | 构建并核对归档文件和内容，输出至 `artifacts/` |
| `npm test` | 验证当前构建、个人版操作和跨组件引用兼容性，需同级 `dsh-kg` 源码 |
| `npm run test:pack` | 在临时目录安装刚生成的包，验证入口、Skill 和模拟知识库流程 |

在其他项目中用 `npm install --no-save --ignore-scripts <本地安装包路径>` 安装，随后使用 `node ./node_modules/@aimlab/aimkb-cli/dist/cli.js`。构建和测试均不会替换全局命令。

本组件基于 `@zleap-ai/sag-cli@0.11.0` 的发行源码映射，保留[上游 MIT 许可](LICENSE)。SDK 版本由本组件的锁文件固定。
