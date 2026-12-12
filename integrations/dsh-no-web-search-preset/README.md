# 智能体「无联网搜索」预设

「无联网搜索」（`no-web-search`）基于智能体的「标准」预设，同时禁用内置网页搜索工具 `web_search` 和网页抓取工具 `web_fetch`。安装后不会替换「标准」预设，也不会更改默认选项。

## 安装与选择

本预设适用于智能体桌面版和 Web 版，目标版本为 `0.2.2-rc.5`，无需构建。

- **桌面版**：在「插件」页点击「添加插件」，输入本目录的绝对路径。如果已从其他目录安装同名包，请先切回「标准」，再从插件页移除旧包并重新安装。
- **Web 版**：在仓库根目录执行 `dsh plugin --profile web add ./integrations/dsh-no-web-search-preset`。

重启智能体，新建会话并选择「无联网搜索」。目录安装会链接到本地文件，使用期间请保留该目录。

卸载时先切回「标准」。桌面版从插件页移除 `@local/dsh-no-web-search-preset`；Web 版执行 `dsh plugin --profile web remove @local/dsh-no-web-search-preset`。

## 工具行为

本预设不注册 `web_search` 和 `web_fetch`。默认情况下，`spawn` 和 `fork` 两种方式创建的子智能体都会继承这一限制。提示词要求智能体即使已知网址也不抓取网页，不借助命令行或其他工具绕过限制。无法根据本地资料和用户提供的内容核实事实时，应明确说明。

**这不是断网模式。** 命令行和其他插件仍可能访问网络。其他预设和全局插件注册的工具不受这两个开关控制。

## 验证与升级

Web 版安装后运行 `dsh --profile web --dump-config`，在 `preset-no-web-search` 的 `config.plugins` 中找到 `tool-web`，确认 `search: false` 和 `fetch: false` 同时生效。不要只搜索工具名称：提示词仍会提到它们，其他预设也可能注册它们。

[预设配置](cordis.patch.yml)不会随智能体自动更新。升级后，请与新版内置「标准」预设对比，确认注册的工具只少了 `web_search` 和 `web_fetch`。原配置来源及许可见 [THIRD_PARTY_NOTICES](THIRD_PARTY_NOTICES)。
