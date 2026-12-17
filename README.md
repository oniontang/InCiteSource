<p align="center">
  <img src="assets/logo-256.png" width="72" height="72" alt="InCiteSource logo" />
</p>

# InCiteSource

> **InCiteSource 虚实未来 -【引据回源】**
>
> **引** = 有出处的引用
> **据** = 凭据、可核对的依据
>
> 访问留痕、变更快照、双 Agent 治理（纲目 / 编修）

把本地 PDF、扫描件、Word 与 Markdown 组织成一座可被 Agent 调用的图书馆：每个切片对齐到文档小节，每个小节对齐到 PDF 物理页，检索结果能直接回到原文页码。

适用于必须「引原文、标页码」的场景：标准、法规、合同、专利、检测报告、审计底稿。

---

## 为什么

通用 RAG 方案落到规范文档上，通常会遇到三个问题：

| 问题                  | 后果                       | 本项目的做法                                       |
| --------------------- | -------------------------- | -------------------------------------------------- |
| 向量检索给不出页码    | 引用无法核对，交付物不可用 | 先重建目录树，切片天然携带章节路径与物理页         |
| 定长切片把一节拆散    | 上下文断裂，跨节污染       | 先按标题边界切段，再在段内按长度切分               |
| AI 直接改库、不可回滚 | 改坏了无法追溯             | 派生层只接受提案，写前快照、写后复测、变差自动回滚 |

## 架构

![InCiteSource 系统架构](assets/architecture.svg)

五层单向依赖：

- **接入层**：`incite-web`（FastAPI，70 个接口）与 `incite-mcp`（默认 14 工具）共享同一套领域服务；外部部署时由反向代理终止 TLS 并注入身份。
- **核心能力**：入库流水线、检索与引用、治理与双 Agent。三者只读写派生层，原始文件永远只读。
- **存储与模型**：SQLite + FTS5 是唯一必需依赖；私有 LLM 与私有 OCR 为可选，未配置时自动走确定性路径。
- **横切基线**：加密备份、目录限权、监控告警、审计留痕。

## 核心设计

### 结构优先：先建目录树，再切片

目录树来自四个通道，按可靠性级联：Word 标题样式 → 印刷目录页 → PDF 书签 → Markdown 标题。规则结果可疑时（根节点过少、根乱序、校验报错），才让 LLM 出备选提案，并用法则化的分数逐项比较，输了保留规则树。

切片跟着目录走：逐页按阅读顺序遍历版面块，遇到能匹配上目录条目的标题就切段，同页多节也能正确归属；段内再按 1200 字切分、重叠 100 字。

### 页码即引用：印刷页 → 物理页

规范文档常见「罗马数字前置页 + 阿拉伯数字正文」和 `3-12` 这类章节页码。做法是收集每个页码标签在全文的所有读数，取与全文主流偏移一致的那个；解释不了的读数直接留空，交给标题匹配兜底，绝不外推。

阅读接口因此能返回 `pdf_page_start / pdf_page_end` 与引用置信度：

| 置信度 | 含义                                   |
| ------ | -------------------------------------- |
| `high` | 该节有直接归属切片                     |
| `page` | 调用方按页范围读取                     |
| `low`  | 无归属切片，按页码兜底，内容可能不完整 |

### 确定性检索：打分之前先路由

顺序固定，每一步都可能短路返回：

```
查询归一化 → 文档号路由 → 章节号路由（命中即返回）
           → 标题通道 → BM25（title/heading/body 权重 3:2:1）
           → 去重、正文优先、单文档限流 → 引用
```

这让 `8.3` 命中「8.3 考核指标」而不是 BM25 噪声，让标准号定位到那一篇文档而不是全库相似条款。没有 embedding、没有 reranker，也不假装有：请求 `semantic` / `hybrid` 时会返回 `degraded=true` 并说明原因。

### 派生层治理：提案、快照、复测、回滚

三层写入规则：原文层永不修改；派生层只能经提案修改；记录层只追加。

- 低风险操作（合并切片、短切片清理、补关键词）校验后自动落地；
- 改页码、改目录结构只出提案，等人工批准；
- 每次写入前存快照，写入后复测，指标变差自动回滚；
- 每个动作记一条 outcome，作为后续策略排序的依据。

