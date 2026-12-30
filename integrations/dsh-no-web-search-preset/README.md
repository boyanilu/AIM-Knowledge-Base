# 智能体「无联网搜索」预设

「无联网搜索」（`no-web-search`）基于智能体的「标准」预设，同时禁用内置网页搜索工具 `web_search` 和网页抓取工具 `web_fetch`。安装后不会替换「标准」预设，也不会更改默认选项。

## 安装与选择

预设 `1.0.3` 基于 DeepSeek Harness `0.4.0-rc.2` 的[标准预设](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.2/packages/bundle/web-app/presets/standard.patch.yml)，已在 `0.4.0-rc.2` Web 上验证。无需构建。通过命令行安装时可使用 Node.js 24.22.3。

从 [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) 下载 `aimlab-dsh-no-web-search-preset-*.tgz`，在下载目录执行 `dsh plugin --profile web add ./aimlab-dsh-no-web-search-preset-1.0.3.tgz`。请按实际文件名调整版本号。也可直接从源码目录安装。

- **桌面版**：在「插件」页点击「添加插件」，输入本目录的绝对路径。如果已从其他目录安装同名包，请先切回「标准」，再从插件页移除旧包并重新安装。
- **Web 版**：在仓库根目录执行 `dsh plugin --profile web add ./integrations/dsh-no-web-search-preset`。

重启智能体，新建会话并选择「无联网搜索」。目录安装会链接到本地文件，使用期间请保留该目录。若希望安装后可以移走源码，在预设目录执行 `npm pack`，用生成的 `aimlab-dsh-no-web-search-preset-1.0.3.tgz` 路径替换安装命令中的目录路径。

卸载时先切回「标准」。桌面版从插件页移除 `@aimlab/dsh-no-web-search-preset`；Web 版执行 `dsh plugin --profile web remove @aimlab/dsh-no-web-search-preset`。

## 工具行为

本预设不注册 `web_search` 和 `web_fetch`。默认情况下，`spawn` 和 `fork` 两种方式创建的子智能体都会继承这一限制。提示词要求智能体即使已知网址也不抓取网页，不借助命令行或其他工具绕过限制。无法根据本地资料和用户提供的内容核实事实时，应明确说明。

**这不是断网模式。** 命令行和其他插件仍可能访问网络。其他预设和全局插件注册的工具不受这两个开关控制。

## 验证与升级

从 `@local/dsh-no-web-search-preset` 升级时，请先切回「标准」。Web 用户执行 `dsh plugin --profile web remove @local/dsh-no-web-search-preset`，桌面用户从插件页移除旧包。然后在原 profile 中安装 `@aimlab/dsh-no-web-search-preset`，重启 DSH 并重新选择「无联网搜索」。

本版支持 `>=0.4.0-rc.1 <1.0.0-0`，包含预发布版。DSH 0.3 请继续使用预设 `1.0.2`。升级到 DSH 0.4 后请安装新版预设，旧版引用的工作流组件已移除。若自行改过预设，检查是否仍有 `workflow-ptc`、`tool-workflow` 或旧的 `delegation` 组，按新版[预设配置](cordis.patch.yml)更新。

预设保留标准模式的 `apply_patch` 和 `cordis_inspect`。如果曾在设置中编辑预设或手动写入 profile 补丁，请按[官方迁移说明](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.2/docs/upgrade-guide/v0.2.3-alpha.2/office-tools-renamed-document/guide.zh.md)将旧的 `tool-office` 行和包名更新为 `tool-document` 和 `@deepseek-ai/dsh-tool-document`。加载 `office` 技能后，可以使用 `document_render`、`document_convert` 和 `document_recalculate`。

Web 版安装后运行 `dsh --profile web --dump-config`，在 `preset-no-web-search` 的 `config.plugins` 中找到 `tool-web`，确认 `search: false` 和 `fetch: false` 同时生效。不要只搜索工具名称：提示词仍会提到它们，其他预设也可能注册它们。

[预设配置](cordis.patch.yml)不会自动继承「标准」预设新加的工具。需要同步工具变更时，请对照新版「标准」预设，保留上述两个开关和提示词。原配置来源及许可见 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES)。
