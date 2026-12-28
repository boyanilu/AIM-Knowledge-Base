# 桌面发布性能记录

当前 AIM 发布 Windows x64 桌面版。打包、补发和更新操作见[桌面发布流程](../apps/desktop/README.md#github-发布流程)。

## 核对 Windows 构建耗时

1. 在 `main` 运行 [Desktop Dependency Cache](../.github/workflows/desktop-dependency-cache.yml)，查看 npm 和 uv 的缓存记录。
2. 从 `main` 手动运行 [Desktop Release](../.github/workflows/desktop-release.yml)，将 `publish_tag` 留空。这次运行会构建并验证 Windows 安装包，构建产物只保存在本次运行中。
3. 在运行时间线上分别记录排队、元数据检查、质量检查、Windows 构建和安装测试用时。质量检查与 Windows 构建可以并行，比较总耗时时用开始和结束时间计算。
4. 排查 Windows 构建时，分别查看 Electron 编译、Web 构建、Python 后端冻结、资源组装和安装包生成步骤。对照冷缓存和命中缓存的运行，记录代码版本和执行器环境。正式发布还要单列上传和更新通道校验时间。

## 历史对照

以下数据来自 2026-09-26 的 SAG 双平台基线 `4542e07c66c279edd919f3df346c751259f8948c`。比较 Windows 构建时可参考表内的 Windows 任务，当前 AIM 流程不含 macOS 签名和公证。

| 指标 | [v1.8.10](https://github.com/Zleap-AI/SAG/actions/runs/35707841464) | [v1.8.11](https://github.com/Zleap-AI/SAG/actions/runs/35809234000) |
| --- | ---: | ---: |
| 流水线创建至最后更新 | 22:23 | 24:08 |
| 最慢质量检查（后端测试 job） | 3:49 | 4:20 |
| macOS job | 17:12 | 18:57 |
| macOS 后端依赖安装 | 1:27 | 1:27 |
| macOS 编译与资源准备 | 3:34 | 4:00 |
| macOS 打包、签名、公证 | 10:35 | 12:07 |
| Windows job | 12:13 | 12:36 |
| 最终发布 job | 1:05 | 0:35 |

两次 macOS 日志都显示 `npm cache is not found` 和 `No GitHub Actions cache found`。uv 缓存键相同，仍没有跨版本命中。

签名开始至 `notarization successful` 分别为约 8:52、10:33。现有日志没有签名结束时间，因此不能把整段都归因于 Apple 公证等待。v1.8.11 macOS 产物上传步骤只有 8 秒，上传并非主瓶颈。