### MCP：给 Agent 的是带地址的工具面

不替 Agent 判断，只提供可定位的工具：`search` 给章节与页码，`read_section` 给原文与置信度，`mark_used` 记录实际采用，`add_note` 留下交接，`propose_ops` 提交修正。握手自报的名称记为作者，服务端分配的会话 ID 记为来源，二者一起落库。

## 界面

| 知识库列表：页数、节点数、切片数与覆盖率 | 目录树：章节节点、物理页、来源与置信度 |
| ---------------------------------------- | -------------------------------------- |
| ![知识库列表](assets/library.png)        | ![目录树与页码](assets/doc-toc.png)    |

| 跨文档检索：章节路径、页码与分值 | 正文与切片复核：锚点、勘误与手记 |
| -------------------------------- | -------------------------------- |
| ![检索结果](assets/search.png)   | ![正文阅读](assets/doc-read.png) |

截图为演示语料（虚构示例文档），非真实业务数据。

## 工作流程

入库（离线批处理，可断点续跑）：

```
提交任务 → 解析（文本层 / DOCX 直读 / OCR 降级）
        → 重建目录树（多通道级联 + 确定性仲裁）
        → 按标题切段、按长度切分
        → 写入 FTS5 索引与图表资源
        → 落基线，可回滚
```

检索（在线，毫秒级）：

```
归一化 → 路由 → BM25 → 重排 → read_section
```

## 快速开始

```bash
# 从源码安装
pip install -e ".[dev]"

# 建库
incite init

# 入库
incite ingest path/to/document.pdf

# 章节号直达检索
incite search "8.3" --top 5

# 启动 Web（默认 http://127.0.0.1:8791）
incite-web
```

三个入口：

| 命令         | 作用                                       |
| ------------ | ------------------------------------------ |
| `incite`     | CLI：初始化、入库、检索、巡检、备份        |
| `incite-mcp` | MCP Server（stdio 或内网 streamable-http） |
| `incite-web` | Web 界面与 HTTP API                        |

不安装也可以直接从仓库运行：

```bash
uvx --from git+https://github.com/oniontang/InCiteSource incite-mcp
```

## 配置

配置来自环境变量或项目根目录的 `.env`：

| 变量                                          | 默认值           | 说明                                       |
| --------------------------------------------- | ---------------- | ------------------------------------------ |
| `INCITE_DB_PATH`                              | `data/incite.db` | SQLite 数据库路径                          |
| `INCITE_DATA_DIR`                             | `data`           | 原文、OCR 缓存、图片资源、快照目录         |
| `INCITE_TOOLS`                                | `default`        | MCP 工具面：`default`（14）或 `full`（47） |
| `INCITE_MAX_CHUNK_CHARS`                      | `1200`           | 切片最大字符数                             |
| `INCITE_CHUNK_OVERLAP`                        | `100`            | 相邻切片重叠字符数                         |
| `INCITE_INGEST_CONCURRENCY`                   | `2`              | 单机并行解析数                             |
| `INCITE_INGEST_ROOTS`                         | 空               | 允许入库的额外根目录                       |
| `INCITE_ALLOW_NONLOCAL`                       | `false`          | 是否允许绑定非本机地址（服务无登录，慎用） |
| `INCITE_OCR_PROVIDER`                         | `paddle`         | `paddle` / `mistral` / `mineru` / `azure`  |
| `INCITE_OCR_ALLOW_PRIVATE_HOSTS`              | `false`          | 允许自建 OCR 使用内网地址与 http           |
| `INCITE_LLM_BASE_URL` / `_API_KEY` / `_MODEL` | 空               | OpenAI 兼容端点，留空则不启用 LLM 能力     |
| `INCITE_SEARCH_SYNONYMS`                      | 空               | 查询同义词表（JSON），用于跨语言或领域别名 |

模型端点与 OCR 端点也可以在 Web 的「设置」页维护，密钥只存在服务端，接口不回显明文。

## MCP 工具

默认暴露 14 个：

