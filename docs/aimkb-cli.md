# 让 Codex 和 Claude Code 使用 AIM-KB CLI

[English](aimkb-cli.en.md) · [构建与测试](../integrations/aimkb-cli/README.md) · [个人版 Skill](../skills/aimkb-cli/SKILL.md)

两款 Agent 都能在终端运行 `aimkb`。请先启动 AIM 知识库，并确认运行 Agent 的系统账号可以访问它。

## 构建与登录

在仓库根目录使用 Node.js 24 和 npm。Windows 下可用 `npm.cmd`。

```sh
npm --prefix integrations/aimkb-cli ci --ignore-scripts
npm --prefix integrations/aimkb-cli run build
node ./integrations/aimkb-cli/dist/cli.js --json version
node ./integrations/aimkb-cli/dist/cli.js --json auth status
```

先核对版本输出中的 `schema="aimkb.cli.v1"` 和 `data.name="aimkb"`。升级时请同步更新项目中复制的 Skill 和校验输出的脚本。使用 `--output ndjson` 的脚本应逐行检查 `schema="aimkb.skill.ndjson.v1"`。

若尚未授权，由用户运行 `node ./integrations/aimkb-cli/dist/cli.js auth login`。名称登录请使用已有的准确名称，密码登录请在浏览器核对账号并批准设备。再次运行 `auth status` 检查 `data.authenticated` 和 `data.user.id`。如有多个实例或账号，始终使用相同的 `--url` 或 `--profile`。

## 调用 Skill

可以在仓库根目录直接输入下面的请求。

> 请读取 skills/aimkb-cli/SKILL.md，用项目内个人版 CLI 搜索“装配样册”库中的标签要求，追读原文并给出出处。只读，不修改知识库。

若希望自动发现，在目标项目中按需复制技能目录。两个宿主使用同一份 [SKILL.md](../skills/aimkb-cli/SKILL.md)，已有同名文件时先核对内容。

| 宿主 | 项目内的目标文件 |
| --- | --- |
| [Codex](https://developers.openai.com/codex/skills/) | `.agents/skills/aimkb-cli/SKILL.md` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `.claude/skills/aimkb-cli/SKILL.md` |

在新会话中使用 `$aimkb-cli` 或 `/aimkb-cli`。Agent 需要能执行 Node.js 并访问 AIM 知识库。不要把令牌粘贴进对话、Skill 或仓库。

## 在其他项目中使用

1. 在本仓库运行 `npm --prefix integrations/aimkb-cli run pack`，取得 `integrations/aimkb-cli/artifacts/` 下的本地 `.tgz`。
2. 在目标项目运行 `npm install --no-save --ignore-scripts <安装包路径>`，用 `node ./node_modules/@aim-lab/aimkb-cli/dist/cli.js --json version` 核对入口。
3. 从 `node_modules/@aim-lab/aimkb-cli/dist/skills/aimkb-cli/` 复制上述 Skill。用相同入口检查登录，再按[个人版操作指南](../integrations/aimkb-cli/docs/aimkb-personal-agent.zh-CN.md)检索和核对引用。
