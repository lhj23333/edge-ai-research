<h1 align="center">
  <img src="researcher/static/favicon.svg" width="56" height="56" alt=""><br>
  Edge AI Research
</h1>

<p align="center">
  <strong>面向端侧 AI 加速器的本地研究工作台</strong><br>
  跟踪行业动态，比较部署方案，回到原文核对产品规格和应用案例。
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> ·
  <a href="#功能预览">功能预览</a> ·
  <a href="docs/deployment.md">部署与维护</a>
</p>

[![产业地图中选中 Luma N8 后，相关模组、整机和应用行业依次高亮](docs/images/industry-map.png)](docs/images/industry-map.png)

**产业地图** · 从示例芯片 Luma N8 出发，沿连线查看它用在哪些模组、整机和行业中。

## 功能预览

截图使用独立演示库，图中的厂商、型号、参数和案例均为示例。点击图片可查看原图。

| 今日简报 | 设备组成 |
| :--- | :--- |
| [![今日简报中的工控机发布和 SDK 更新](docs/images/daily-briefing.png)](docs/images/daily-briefing.png) | [![Edge 32 的主控、加速模组与工业质检案例](docs/images/device-topology.png)](docs/images/device-topology.png) |
| 追踪新品发布和软件更新的影响。 | 查看装机配置，最多对比三款产品。 |
| **模型适配** | **探索研究** |
| [![六款芯片对五个 AI 模型的支持情况和可用工具链](docs/images/model-support.png)](docs/images/model-support.png) | [![提出四路工业相机的设备选型问题，指定研究用途和完成标准](docs/images/research.png)](docs/images/research.png) |
| 查找支持指定模型的芯片和工具链。 | 指定资料，连续追问并导出报告。 |

## 快速开始

需要 Linux、Git 和 Python 3.10 及以上版本（含 `venv`）。以下步骤已在 Python 3.10 上验证。首次安装需下载数 GB 的[依赖](requirements.lock)。

### 1. 启动网站

```bash
git clone https://github.com/lhj23333/edge-ai-research.git
cd edge-ai-research
python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/researcher run
```

打开 [http://127.0.0.1:8765](http://127.0.0.1:8765)。`run` 同时启动网站和后台任务服务，仅供本机访问。首次打开时还没有采集记录，内置信源默认停用。

### 2. 准备本地检索

默认使用 `cuda:0`。使用 CPU 时，先打开 [研究与知识积累](http://127.0.0.1:8765/settings#research)，展开「本地知识检索模型」，将「执行设备」改为 `cpu`，点击「保存研究设置」。

回到终端，按 `Ctrl+C` 停止服务，再依次运行以下命令。首次准备会下载语义检索和排序模型。

```bash
.venv/bin/researcher prepare-models
.venv/bin/researcher index --rebuild
.venv/bin/researcher run
```

**先体验本地检索** · 在 [证据管理](http://127.0.0.1:8765/evidence) 填写公开网址和摘录，点击「保存公开摘录」。返回证据管理，输入关键词并点击「检索原文片段」。检索结果可导出为 Markdown，全程无需配置云端 API。

### 3. 采集行业动态

1. 在 [模型与运行设置](http://127.0.0.1:8765/settings) 配置云端 API 或已登录的本机 CLI，点击「测试连接」。调用模型可能向服务商发送资料并产生费用。
2. 在 [信源管理](http://127.0.0.1:8765/admin/sources) 选择一个内置信源，点击「预览前 20 条」，确认后勾选「启用此信源」并保存。
3. 在 [行业动态](http://127.0.0.1:8765/updates) 点击「采集启用信源」，从 [任务记录](http://127.0.0.1:8765/tasks) 查看进度。完成后回到 [今日简报](http://127.0.0.1:8765/) 查看新入选的事件。

## 部署与维护

[模型接入](docs/deployment.md#模型接入) · [后台运行](docs/deployment.md#后台运行) · [备份与恢复](docs/deployment.md#备份与恢复) · [数据升级](docs/deployment.md#数据升级)

[第三方组件声明](THIRD_PARTY_NOTICES.md)
