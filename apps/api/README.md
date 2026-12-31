# sag-api

sag 的后端服务：FastAPI + `aimlab-sag`。

## 分层

| 层 | 目录 | 职责 |
|---|---|---|
| 适配层 | `sag_api/sag/` | 按信源管理 `aimlab-sag` 引擎实例，提供查询接口 |
| 连接器 | `sag_api/connectors/` | 采集抽象 + 注册表（文件上传 → 动态同步） |
| 文档解析 | `sag_api/parsing/` | Markdown 直通；PDF 优先 MinerU、失败自动回退；`anydoc` 模式本机转换 DOCX/PPTX/EPUB/PDF/CSV（`parsing/anydoc.py`）；Excel 与其余格式由 MarkItDown 转换 |
| 任务队列 | `sag_api/jobs/` | 后台处理编排（ingest → extract 状态机） |
| 生成层 | `sag_api/generation/` | 检索结果 → LLM 流式答案 + 引用 |
| 工具层 | `sag_api/tools/` | Agent 工具：内置检索/实体 + 远端 MCP 适配（统一 `Tool` 接口） |
| Agent Core | `sag_agent/` | 独立编排核心：生命周期、事件、工具、审批、取消、存储端口 |
| Agent 适配 | `sag_api/services/agent_service.py` | 将 SAG 模型、工具、会话接入 Agent Core |
| MCP | `sag_api/mcp/` | 信源即 MCP：FastMCP server + Streamable-HTTP 挂载（`/mcp/`）+ stdio 入口 |
| 领域服务 | `sag_api/services/` | 纯业务逻辑，不依赖 FastAPI |
| 接口 | `sag_api/api/v1/` | HTTP 路由，仅做 IO / 校验 / 序列化 |

## 运行

首次运行先[安装依赖](../../docs/quickstart.md#首次安装依赖)，再按[后端启动命令](../../docs/quickstart.md#终端-1-启动-api-后端)单独运行 API。已有的 `apps/api/.env` 包含当前实例的数据目录和连接设置，请保留它。

启动后打开[就绪检查](http://127.0.0.1:8000/api/v1/system/ready)或[交互式接口文档](http://127.0.0.1:8000/docs)。在使用 POSIX shell 的开发环境中，也可以从仓库根目录运行 `make api`，该命令监听所有本机网卡。
