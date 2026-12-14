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
  ingest/       解析、目录重建、切片、索引、任务调度
  index/        FTS 检索、路由、阅读、活动与记录层
  curation/     提案、校验、快照、复测、回滚
  agent/        内置 Agent 循环与外部会话归并
  ocr/          OCR provider 适配、缓存、出站守卫
  llm/          OpenAI 兼容客户端与端点管理
  web_api.py    HTTP API 与静态前端托管
  mcp_server.py MCP 工具面
web/            前端源码（Vue 3 + Vite）
assets/         架构图与界面截图
tests/          单元与集成测试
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

## 第三方组件

`vendor/pageindex/` 的代码版权归 Vectify AI 所有，按 MIT 许可使用，声明见 [`vendor/pageindex/NOTICE.md`](vendor/pageindex/NOTICE.md)。
