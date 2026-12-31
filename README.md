# edge-ai-research

跟踪端侧与边缘推理 AI 加速器的产品、软件、技术规格与客户采用情况。今日简报按内容首次完成核验并可供阅读的本地日期收录。LangGraph 提供按需深度研究，优先使用已归档原文，支持事件核验、定向研究和续问。

## 页面概览

### 前台工作台

- `/` 今日简报，`/updates` 行业动态与手动采集，`/events/{id}` 事件来源与深度核验。
- `/research` 探索研究与续问，`/map` 查看产业格局、生态下钻、设备拆解和生态矩阵，也可选择方案进行对比。
- `/evidence` 支持公开网址归档、手动录入公开摘录、原文版本查询和本地语义检索。从检索结果选中片段，可固定片段发起研究或将所属公开原文版本送入产业提取队列。
- `/tasks` 研究与采集任务，`/library` 可修订成果，`/personal` 私人批注，`/briefings` 按本地日期、标题或正文查询并下载每日简报、采集简报和专题简报。同日任务分别保留，使用私人批注的任务不进入简报下载列表。
- 在 `/research` 发起研究和续问时，可按编号固定文档、版本、产业档案或片段。研究会话列出实际读取的片段、引用和未覆盖项。会话与任务详情支持独立保存、选择专题和下载 Markdown。使用过私人批注的任务默认仅导出来源，附带批注与回答需明确确认。

### 后台运营台

- `/admin/sources` 信源配置、预览与启停，`/admin/funnel` 筛选诊断、人工评分与事件归属修正。
- `/admin/eval` SelectBench 开发集与留出集，`/settings` 模型、路由、额度和运行设置。

## 从关注到发布

1. 在 `/watchlist` 关注厂商或专题，也可从产业地图关注某个产品。添加关注或修改研究问题会登记一次联网发现任务。即使定时更新已关闭，联网模型验证通过且有可用额度时，后台仍会执行这次查找和相关采集。开启自动更新后，系统每周检查各个关注对象及行业新动向。连续三次采集失败会提前检查关联对象的信源。
2. 联网搜索用于查找入口。程序访问公开地址，核对实际响应、列表条目、技术内容与来源证明。已确认的 HTTPS 一手来源可以自动扩充，新站点须有两个独立站点提供链接，其中至少一个来自已确认的一手来源。GitHub 按仓库区分。媒体、社区和依据不足的入口交由人工确认。
3. 在 `/admin/sources` 输入网址可验证预览、关联关注对象、确认采集或拒绝。确认一手来源会将对应站点或仓库用于以后的来源验证。RSS、Atom、网页或 JSON 列表进入采集信源，固定资料页或 PDF 进入产业资料入口。停用、归档和拒绝的入口不会自动恢复。自定义选择器、推送和监控起点仍可在信源配置中设置。
4. 采集先根据标题和可用摘要预筛，在内存中读取原文。T1、T1.5、T2 共用 55 分门槛。研究相关性、新增内容、影响、证据、时效或适用性分别占 20、30、20、20、10 分。信源级别仅用于标注出处、判断一手来源和选择代表资料。动态需要可靠发布日期，时效为 14 天。技术资料和客户案例可按原文中的当前适用依据入选。没有可定位的引文或没有新增价值的内容无法通过。
5. `ingest_candidates` 和 `processing_runs` 记录候选、阶段、评分与原因。正文快照在审核通过后保存。核心结论单独核对，行业事实和适用的产品规格逐批提取、核验。中断时保留已核验批次以便继续。非关键字段异常进入待复核。原文版本、片段、证据、事实、事件和首次可用时间在同一业务事务中提交，全文与向量索引在提交前写入。搜索结果仅提供候选链接，研究工具读取原文后执行相同检查。手动归档可单独保留原始资料，人工录入的事件须确认依据后才公开。
6. `discoveries` 按首次可用时间记录新发现。简报同时展示原文日期，同一事件的重复报道和同一事实的重复证据不新增条目。行业动态默认按首次可用时间排列，也可按发布日期查看。热度仅统计有可靠日期的近期来源。已完成的历史内容不批量重评，升级本身不会新增今日发现。

