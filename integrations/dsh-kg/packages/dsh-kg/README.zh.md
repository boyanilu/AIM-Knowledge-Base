# @aimlab/dsh-kg

dsh-kg 让 DeepSeek Harness 使用 KG 个人知识库，包括检索、阅读、图片展示、上传、文本写入和文档管理。

本地模式连接支持 `knowledge.citation_preview` 的 KG 后，在 dsh 图形界面点击回答中的引用即可打开只读全文。右侧阅读器会标出对应的 Markdown 段落和行号，原件可用时还可查看原始 PDF 或 Markdown。

## 兼容版本

- 插件 `0.0.10` 已在 DeepSeek Harness `0.4.0-rc.2` 上验证。宿主版本范围为 `>=0.3.0-rc.1 <1.0.0-0`，包含预发布版。
- 支持 Node.js `^24.22.3` 或 `>=26.13.1`。本次验证使用 Node.js 24.22.3 和 pnpm 11.7.0。请确保 `dsh` 和 `pnpm` 位于 PATH 中。
- KG 需要支持「Agent 插件」设置和连接器 API。
- embedded 模式使用 `aimlab-sag==0.1.5`，详见[高级配置](docs/embedded.md)。

## 开始使用

先启动 KG。首次安装 dsh 可运行 `npm install --global @deepseek-ai/dsh@0.4.0-rc.2`。

### 安装本地包

如果当前 profile 已安装 `@aim-lab/dsh-kg`，请先执行 `dsh plugin --profile web remove @aim-lab/dsh-kg`，避免同时加载两个包。将 `cordis.patch.yml` 中显式指定的旧包名改为 `@aimlab/dsh-kg`，再在安装包所在目录执行以下命令。

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.10.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

`doctor` 显示“KG 已连接”后，启动或重启 Web 即可使用插件。本机通常自动连接，无需 Python 或手工填写密钥。

在 Windows 上，插件默认通过 `%APPDATA%\AIM-KB\connection.json` 自动发现本机服务，个人版 CLI 可以共用这份文件。如果后端仍写入旧位置，请将 `SAG_DSH_CONNECTION_FILE` 设为新文件的绝对路径，然后重启后端和 DSH。文件含访问令牌，请勿分享。

## 连接 KG

桌面版和 Web 均可在 **插件 → 已安装插件 → AIM 知识库 → 知识库连接** 中配置。选择 **自动发现**，或输入后端地址和端口，例如 `http://127.0.0.1` 和 `18000`。首次连接远程服务器时，在 AIM **设置 → 集成 → Agent 插件 → 下载配置** 获取 `agent-connection.json`，然后选择 **导入配置**。文件含访问令牌，请勿分享。

**测试连接** 不写入配置。**保存** 会验证 REST 和 MCP，通过后立即应用到当前 profile。远程后端仅更换端口时，请先确认新端口仍属于同一服务。更换主机、协议或路径时，请重新导入。

也可以使用命令行。

```sh
# 自动发现已经启动的 KG
dsh plugin --profile web exec dsh-kg setup

# 使用「Agent 插件」设置导出的连接文件
dsh plugin --profile web exec dsh-kg setup ./agent-connection.json

# 指定 KG 的本机地址
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./agent-connection.json` 替换为实际路径。配置后运行 `dsh plugin --profile web exec dsh-kg doctor`，再重启 dsh。所有命令使用同一 profile 和相同的 `DSH_HOME`；自定义 profile 请一致替换 `web`。

## 直接告诉 dsh

- “在 KG 知识库里查找上传限制，并给出原文依据。”
- “在导弹总体设计导论中找到图 1-3 并显示图片。”
- “请用 KG 查找我随这条消息上传的第二张图，标出出处并说明匹配程度。”
- “把 `/Users/me/Documents/产品手册.pdf` 上传到 KG，处理完成后总结内容。”
- “把下面的会议结论作为笔记写入 KG：……”

本地模式下，KG 支持 `knowledge.search.image` 时，以图检索会向当前 KG 发送本条消息中选中的图片和原文。删除文档需要用户确认。

## 开发与源码安装

开发或调试插件修改时，在本地源码目录（包含 pnpm-workspace.yaml）构建本地包。

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-kg-0.0.10.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

## 升级与恢复

请将新的 `aimlab-dsh-kg-0.0.10.tgz` 保存在新目录。直接覆盖同名安装包可能导致 DSH 继续使用旧代码。在新目录中为各个使用中的 profile 重新运行 [`add` 命令](#安装本地包)，保留原来的 `DSH_HOME` 即可复用已保存的凭据。使用 embedded 模式时，请先[更新 Python 侧车](docs/embedded.md)，再重启 DSH。使用本机 KG 时，重启 DSH 后运行 `doctor` 检查连接。若连接失败，先确认 KG 已启动，再重新执行 `setup`。

若插件阻止 Web 启动，可以先运行：

```sh
dsh plugin --profile web remove @aimlab/dsh-kg
dsh --profile web
```

卸载插件不会删除 KG 文档。无需删除整个 dsh 配置目录；如果曾手工添加 Cordis 配置，只移除对应插件条目。

本地版本基于 [AIM Knowledge Base 仓库](https://github.com/boyanilu/AIM-Knowledge-Base)。需要直接托管 Python 引擎时，参阅[embedded 模式](docs/embedded.md)。
