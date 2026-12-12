# edge-ai-research

端侧与边缘推理 AI 加速器的确定性情报雷达，按已启用信源、发布日期和筛选规则生成行业动态与每日简报。LangGraph 提供按需深度研究，优先使用已归档原文，支持事件核验、定向研究和续问。

## 页面概览

### 前台工作台

- `/` 今日简报，`/updates` 行业动态与手动采集，`/events/{id}` 事件来源与深度核验。
- `/research` 探索研究与续问，`/map` 产业全景、技术部署、厂商生态、市场采用与同类方案对比。
- `/evidence` 原文与证据，`/personal` 个人批注、成果与历史简报。

### 后台运营台

- `/admin/sources` 信源配置、预览与启停，`/admin/funnel` 筛选诊断、人工评分与事件归属修正。
- `/admin/eval` SelectBench 开发集与留出集，`/settings` 模型、路由、额度和运行设置。

## 产业地图

打开 `/map` 默认显示产业全景。画布从左向右排列厂商、计算、板卡、系统和市场，软件与模型单独排列在下方。左侧目录可显示或隐藏图层，顶部可搜索档案、筛选证据、切换视角。滚轮缩放或使用右下角按钮，可依次查看全局总览、产业分布、产品关系和详细信息。按住画布拖动，或点击缩略图移动视野。

单击节点查看概览、上下游、规格与适配、证据与动态。双击节点或从搜索结果进入局部网络，通过节点上的加减号和关系分组展开或收起。手动展开状态随缩放保留。点击连线查看对应事实、引文和文档版本。按 Esc 关闭详情或退出聚焦，使用「返回上一步」恢复画布位置、缩放和分支。数量仅反映已收录资料的规模。

- **技术部署** 区分芯片、核心板、单板计算机、主板、载板、加速模组、加速卡、开发套件、整机和部署方案。单独保存组件数量、接口、计算职责、软件依赖和版本。主板兼容清单需要明确的验证等级。连续的供应和采用路径只展示有证据的各段关系。
- **厂商生态** 支持同一组织承担多个角色。可按产业角色筛选，沿具体产品继续查看部署和下游应用。
- **市场采用** 以具名项目、整机和场景为入口，区分参与方、采用产品、终端类型、行业、业务场景、AI 任务和商业阶段。联合开发、技术验证、产品集成和量产分别记录。
- **共同关系** 按住 Shift 选择两到三个对象，或通过「加入对比」搜索同类对象。可以筛选共同、部分共有和独有关联。共同平台无法证明产品可直接替换。对同一形态的产品或部署方案还可以打开「方案对比」。模型、精度、批量、系统与功耗等条件完整且一致时才标记为条件一致。
- **资料维护** 可添加公开链接、立即获取或设置定期检查，也可按具体问题联网检索。内置资料入口见 `industry/references.json`，默认手动检查。对象、角色词表与关系方向见 `industry/taxonomy.json`。补充术语会用于后续提取。
- **待复核** 列出证据不足、条件冲突和依据变化的事实。核对当前版本后可确认、驳回或更正。更正时原记录和修订理由保留在本地。核验失败的提取结果可从异常记录进入原文补录。未建立当前关系的档案可从「待补充」继续研究。

### 数据处理

公开资料由 `station` 和 `knowledge` 归档为文档、版本和带编号片段，直接获取的资料还会保存原始快照。采集和研究取得的正文进入 SQLite 的 `industry_queue`。使用个人批注的任务资料不进入自动提取。自动更新关闭时，可在资料维护页手动处理队列。

`atlas_jobs` 按版本与规则去重，按片段批次提取，再发起独立的逐条核验请求。提取和核验使用已验证的 `deep_write` 路由，计入任务和全局预算。定期检查、待处理正文、关注对象相关的待核实问题和历史正文在自动更新开启且队列空闲时调度。任务保留已完成批次的位置，失败后可在资料维护页继续。