## 产业地图

打开 `/map` 默认显示产业格局。顶部可搜索档案、切换四个视图或选择对比对象。

- **产业格局**（`view=sankey`）用桑基图展示芯片、模组与板卡、设备和行业的关系。默认显示独立 AI 加速器和端侧 AI SoC。选中芯片可查看下游设备，按类型、厂商或商业阶段统计。兼容验证、参考方案和已集成设备分别计数。选择「仅商业整机」时，整机还需有量产、销售或部署等商业采用依据。
- **生态下钻**（`view=drilldown`）与产业格局共用筛选条件。选中芯片后可查看全部关联案例，选中模组或设备后只显示对应型号的指标与案例。点击「全部模组与直载」回到芯片范围。
- **设备拆解**（`view=topology&entity=档案编号`）分别展示主控和 AI 加速组件，标明已装入的模组与仅通过兼容验证的模组。点击带有依据的指标或关系可查看引文、证据等级和原文片段。
- **生态矩阵**（`view=ecosystem`）可按软件与版本、模型、厂商查看支持关系。用 `entity` 定位档案。选择软件版本后显示所属软件，版本的适配依据按版本分别记录。
- **方案对比** 可通过顶部对比篮（优先推荐同类型产品）选择最多三项进入 `/map?view=compare`。规范指标词表归并中英日同义词，单元格保留原始参数和事实链接。物理、电气与接口等指标按单位和条件比较。算力、吞吐、延迟与负载能效还需精度、模型、批量、主机及功耗一致。
- **资料维护** 可添加公开链接、立即获取或设置定期检查，也可按具体问题联网检索。内置资料入口见 `industry/references.json`，默认手动检查。对象、角色词表与关系方向见 `industry/taxonomy.json`。补充术语会用于后续提取。
- **待复核** 分别列出归属不明的软件版本、同名系列、同一片段的组件变体及案例设备线索。线索可忽略、重新核对或依据原文补录关系。另列出证据不足、条件冲突和依据变化的事实。核对当前版本后可确认、驳回或更正。核验失败的提取结果可从异常记录进入原文补录。未建立当前关系的档案可从「待补充」继续研究。

### 数据处理

公开资料由 `station` 和 `knowledge` 归档为文档、版本和带编号片段，直接获取的资料还会保存原始快照。`industry_queue` 记录各版本的提取进度，已完成的批次不重复执行。使用个人批注的任务资料不进入公开产业图谱或简报。访问验证页、登录拦截页和纯导航页会标记失败。入口可登记同发布方替代链接。资料维护页按失败、等待和完成排列，同一状态中较新的版本排在前面。可单独筛选历史队列。

`atlas_jobs` 按版本与规则去重。常规提取完成后，对该版本原文中已有确认依据的产品执行 `industry/prompts/industry_specs.md` 规格提取规则。按档案编号区分型号、品牌、版本和形态，保留表头和相邻片段，按原文行号定位引文。每批另发核验请求，逐项核对证据。无效行单独记录可补录的异常，补录后自动关联事实并结案，可忽略或重新打开。提取与核验共用已验证的 `deep_write` 路由、任务限额和全局预算。定期检查、待处理正文、关注对象相关的待核实问题和历史正文在自动更新开启且队列空闲时调度。

已有公开原文可用 `atlas_jobs.enqueue(version=版本编号, specs_only=True)` 单独补提规格。`spec:` 规则单独记录进度，重复提交已完成的版本会返回原任务编号。失败后可从资料维护页继续未完成的批次。同一参数在相同条件下数值一致时补充证据，存在冲突时进入待复核。

`atlas` 检查引文、类别、方向、兼容依据和参数归属。对象按类别、名称、品牌和具体版本识别。缺少品牌时保留独立身份。裸版本号必须绑定软件档案。合并别名记录适用品牌与来源域名。事实、证据、修订分开保存于 `facts`、`fact_evidence`、`fact_revisions`。只有具有有效当前证据的已确认关系进入 `current_facts`，供地图、对比和研究检索使用。原文更新后，唯一匹配且关键上下文未变的引文自动关联新版本片段，保留原始依据和修订历史。失去全部依据的事实重新进入复核。人工修订优先于自动提取。

