# 部署与维护

[返回项目首页](../README.md) · [快速开始](../README.md#快速开始)

以下命令均在仓库根目录执行。示例使用默认端口 `8765`。端口已占用时，可用 `.venv/bin/researcher run --port 8766` 启动，并相应修改浏览器中的端口。

## 模型接入

本地检索模型负责查找和排序原文片段。采集评分、内容核验和研究问答需要另行配置模型。打开 [模型与运行设置](http://127.0.0.1:8765/settings)，选择一种接入方式。

| 方式 | 操作 |
| --- | --- |
| [云端 API](http://127.0.0.1:8765/settings#api-providers) | 选择服务商，填写配置名称、HTTPS 基础地址、模型名称和 API 密钥，保存后确认该配置为「当前使用」。 |
| [本机 CLI](http://127.0.0.1:8765/settings#cli-agents) | 先在终端安装并登录受支持的 CLI，再在网页选择模型并保存启用。全部模型步骤使用该 CLI 的登录账户。 |

点击「测试连接」。需要联网或调用研究工具时，再运行相应测试。项目的「OpenAI 兼容」选项仅使用已有资料，不提供联网搜索。

连接测试和研究任务可能消耗账户额度。使用外部服务时，请确认允许将问题和相关资料发送给该服务商。在 [关注与更新设置](http://127.0.0.1:8765/watchlist) 添加或修改关注内容后，即使定时更新已关闭，也可能触发一次联网查找和采集。

## 后台运行

在支持 systemd 用户服务的 Linux 上，先按 `Ctrl+C` 停止前台的 `run`，再执行以下命令。

```bash
.venv/bin/researcher install-services
systemctl --user enable --now researcher-web researcher-worker
systemctl --user status researcher-web researcher-worker
```

打开 [就绪检查](http://127.0.0.1:8765/ready)。返回 `"status": "ready"` 表示网站与后台服务版本一致、后台心跳正常、数据库版本匹配。若持续返回 503，可在 [健康检查](http://127.0.0.1:8765/health) 查看运行状态，并用以下命令查看日志。

```bash
journalctl --user -u researcher-web -u researcher-worker -n 50
```

### 自定义目录

安装命令会在 `~/.config/systemd/user/` 写入两个服务文件，记录当前项目、Python、端口和目录设置。需要更改目录时，在首次启动或安装服务前设置相应的环境变量。

- `RESEARCHER_DATA_DIR` 默认为 `data/`，存放数据库、配置、密钥和检索索引。自定义目录建议放在仓库外。
- `RESEARCHER_MODELS_DIR` 默认为数据目录下的 `models/`，存放本地检索模型。
- `RESEARCHER_INDUSTRY_DIR` 默认为 `industry/`，存放行业词表、信源和提示词。

更换路径或端口后，按新设置再次运行 `install-services`（可加 `--port 8766`），再执行 `systemctl --user restart researcher-web researcher-worker`。仅更新代码或模板时也要同时重启两个服务。

## 备份与恢复

### 创建备份

```bash
mkdir -p backups
.venv/bin/researcher backup backups/research.zip
```

每次选择新文件名。备份包含数据库和配置，可能含有私人批注和研究内容，请勿公开。模型缓存和检索索引不随备份保存。默认省略 API 密钥，只有添加 `--include-secrets` 才会包含密钥文件。

### 恢复到新目录

先停止前台服务，或运行 `systemctl --user stop researcher-web researcher-worker`。以下示例将可信备份恢复到仓库外的新目录，保留原来的 `data/` 并复用其中的模型缓存。

```bash
export RESEARCHER_DATA_DIR="$HOME/.local/share/edge-ai-research/restored"
export RESEARCHER_MODELS_DIR="$PWD/data/models"
.venv/bin/researcher restore backups/research.zip
.venv/bin/researcher check --json
.venv/bin/researcher prepare-models
.venv/bin/researcher index --rebuild
.venv/bin/researcher run
```

确认检查结果中 `integrity` 为 `ok`。服务启动前，`runtime.status` 显示 `unavailable` 属于正常情况。恢复后自动更新暂停，请补填缺失的密钥、重新测试模型连接并检查定时任务。

这里的 `export` 仅影响当前终端和它启动的进程。要继续使用新目录，在新终端重新设置这些变量，或在当前终端停止前台服务后按 [后台运行](#后台运行) 重新安装并启动服务。

## 数据升级

先在 [健康检查](http://127.0.0.1:8765/health) 查看当前数据库版本 `schema_version`，然后停止服务并保留原数据副本。

- **版本 15 至 17** 可先用 `backup` 保存升级前的数据库。更新项目和依赖后，运行 `.venv/bin/researcher check --json` 完成迁移，确认 `schema_version` 为 `18` 且 `integrity` 为 `ok`。
- **版本 14** 需要单独导入。假定原目录是 `data/`，请指定全新的目标目录。更早的版本需先用包含相应迁移脚本的旧程序将数据副本升级至版本 14。

```bash
export RESEARCHER_DATA_DIR="$HOME/.local/share/edge-ai-research/imported"
export RESEARCHER_MODELS_DIR="$PWD/data/models"
.venv/bin/researcher import-v14 "$PWD/data"
.venv/bin/researcher check --json
```

导入后在同一终端运行 `.venv/bin/researcher run`，重新配置 API 密钥，检查待核验的历史资料。按 [快速开始](../README.md#快速开始) 准备模型并重建索引，确认使用新目录后再启用自动更新。
