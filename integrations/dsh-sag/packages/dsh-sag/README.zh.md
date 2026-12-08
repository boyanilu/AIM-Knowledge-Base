# @zleap-ai/dsh-sag

dsh-sag 让 DeepSeek Harness 使用 SAG 个人知识库，包括检索、阅读、上传、文本写入、文档管理和知识数据包传输。

## 兼容版本

- 本源码插件：`0.2.0`；DeepSeek Harness：`0.2.0-rc.2`。
- Node.js：`^22.19.0` 或 `>=24.0.0`，推荐 Node.js 24；`dsh` 和 `pnpm` 需要在 PATH 中。
- SAG：包含「设置 → 集成 → Agent 插件」和本地连接器 API。
- embedded 引擎：`zleap-sag==0.15.0`，详见[高级配置](docs/embedded.md)。

旧插件 `0.1.1` 用于旧版 dsh，不能安装到 dsh 0.2。其他宿主版本未验证。

## 开始使用

先启动 SAG。首次安装 dsh 可运行 `npm install --global @deepseek-ai/dsh@0.2.0-rc.2`。

### 从 npm 安装

用户通过 npm 安装插件。以下命令在 `0.2.0` 发布到 npm 后可用。

```sh
dsh plugin --profile web add @zleap-ai/dsh-sag@0.2.0
dsh plugin --profile web exec dsh-sag doctor
dsh --profile web
```

`doctor` 显示“SAG 已连接”后，启动或重启 Web 即可使用插件。本机通常自动连接，无需 Python 或手工填写密钥。

## 连接 SAG

如果自动发现没有成功，任选一种方式保存连接：

```sh
# 自动发现已经启动的 SAG
dsh plugin --profile web exec dsh-sag setup

# 使用「设置 → 集成 → Agent 插件」下载的连接文件
dsh plugin --profile web exec dsh-sag setup ./agent-connection.json

# 指定 SAG 的本机地址
dsh plugin --profile web exec dsh-sag setup --url http://127.0.0.1:8000
```

使用导出文件时，请在文件所在目录执行命令，或将 `./agent-connection.json` 替换为实际路径。配置后运行 `dsh plugin --profile web exec dsh-sag doctor`，再重启 dsh。所有命令使用同一 profile 和相同的 `DSH_HOME`；自定义 profile 请一致替换 `web`。

## 直接告诉 dsh

- “在 SAG 知识库里查找上传限制，并给出原文依据。”
- “把 `/Users/me/Documents/产品手册.pdf` 上传到 SAG，处理完成后总结内容。”
- “把下面的会议结论作为笔记写入 SAG：……”
- “把所有 SAG 信源导出到 `/Users/me/Documents/knowledge-bundle.zip`。”
- “导入 `/Users/me/Documents/knowledge-bundle.zip`，不要覆盖现有信源。”

SAG 会声明当前可用的操作；缺少的能力不会被调用。删除文档需要用户确认。

## 知识数据包传输

`sag_export_knowledge_bundle` 和 `sag_import_knowledge_bundle` 工具会等待后端传输完成。导出时必须指定 `source_ids` 或 `all_sources: true`，默认包含原件和向量。导入默认使用 `create_new`；选择 `overwrite` 时会更新冲突信源。

CLI 提供相同的完整流程，并在开始前检查 SAG 连接：

```sh
# 默认保存到 ./knowledge-bundle-<timestamp>.zip
dsh-sag export --all

# 选择多个信源；按需排除原件或向量
dsh-sag export --source source-1 --source source-2 --output ./knowledge-bundle.zip --no-originals --no-vectors

# 默认创建新信源，也可显式覆盖冲突信源
dsh-sag import ./knowledge-bundle.zip
dsh-sag import ./knowledge-bundle.zip --overwrite
```

通过 dsh profile 调用插件时，在命令前添加 `dsh plugin --profile web exec`，例如 `dsh plugin --profile web exec dsh-sag export --all`。

## 开发与源码安装

开发或调试插件修改时，在 AIM Knowledge Base 源码仓库根目录构建本地包。

```sh
cd integrations/dsh-sag
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/zleap-ai-dsh-sag-0.2.0.tgz
```

随后运行 `dsh plugin --profile web exec dsh-sag doctor`，再启动或重启对应 profile。

## 升级与恢复

升级宿主后，显式安装匹配的新插件。之前精确固定为旧版本的安装可能不会被不带版本的 `update` 替换；安装 `0.2.0` 后重新执行 `setup` 和 `doctor`，连接凭据仍由 dsh Credentials 保存。

若插件阻止 Web 启动，可以先运行：

```sh
dsh plugin --profile web remove @zleap-ai/dsh-sag
dsh --profile web
```

卸载插件不会删除 SAG 文档。无需删除整个 dsh 配置目录；如果曾手工添加 Cordis 配置，只移除对应插件条目。

源码与独立发布位于 [AIM Knowledge Base 仓库](https://github.com/boyanilu/AIM-Knowledge-Base/tree/main/integrations/dsh-sag)。需要直接托管 Python 引擎时，参阅[embedded 模式](docs/embedded.md)。