厂商名称和别名由数据库管理。可在厂商档案中登记其他语言的名称或简称。仅名称相似的厂商列入待复核，需人工确认。登记别名时，同名厂商归入当前主档案，品牌对应且类别、型号和版本一致的产品也会归并。已人工分离或确认独立的档案保留原身份。移除登记的别名不会自动撤销已完成的合并，可在对应主档案中单独分离。

地图先按证据等级和冲突状态筛选当前事实，再沿每个型号的安装关系查找具体组件和芯片。软件、任务、主控和采用案例必须在同一条路径上满足筛选条件。主控优先采用本层处理器的架构关系和规格，缺少本层主控和架构信息时再查询上一级。型号或系列能唯一确定芯片时，查询会保留对应的归属依据。同系列的其他型号、仅列为兼容的组件不会因此获得采用记录。

产业格局按家族汇总，展开后按具体型号区分已安装和兼容关系。卡片规格来自所展示的档案。软件版本只按有依据的归属关联软件。同名软件按厂商和档案区分，归属不明确时需核对。软件依赖和模型支持涉及版本时，返回的依据包含对应的发布或使用记录。

### 产业地图接口

以下路径均以 `/api/industry` 开头。查询使用 GET。

| 路径 | 用途和参数 |
| --- | --- |
| `/atlas` | 产业格局与生态下钻共用的芯片、模组、设备、案例和流向。可按 `chip_role`、`scope`、`evidence`、`task`、`software_id`、`stage`、`host` 和 `q` 筛选。设置 `include_pending=true` 可显示尚无下游关系的芯片。 |
| `/ecosystem` | 查询软件、模型、厂商和资料缺口，支持 `evidence` 和 `q`。软件版本的每项发布或使用依据见 `versions[].relations[]`。 |
| `/topology/{id}` | 读取产品、型号、系列或部署方案的主控、加速组件、上下游关系和指标依据，使用当前已发布事实。下游列表返回完整结果，图中只展示其中一部分。 |
| `/overview` | 统计档案、关系、事实、待复核和待补充数量。 |
| `/search` | 按 `q`、`kind`、`predicate`、`related_id`、`classification`、`grade`、`since` 和 `date_kind` 查找档案。用 `related_id` 指定关系的目标档案编号。用 `offset` 和 `limit` 分页。省略 `view` 搜索全部档案，`view=missing` 查找待补充档案，`view=compare` 查找可对比档案，可用 `prefer_kind` 优先列出同类对象。 |
| `/entities/{id}`、`/facts/{id}` | 查询档案及其关系，或按事实编号核对证据。普通关系和分组规格都通过 `facts` 列出依据编号。 |
| `/compare` | 重复传入 `id`，按选择顺序对比最多三个有当前事实的产品、软件、厂商或部署方案。地图和搜索中的 `comparable` 表示能否加入对比。 |

`software_id` 使用 `filter_options.software_groups[].items[].id` 中的软件档案编号。同名软件按各自的档案筛选。

- `devices[].paths[]` 列出具体设备、模组与芯片编号、是否兼容、关系事实编号和对应的案例编号。`component_ids` 从设备向芯片依次列出中间组件，直载芯片的 `module_id` 为空。
- `modules[].device_count` 统计下游设备家族数。`modules[].paths[]` 按芯片和具体模组列出下游设备型号数 `device_variant_count` 与案例编号。同一型号的多条安装依据只计一次。
- 案例的 `industry_ids` 保留全部已注明的行业。跨行业案例在各相关行业分别计数，总数按案例编号去重。

`chip_role` 可选 `discrete`（默认）、`all` 或 `host`。`scope` 可选 `all`（默认）、`integrated`、`hardware_and_scheme`、`commercial` 或 `compat`。`evidence` 默认为 `published`，`verified` 限定人工核对、客户或合作方确认的依据，`no_conflict` 排除冲突依据。已移除的视图和查询路径返回 404。地图、生态矩阵和档案搜索收到未定义的筛选参数时返回 422。