`atlas` 检查引文、类别、方向、兼容依据和参数归属。对象按类别、名称、品牌和具体版本识别。事实、证据、修订分开保存于 `facts`、`fact_evidence`、`fact_revisions`。只有具有有效当前证据的已确认关系进入 `current_facts`，供地图、对比和研究检索使用。原文更新或证据被驳回时，失去全部依据的事实重新进入复核。人工修订优先于自动提取。

厂商中英文名称来自 `industry/taxonomy.json` 的 `vendor_aliases` 和已登记别名。初始化已有数据库时，系统将已知别名对应的厂商以及同品牌、同类别、同型号、同版本的重复档案关联到主档案，保留原始事实、证据及合并记录。可在主档案中分离别名。品牌或版本信息不全的同名档案可从「管理」进入「待复核」，核对后确认独立身份或在档案中合并。规格显示在对象属性中。

`/api/industry/network` 接受只读 POST 查询。传入空 JSON 对象获取全局聚合，可用 `view`、`level`（0 至 3）、`kinds` 和 `hidden` 控制视角、缩放级别、分类展开与隐藏图层。指定 `center` 获取局部网络，`branches` 按档案编号和分组名称记录展开状态。GET `/api/industry/branch?center=档案编号` 获取档案与关系分组，GET `/api/industry/common` 接受重复的 `id` 参数及可选的 `category`、`scope`。聚合连线的 `facts` 保存对应事实编号。

其他查询包括 `overview`、`search`、`graph`、`paths`、`deployments`、`vendors`、`adoptions`、`entities/{id}`、`facts/{id}` 和 `compare`。表单写入使用 `research`、`reviews/{id}` 与 `edits`，要求同源访问及 CSRF 令牌。

## 从版本 14 转换数据

版本 15 使用独立的 SQLite 结构。将 `RESEARCHER_DATA_DIR` 指向一个全新的空目录，保留原目录。在仓库根目录执行以下命令，按实际目录设置来源和模型路径。

```bash
export RESEARCHER_DATA_DIR="$PWD/data-industry"
export RESEARCHER_MODELS_DIR="$PWD/data/models"
.venv/bin/researcher import-v14 "$PWD/data"
.venv/bin/researcher check
.venv/bin/researcher index --rebuild
.venv/bin/researcher run
```

导入命令只读打开来源数据库，用一致性快照转换，检查记录数量、外键和完整性。原文、版本、会话、事件、批注和关注信息保留。以前的产品记录归入产品系列，未核验的关系和参数只保留为历史候选。知识和判断标记为待核实。仅当前公开正文进入历史队列。自动更新及专题定时任务在导入后暂停，API 密钥需单独配置。确认新目录和模型配置后再启用自动更新。备份格式为版本 3。

## 快速开始

在 Linux 和 Python 3.10+ 环境中，从仓库根目录执行。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/researcher prepare-models
.venv/bin/researcher index --rebuild
.venv/bin/researcher run
```

本地模型默认使用 `cuda:0`。使用 CPU 时，先启动应用，在 `/settings` 将设备设为 `cpu`，再准备模型并重建索引。

打开 `http://127.0.0.1:8765`，在 `/settings` 保存并验证模型配置，在 `/admin/sources` 预览并启用信源，再到 `/updates` 触发采集。内置信源默认停用。

## 配置与关键机制