```
library_overview  list_documents  get_document  get_toc  search  read_section
mark_used  add_note  note_update  activity_write  propose_ops
ingest_path  ingest_paths  get_ingest
```

`full` 档位（`INCITE_TOOLS=full`）额外放出页面块、切片复核、质量信号、相似文档、LLM 目录对照等审阅类工具，合计 47 个。

## 目录结构

```
app/
  api/          FastAPI 请求模型、数据库依赖、服务生命周期与中间件
    routes/     按业务分组的 HTTP 路由，注册顺序见 __init__.py
  services/     文档读写、入库提交、检索反馈、人工治理
  mcp/          按业务分组的工具、会话管理与调用记录
  ingest/       解析、目录重建、切片、索引、任务调度
  index/        索引写入、检索与阅读
  activity/     任务、活动、笔记、勘误、经验与检索反馈
  migrations/   SQLite 版本登记、旧库升级和可重复的数据修复
  node_identity.py  生成稳定目录节点 ID 并解析历史别名
  curation/     提案、校验、快照、复测、回滚
  agent/        内置 Agent 循环与外部会话归并
  ocr/          OCR provider 适配、缓存、出站守卫
  llm/          OpenAI 兼容客户端与端点管理
  web_api.py    Web 应用组装、静态前端托管与启动入口
  mcp_server.py MCP 工具注册、模式选择与启动入口
web/            前端源码（Vue 3 + Vite）
assets/         架构图与界面截图
tests/          单元与集成测试
```

新增 HTTP 接口时，将请求模型放在 `app/api/schemas.py`，在对应的 `routes/` 模块中处理 HTTP 参数与响应。新增路由模块需在 `app/api/routes/__init__.py` 注册。固定路径应先于同级动态路径注册，例如 `/api/documents/search` 应先于 `/api/documents/{doc_id}`。

Web 和 MCP 共用 `services/ingest.py` 的文件校验与入队逻辑，以及 `services/search.py` 的检索与使用记录逻辑。MCP 在入队前检查允许访问的本地目录，Web 负责接收上传流。人工审批、撤回治理修改与基线恢复由 `services/curation.py` 管理事务。

新增内置 MCP 工具时，在 `app/mcp/` 对应业务模块中实现，再按展示顺序加入 `app/mcp_server.py` 的 `_HANDLERS`。完整模式和内置控制台会加载全部工具，默认模式只加载其中列入 `DEFAULT_TOOLS` 的工具。会话与数据库连接由 `mcp/runtime.py` 管理，外部调用记录由 `mcp/observation.py` 处理。

入库由 `ingest/pipeline.py` 编排。`formats.py` 判断格式与解析方式，`state.py` 负责查重和状态更新，`runtime.py` 使用本次任务选定的数据库引擎读取模型配置。`parsing.py` 和 `text_sources.py` 解析内容，`media.py` 处理图片资源。`indexing.py` 在写事务外准备索引，随后在事务内写入。强制重新入库时，`publication.py` 暂存新文件，发布失败时恢复原文件。

### 数据库生命周期

CLI 和治理命令使用 `app.db.open_database()` 管理数据库，在初始化失败、执行报错和正常退出时都会释放连接池。Web 从应用实例取得引擎。MCP 在每个服务生命周期内按数据库路径复用连接池，单独调用工具时会在调用结束后释放连接。内置控制台继续使用调用方提供的会话。

直接调用 Python 入库、重建索引或图片回填接口时，将原来的 `set_engine(engine)` 改为向每个调用传入关键字参数 `engine=engine`。多库场景下也要传入对应的 `settings`，保证文件缓存目录与数据库匹配。例如，在异步函数中可以这样入库并重建索引。

```python
from app.db import open_database
from app.ingest.pipeline import ingest_path
from app.ingest.reindex import reindex_document

async def ingest_and_reindex(path, settings):
    async with open_database(settings.incite_db_path) as engine:
        doc_id = await ingest_path(path, settings=settings, engine=engine)
        await reindex_document(doc_id, settings, engine=engine)
        return doc_id
```

### SQLite 升级与排查