表单通过 POST 提交至 `/research`、`/reviews/{id}` 和 `/edits`，要求同源访问及 CSRF 令牌。登记或移除厂商别名时，`stamp` 必须与档案的 `updated_at` 一致。关注或取消关注时可发送 `Accept: application/json` 获取更新后的状态。

## 数据库升级与导入

当前结构版本为 18。空数据库的 SQLite `user_version` 为 0，先用 `015_industry.sql` 建立完整结构，再依次执行 016、017、018。已有版本 15 至 17 只执行后续脚本。升级前停止写入并备份，升级后运行 `researcher check --json` 核对版本、完整性和外键。

`current_facts` 保留有当前证据的原始事实。`spec_groups` 和 `spec_group_members` 按主档案、规格字段、适用条件和规范值关联等价规格，`display_facts` 供列表、档案和对比读取。地图按筛选后的当前事实计算关系和证据编号。内存速率、安装位置和封装方式分别关联原始证据。不同型号、版本、条件和数值分别保留，可疑冲突进入复核。原始编号、人工修订和来源链接仍可追溯。证据、版本或档案变化时自动更新相关分组。

### 从版本 14 转换数据

版本 14 与新结构的实体、事实和证据模型不同，需要单独转换。版本 1 至 13 请先用包含旧迁移脚本的程序将数据副本升级至 14。保留原目录，将 `RESEARCHER_DATA_DIR` 指向一个全新的空目录。在仓库根目录执行以下命令，按实际目录设置来源和模型路径。

```bash
export RESEARCHER_DATA_DIR="$PWD/data-imported"
export RESEARCHER_MODELS_DIR="$PWD/data/models"
.venv/bin/researcher import-v14 "$PWD/data"
.venv/bin/researcher check
.venv/bin/researcher index --rebuild
.venv/bin/researcher run
```

导入命令只读打开来源数据库，在独立目录转换快照，检查记录数量、外键和完整性。检查通过后才启用目标目录，转换失败可以重试。原文、版本、会话、事件、批注和关注信息保留。以前的产品记录归入产品系列，未核验的关系和参数只保留为历史候选。知识和判断标记为待核实。仅当前公开正文进入历史队列。自动更新及专题定时任务在导入后暂停，API 密钥需单独配置。确认新目录和模型配置后再启用自动更新。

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
- **运行档位**　极省、均衡和深度分别最多检索 6、12、20 个网页。均衡是默认档位。极省和均衡使用规则模板生成简报，深度档位可用模型润色，用户可在高级设置中调整。
- **五个模型槽位**　`prefilter` 预筛、`score` 评分、`cluster` 摘要与聚簇、`deep_plan` 深研规划、`deep_write` 深研撰写与核验。档位优先使用已验证的对应层级模型。高级设置可单独覆盖每个槽位。设置页先使用缓存，随后异步加载 `/api/cli/catalog`。CLI 在仓库和数据目录外的 `~/.cache/researcher-cli/` 中使用独立工作目录。请求结果为 `unknown` 时暂停自动重试，核对计费后可在 `/admin/funnel` 确认继续。在 `/admin/eval` 可用开发集或留出集，对比预筛与评分的准确率、Token 和估算费用。
- **费用红线**　高级设置可填写每日与每月总费用红线，按配置时区的自然日和自然月统计。可在模型配置中填写 Token 与搜索单价。发送前按预估费用预留，收到回执后更新账本。触及费用红线或请求上限时，深研保存已有草稿并标记原因。定时专题研究每日共享 8、16 或 24 次调用配额，重试占用配额，任务超时后释放执行资格。
- **时效与复用**　空正文、跳转链接、过短或已发布的重复内容跳过评分。内容 SHA-256 用于复用向量与摘要。聚簇和深研先用本地检索取得相关事件。专题整理与事件核验在底层证据版本未变化时复用已有结果。
- **深研与批注**　定时研究使用本地归档，符合条件的手动深研可按需联网。个人批注仅在本轮勾选后进入模型上下文，使用批注的结果独立保存，公开证据和专题判断使用公开资料。

