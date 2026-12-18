# @aim-lab/dsh-kg

dsh-kg 让 DeepSeek Harness 使用 KG 个人知识库，包括检索、阅读、图片展示、上传、文本写入和文档管理。

本地模式连接支持 `knowledge.citation_preview` 的 KG 后，在 dsh 图形界面点击回答中的引用即可打开只读全文。右侧阅读器会标出对应的 Markdown 段落和行号，原件可用时还可查看原始 PDF 或 Markdown。

## 兼容版本

- 插件 `0.0.5` 已在 DeepSeek Harness `0.3.0-rc.2` 上验证。宿主版本范围为 `>=0.3.0-rc.1 <1.0.0-0`，包含预发布版。
- 支持 Node.js `^24.22.3` 或 `>=26.13.1`。本次验证使用 Node.js 24.22.3 和 pnpm 11.7.0。请确保 `dsh` 和 `pnpm` 位于 PATH 中。
- KG：包含“连接 dsh”设置和本地连接器 API。
- embedded 引擎：`zleap-sag==0.15.0`，详见[高级配置](docs/embedded.md)。

## 开始使用

先启动 KG。首次安装 dsh 可运行 `npm install --global @deepseek-ai/dsh@0.3.0-rc.2`。

### 安装本地包

在安装包所在目录执行以下命令。

```sh
dsh plugin --profile web add ./aim-lab-dsh-kg-0.0.5.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

`doctor` 显示“KG 已连接”后，启动或重启 Web 即可使用插件。本机通常自动连接，无需 Python 或手工填写密钥。

## 连接 KG

如果自动发现没有成功，任选一种方式保存连接：

```sh
# 自动发现已经启动的 KG
dsh plugin --profile web exec dsh-kg setup

# 使用 KG“连接 dsh”设置导出的连接文件
dsh plugin --profile web exec dsh-kg setup ./kg-dsh.json

# 指定 KG 的本机地址
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./kg-dsh.json` 替换为实际路径。配置后运行 `dsh plugin --profile web exec dsh-kg doctor`，再重启 dsh。所有命令使用同一 profile 和相同的 `DSH_HOME`；自定义 profile 请一致替换 `web`。

## 直接告诉 dsh

- “在 KG 知识库里查找上传限制，并给出原文依据。”
- “在导弹总体设计导论中找到图 1-3 并显示图片。”
- “把 `/Users/me/Documents/产品手册.pdf` 上传到 KG，处理完成后总结内容。”
- “把下面的会议结论作为笔记写入 KG：……”

KG 会声明当前可用的操作；缺少的能力不会被调用。删除文档需要用户确认。

## 开发与源码安装

开发或调试插件修改时，在本地源码目录（包含 pnpm-workspace.yaml）构建本地包。

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/aim-lab-dsh-kg-0.0.5.tgz
```

随后运行 `dsh plugin --profile web exec dsh-kg doctor`，再启动或重启对应 profile。

## 升级与恢复

保留新安装包带版本号的文件名。直接覆盖原路径下的旧包可能导致 DSH 继续使用旧代码。在原 profile 中运行 [`add` 命令](#安装本地包)，保留原来的 `DSH_HOME` 即可复用已保存的凭据。重启 DSH 后运行 `doctor` 检查连接。若连接失败，先确认 KG 已启动，再重新执行 `setup`。

若插件阻止 Web 启动，可以先运行：

```sh
dsh plugin --profile web remove @aim-lab/dsh-kg
dsh --profile web
```

卸载插件不会删除 KG 文档。无需删除整个 dsh 配置目录；如果曾手工添加 Cordis 配置，只移除对应插件条目。

本地版本基于 [AIM Knowledge Base 仓库](https://github.com/boyanilu/AIM-Knowledge-Base)。需要直接托管 Python 引擎时，参阅[embedded 模式](docs/embedded.md)。