新库和没有版本记录的旧库在首次启动时自动升级。版本 1 创建缺失表和全文索引，补齐旧版字段。版本 2 补齐笔记、会话等查询索引，并为文档类型回填建立部分索引。可以在 SQLite 中查看升级记录。

```sql
SELECT version, name, applied_at FROM schema_migrations ORDER BY version;
```

数据库已是最新版本且没有待修复数据时，升级检查只读。需要升级时，进程先取得 SQLite 写锁，再次核对历史，把本批变更与版本记录放在同一个事务内。失败会回滚本批操作，排除报错原因后重新启动即可。版本超前、编号中断或名称不匹配时，改用对应版本的程序打开数据库。请保留版本记录，升级前可用 SQLite 备份功能留存副本。当前没有自动降级功能。

外部导入旧表引起 SQLite 结构版本变化时，启动会重新检查可重复执行的建表、补列和索引操作。缺少文档类型的已知文件格式会自动回填。旧集合名称大小写冲突时保留原记录，消除冲突后下次启动再补唯一索引。

开发时在 `app/migrations/` 新增异步迁移函数，并在 `MIGRATIONS` 末尾按序登记版本和稳定名称。使用传入的连接，不自行提交。新库会先按当前 ORM 定义建表，新增迁移应兼容目标字段或表已存在的情况。一次性数据转换只登记在迁移列表里。为新步骤补充从上一版本升级、空库初始化及失败回滚测试。

### 检索与治理边界

- `index/terms.py` 提供分词和查询表达式，`filters.py` 处理文档过滤，`lexical.py` 负责召回与排序，`search.py` 处理检索范围、结果和提示。索引写入由 `writer.py` 完成，事务由调用方控制。`fts.py` 保留旧导入路径。
- `curation/runner.py` 负责任务调度和事务边界。配置、选文、任务记录、规则执行、模型执行和总结分别由 `policy.py`、`selection.py`、`jobs.py`、`rules.py`、`agent.py` 和 `reporting.py` 处理。
- 治理模块调用检索接口做复测，应用修改后通过写入模块刷新索引。查询层无需加载治理模块。入库和阅读共用 `node_identity.py`，别名写入与历史引用迁移留在 `curation/identity.py`。

### 活动记录

`activity/models.py` 注册活动相关的六个 ORM 映射，笔记和版本记录沿用 `app/models.py` 的映射。任务和事件分别由 `tasks.py`、`events.py` 处理。Web 和 MCP 共用 `notes.py` 中的笔记筛选、回复归属和版本逻辑，`timeline.py` 将两类记录按时间合并。`errata.py` 管理勘误复核，`usage.py` 记录检索与实际采用情况，`lessons.py` 和 `scores.py` 分别处理经验和评分。

新增功能直接导入 `app.activity` 对应模块。调用方提供会话并负责提交或回滚。`app.index.activity` 仅保留旧导入兼容性。跨模块风险和验证范围见[整体架构复审](docs/architecture-review.md)。

### 自动化架构检查

默认 pytest 会扫描 `app/` 中的 Python 导入。领域模块不依赖 Web、MCP 或命令行入口，检索层不反向依赖治理，查询代码与索引写入分离。业务层不能直接创建数据库引擎，迁移模块也不能反向导入数据库入口。方向检查包括函数内的延迟导入。循环检查覆盖模块加载阶段的显式导入，动态加载的模块不在静态检查范围内。

单独运行架构和迁移检查可使用以下命令。

```bash
python -m pytest -q tests/test_architecture.py tests/test_search_boundaries.py tests/test_schema_versions.py tests/test_db_migration.py
```

## 测试

```bash
pip install -e ".[dev]"
python -m pytest -q
```

## 适用范围与限制

- 主要适配目录结构完整的规范文档（PDF 书签、印刷目录页或 Word 标题样式）。
- Excel / CSV / TSV 暂不支持入库，请先转为 PDF 或文本。
- DOCX / DOC 直读依赖 Word COM，仅 Windows；其他平台可先转 PDF。
- 跨语言检索依赖同义词表，默认不启用。
- 单机 SQLite，未内置多租户与用户体系；对外提供服务需自行在反向代理层完成鉴权。

