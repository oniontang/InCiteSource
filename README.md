# InCiteSource

把本地 PDF、扫描件、Word 与 Markdown 组织成一座可被 Agent 调用的图书馆：每个切片对齐到文档小节，每个小节对齐到 PDF 物理页，检索结果可直接回到原文页码。

适用于交付物必须「引原文、标页码」的场景：标准、法规、合同、专利、检测报告、审计底稿。

---

## 核心特性

- **按文档自身目录树检索**：从 PDF 书签、印刷目录页、Word 标题样式或 OCR 段落标题重建章节树，不做定长切分。
- **印刷页码 → 物理页对齐**：支持罗马数字前置页、`3-12` 章节页码等样式，无法解释的读数不猜。
- **确定性检索**：SQLite FTS5 BM25 + 中文分词，打分前先做文档号 / 章节号 / 标题路由；不依赖 embedding 与 reranker。
- **带置信度的引用**：阅读接口返回 `doc_id`、`node_id`、`heading_path`、`pdf_page_start / pdf_page_end`，并给出 `high / page / low` 引用置信度。
- **派生层可治理**：修改以提案形式提交，写前快照、写后复测，变差自动回滚；原始文件永不修改。
- **MCP 工具面**：外部 Agent 可直接检索、阅读、留手记、提交修正提案，调用与结果全程留痕。
- **本地优先**：文本层文档的抽取、建目录与检索不调用外部 API；OCR 与大模型均为可选。

## 技术栈

Python 3.12 · SQLAlchemy + aiosqlite · SQLite FTS5 · FastAPI · MCP · jieba · pypdfium2 / pdfplumber · Vue 3 + Vite（预构建产物随包分发）

## 界面

| 知识库列表：页数、节点数、切片数与覆盖率 | 目录树：章节节点、物理页、来源与置信度 |
|---|---|
| ![知识库列表](assets/library.png) | ![目录树与页码](assets/doc-toc.png) |

| 跨文档检索：章节路径、页码与分值 | 正文与切片复核：锚点、勘误与手记 |
|---|---|
| ![检索结果](assets/search.png) | ![正文阅读](assets/doc-read.png) |

截图为演示语料（虚构示例文档），非真实业务数据。

## 快速开始

```bash
# 从源码安装（开发模式）
pip install -e ".[dev]"

# 建库
incite init

# 入库一篇文档
incite ingest path/to/document.pdf

# 章节号直达检索
incite search "8.3" --top 5
```

三个入口：

| 命令 | 作用 |
|---|---|
| `incite` | CLI：初始化、入库、检索、巡检、备份 |
| `incite-mcp` | MCP Server（stdio，或内网 streamable-http） |
| `incite-web` | Web 界面与 HTTP API |

```bash
incite-web            # 默认 http://127.0.0.1:8791
incite-mcp            # stdio，供 Agent 客户端连接
```

也可以不安装，直接从仓库运行：

```bash
uvx --from git+https://github.com/your-org/incitesource incite-mcp
```

## 工作方式

一次入库：

```
提交任务 → 解析（文本层 / DOCX 直读 / OCR 降级）
        → 重建目录树（多通道级联 + 确定性打分仲裁）
        → 按标题切段、按长度切分（默认 1200 字，重叠 100）
        → 写入 FTS5 索引与图表资源
        → 落基线，可回滚
```

一次检索：

```
查询归一化 → 文档号路由 → 章节号路由（命中即返回）
           → 标题通道 → BM25（title/heading/body 权重 3:2:1）
           → 去重、正文优先、单文档限流
           → read_section 返回原文 + 页码 + 引用置信度
```

## 配置

配置来自环境变量或项目根目录的 `.env`，主要项：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `INCITE_DB_PATH` | `data/incite.db` | SQLite 数据库路径 |
| `INCITE_DATA_DIR` | `data` | 原文、OCR 缓存、图片资源、快照所在目录 |
| `INCITE_TOOLS` | `default` | MCP 工具面：`default`（14 个）或 `full`（47 个） |
| `INCITE_MAX_CHUNK_CHARS` | `1200` | 切片最大字符数 |
| `INCITE_CHUNK_OVERLAP` | `100` | 相邻切片重叠字符数 |
| `INCITE_INGEST_CONCURRENCY` | `2` | 单机并行解析数 |
| `INCITE_INGEST_ROOTS` | 空 | 允许入库的额外根目录（默认仅数据目录） |
| `INCITE_ALLOW_NONLOCAL` | `false` | 是否允许绑定非本机地址（Web 无登录，慎用） |
| `INCITE_OCR_PROVIDER` | `paddle` | OCR 供应商：`paddle` / `mistral` / `mineru` / `azure` |
| `INCITE_OCR_ALLOW_PRIVATE_HOSTS` | `false` | 允许自建 OCR 使用内网地址与 http |
| `INCITE_LLM_BASE_URL` / `_API_KEY` / `_MODEL` | 空 | OpenAI 兼容端点；留空则不启用 LLM 能力 |
| `INCITE_SEARCH_SYNONYMS` | 空 | 查询同义词表（JSON），用于跨语言或领域别名 |

模型端点与 OCR 端点也可以在 Web 的「设置」页维护，密钥只存在服务端，接口不回显明文。

## 目录结构

```
app/
  ingest/      解析、目录重建、切片、索引、任务调度
  index/       FTS 检索、路由、阅读、活动与记录层
  curation/    提案、校验、快照、复测、回滚
  agent/       内置 Agent 循环与外部会话归并
  ocr/         OCR provider 适配、缓存、出站守卫
  llm/         OpenAI 兼容客户端与端点管理
  web_api.py   HTTP API 与静态前端托管
  mcp_server.py MCP 工具面
web/           前端源码（Vue 3 + Vite）
tests/         单元与集成测试
```

## 测试

```bash
pip install -e ".[dev]"
python -m pytest -q
```

## 适用范围

- 主要适配目录结构完整的规范文档（PDF 书签、印刷目录页或 Word 标题样式）。
- Excel / CSV / TSV 暂不支持入库，请先转为 PDF 或文本。
- DOCX / DOC 直读依赖 Word COM，仅 Windows；其他平台可先转 PDF。
- 跨语言检索依赖同义词表，默认不启用。
- 单机 SQLite，未内置多租户与用户体系；对外提供服务需自行在反向代理层完成鉴权。

## 许可

MIT License，见 [`LICENSE`](LICENSE)。

第三方组件保留自身许可：`vendor/pageindex/` 为 MIT，声明见 [`vendor/pageindex/NOTICE.md`](vendor/pageindex/NOTICE.md)。