- **数据与模型**　`RESEARCHER_DATA_DIR` 默认 `data/`，`RESEARCHER_MODELS_DIR` 默认数据目录下的 `models/`。`RESEARCHER_INDUSTRY_DIR` 可指定行业配置目录。文档索引使用 FTS5、BGE-M3 和 sqlite-vec，检索使用 bge-reranker-v2-m3 重排。
- **运行档位**　极省、均衡和深度分别最多检索 4、10、20 个网页，最多审阅 1、2、3 轮。均衡是默认档位。极省和均衡使用规则模板生成简报，深度档位可用模型润色，用户可在高级设置中调整。
- **模型槽位**　`prefilter` 预筛、`score` 评分、`cluster` 摘要与聚簇、`deep_plan` 深研规划、`deep_write` 深研撰写与核验。档位优先使用已验证的对应层级模型。高级设置可单独覆盖每个槽位。在 `/admin/eval` 可用开发集或留出集，对比预筛与评分的准确率、Token 和估算费用。
- **费用红线**　高级设置可填写每日与每月总费用红线，按配置时区的自然日和自然月统计。可在模型配置中填写 Token 与搜索单价。发送前按预估费用预留，收到回执后更新账本。触及红线或审阅上限时，深研保存已有草稿并标记原因。定时专题研究每日共享 8、16 或 24 次调用配额，重试占用配额，任务超时后释放执行资格。
- **时效与复用**　缺少有效发布日期的资料暂缓公开，空正文、跳转链接、过短或重复内容跳过评分。内容 SHA-256 用于复用向量与摘要。聚簇和深研先用本地检索取得相关事件。专题整理与事件核验在底层证据版本未变化时复用已有结果。
- **深研与批注**　定时研究使用本地归档，符合条件的手动深研可按需联网。个人批注仅在本轮勾选后进入模型上下文，使用批注的结果独立保存，公开证据和专题判断使用公开资料。

## 后台服务、备份与测试

### 后台服务

```bash
.venv/bin/researcher install-services
systemctl --user enable --now researcher-web researcher-worker
systemctl --user status researcher-web researcher-worker
```

Web 与 worker 独立运行。升级代码或模板后执行 `systemctl --user restart researcher-web researcher-worker`，使两个进程使用同一版本。`/health` 显示 Web 构建版本、数据库迁移版本和 worker 心跳，任务错误可在任务详情与 `data/worker.log` 查看。

### 备份与恢复

```bash
mkdir -p backups
.venv/bin/researcher backup backups/research.zip
systemctl --user stop researcher-web researcher-worker
.venv/bin/researcher restore backups/research.zip --replace
.venv/bin/researcher check
.venv/bin/researcher index --rebuild
systemctl --user start researcher-web researcher-worker
```

备份目标须为新文件。备份默认省略 API 密钥，`--include-secrets` 可将其一并备份。恢复后检查模型连接与自动调度。

### 测试

```bash
mkdir -p .work
TMPDIR="$PWD/.work" HF_HUB_OFFLINE=1 RESEARCHER_MODELS_DIR="$PWD/data/models" \
  .venv/bin/python -m pytest -p no:cacheprovider -ra
.venv/bin/python tests/browser_check.py
```

测试使用 `.work/` 中的独立数据目录。pytest 需要 OpenSSL 和已缓存的 BGE-M3。使用自定义模型目录时，将 `RESEARCHER_MODELS_DIR` 和 `RESEARCHER_TEST_MODELS_DIR` 指向该目录。浏览器验收默认使用 `/usr/bin/google-chrome`，可用 `RESEARCHER_CHROME` 指定可执行文件。

真实资料验收在 `.work/` 内的独立数据目录运行。`live_industry.py` 在完成导入、索引和 CodeBuddy CLI 验证后获取资料，会访问外部网站、消耗模型调用额度并在隔离库中保存结果。已有对应资料的验收库副本可以单独运行 `industry_check.py`。浏览器检查会核对 ROCK 5B 的组件和兼容清单，必要时依据原文更正多余的接口条件，并检查语义缩放、连续展开、共同关系、Firefly 组件和 SystemK 采用路径。

```bash
PYTHONPATH="$PWD" .venv/bin/python tests/live_industry.py "Radxa 兼容" "ROCK 5B" Firefly SystemK
PYTHONPATH="$PWD" .venv/bin/python tests/industry_check.py
```

第三方组件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