## 代码目录

- `researcher/db.py` 管理初始化、迁移与校验，`runtime.py` 计算构建标识并检查 Worker 心跳，`task_state.py` 管理任务完成、取消和重启恢复，`listing.py` 提供服务端分页。
- `researcher/ingest/` 负责信源、筛选、聚簇与简报，`document_text.py` 提取正文与共享表格单元格，`knowledge.py` 负责归档、索引和检索，`archive.py` 提供资料操作与成果导出。
- `researcher/atlas*.py` 负责产业事实、队列、地图查询和治理，`research.py` 与 `research_engine.py` 管理研究任务与工具调用。行业配置、指标词表和提示词在 `industry/`。
- `researcher/templates/` 与 `researcher/static/` 为 Web 页面模板、脚本和样式。

## 后台服务、备份与测试

### 后台服务

```bash
.venv/bin/researcher install-services
systemctl --user enable --now researcher-web researcher-worker
systemctl --user status researcher-web researcher-worker
```

Web 与 worker 独立运行。升级代码或模板后执行 `systemctl --user restart researcher-web researcher-worker`，使两个进程使用同一版本。`/health` 显示 Web 构建版本、数据库迁移版本和 worker 心跳，`/ready` 同时校验心跳、Web 与 Worker 构建标识及数据库版本，未就绪时返回 HTTP 503。任务错误可在任务详情与 `data/worker.log` 查看。

### 备份与恢复

```bash
mkdir -p backups
.venv/bin/researcher backup backups/research.zip
systemctl --user stop researcher-web researcher-worker
.venv/bin/researcher restore backups/research.zip --replace
.venv/bin/researcher check --json
.venv/bin/researcher index --rebuild
systemctl --user start researcher-web researcher-worker
```

备份目标须为新文件。备份命令只读复制版本 15 至 18 的数据库，保留升级前的结构。默认省略 API 密钥，`--include-secrets` 可将其一并备份。格式 4 的清单逐文件记录 SHA-256。恢复时先在独立目录核对摘要、迁移和校验数据库，再替换目标文件。格式 3 仅支持数据库版本 15，因缺少 SHA-256 清单，请只恢复来源可信的旧备份。不含密钥的备份会清空目标 `secrets.json`，恢复后需重新配置密钥并验证模型连接。检查自动调度后再启动后台服务。

### 测试

```bash
mkdir -p .work
TMPDIR="$PWD/.work" HF_HUB_OFFLINE=1 RESEARCHER_MODELS_DIR="$PWD/data/models" \
  .venv/bin/python -m pytest -p no:cacheprovider --basetemp=.work/pytest -ra
.venv/bin/python tests/browser_check.py
```

测试使用 `.work/` 中的独立数据目录。pytest 需要 OpenSSL、已缓存的 BGE-M3 和 bge-reranker-v2-m3。使用自定义模型目录时，将 `RESEARCHER_MODELS_DIR` 和 `RESEARCHER_TEST_MODELS_DIR` 指向该目录。浏览器验收默认使用 `/usr/bin/google-chrome`，可用 `RESEARCHER_CHROME` 指定可执行文件。

产业资料验收使用 `.work/` 内已有的独立数据目录。以下示例假设已在该目录完成导入、索引和 CodeBuddy CLI 验证。`live_industry.py` 会访问外部网站、消耗模型调用额度并保存结果。`industry_check.py` 需要至少五份使用当前规则完成规格提取的原文，检查规格归属、引文、进度和任务复用，再用 Chrome 验证四个地图视图、筛选、缩放、原文定位和方案对比。若隔离库只有历史提取结果，可加 `--pages-only` 单独验证页面交互。

```bash
RESEARCHER_DATA_DIR="$PWD/.work/industry-check" PYTHONPATH="$PWD" \
  .venv/bin/python tests/live_industry.py "Radxa 兼容" "ROCK 5B" Firefly SystemK "DEEPX 产品目录"
RESEARCHER_DATA_DIR="$PWD/.work/industry-check" PYTHONPATH="$PWD" \
  .venv/bin/python tests/industry_check.py
```

第三方组件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
