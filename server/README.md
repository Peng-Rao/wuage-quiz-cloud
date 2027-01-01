# 福格云上题库 · 解析服务（P1）

[![CI](https://github.com/Peng-Rao/wuage-quiz-cloud/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Peng-Rao/wuage-quiz-cloud/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-%E2%89%A53.11-3776AB?logo=python&logoColor=white)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)

FastAPI 实现的试卷解析后端，接口契约见 [docs/ai-parse-api.md](../docs/ai-parse-api.md)。

## 启动

本地开发与 Docker 部署的完整步骤见 [部署指南](../docs/deployment.md)。简要步骤：

```bash
docker compose up -d db redis   # 在仓库根目录执行；PostgreSQL 本机 5433、Redis 本机 6380
cd server
uv sync
cp .env.example .env            # 填写 MINERU_TOKEN、LLM_*（可先不填）
uv run python -m app.cli.create_admin admin  # 首次创建管理员，交互输入密码
uv run uvicorn app.main:app --port 8000 --reload
```

默认任务在网页服务进程内执行。在 `.env` 中设置 `REDIS_URL=redis://localhost:6380/0` 后改由独立 Worker 执行，
另开终端启动（可启动多个）：`uv run python -m app.worker`。

`GET /api/health` 可查看当前启用了哪些引擎与在线 Worker：`{"mineru": true, "llm": true, "worker": {...}, ...}`。

## 大模型调用（LangChain）

所有大模型步骤（试卷分类、拆题、知识点标注、难度评估、AI 解答含看图、AI 组卷）都经过 `app/ai/llm.py`：

- 模型为 `langchain-openai` 的 `ChatOpenAI`，接 OpenAI 兼容接口，流式输出并返回用量。
- 失败分类：Key 无效直接报错；额度用完、请求被拒（如模型名错误）不重试；网络中断、超时、5xx、限流按指数退避重试（默认共 3 次）。
  配置了 `LLM_FALLBACK_MODEL` 时，之后改用备用模型（看图请求不切换）。
- `structured()`：提示词模板（`ChatPromptTemplate`）→ 模型 → 宽松解析 JSON → Pydantic 校验（`app/pipeline/outputs.py`）→ 各步骤与输入相关的检查。
  不合格时把错误发给模型重答一次，仍不合格才降级（规则拆题、跳过标注等）。
- 每次请求（含重试、重答、备用模型）都写入 `ai_usage`，记在实际作答的模型名下；DeepSeek 的 `prompt_cache_hit_tokens` 计为缓存命中。
- 不接入 LangSmith 等第三方追踪，试卷内容只发给配置的模型服务。

## 认证和权限

除健康检查、登录、退出外，业务接口均要求登录 Cookie。管理员通过 `/api/users` 管理账号；组长限授权学科，普通用户限本人已分配且审核通过的题目。请求级数据库会话统一过滤题目、任务、知识树和聚合统计；文件接口另校验题目配图权限，普通用户不能读取整页原图。\
- `POST /api/auth/login`：`{username, password}`，返回用户资料并设置 HttpOnly Cookie。
- `GET /api/auth/me`：恢复会话；`POST /api/auth/logout`：撤销会话。
- `GET/POST /api/users`、`PUT /api/users/{id}`：仅管理员，创建/修改时传 `displayName, role, subjects, active, password`；更新可省略密码。
- `GET /api/review-recipients`：管理员/组长可分配的用户。
- `POST /api/bank/review`：管理员/组长提交 `{questionIds, ownerId, approved}`，最多 100 题。
- `PATCH /api/bank/questions/{id}`：仅管理员，直接修改已入库的题（字段同草稿题编辑），同步到原卷草稿题；审核与归属不变。
- `PUT /api/papers/{id}/meta`：仅管理员，修改试卷属性（字段同 `PUT /api/parse-jobs/{id}/meta`，学段与学科不能为空），同步到原卷与本卷已入库的题；改了学科的题撤销审核。返回试卷详情。
- `POST /api/compose/stream`：AI 组卷，仅管理员/组长；提交 `{stage, subject, total, difficulty, messages, sessionId?}`（完整对话），组长只能为授权学科组卷，候选题同样受数据权限过滤。返回 `application/x-ndjson`，每行一个 `{type: "step", text}`、`{type: "result", result}` 或 `{type: "error", message}`，空行为心跳；客户端断开即停止，不保存。
- 上传创建任务时 `options.subject` 为当前学科，组长必填且必须属于授权学科。上传凭证绑定创建者，不能复用他人的上传文件。
- 历史题目不会自动开放给普通用户，需在试卷详情重新审核并分配。

账号密码和会话均不存明文；登录失败按账号与来源地址限流。修改角色、学科、密码或停用账号将撤销其所有会话。前后端推荐同源，跨源开发须正确配置 `CORS_ORIGINS`。HTTPS 设置 `COOKIE_SECURE=true`。

## 管理后台（/admin）

独立于题库账号的运维后台：后台账号用**邮箱 + 密码**登录（Cookie `quiz_console`，只发往 `/api/admin`），题库账号无法访问后台，反之亦然。

```bash
uv run python -m app.cli.create_root root@example.com   # 创建 root 账号，交互输入密码
```

也可在首次启动前设置 `CONSOLE_ROOT_EMAIL` / `CONSOLE_ROOT_PASSWORD`：还没有 root 时自动创建，之后可删除这两个变量。

- **root** 拥有全部权限，并在「后台账号」中为其他邮箱开通后台、按模块授权：`exams` 试卷管理、`users` 用户管理、`keys` 密钥配置、`ai` 价格与用量。权限或密码变化后该账号需重新登录。只有 root 能查看「操作记录」。
- **试卷管理**（`/api/admin/exams`）：全部学科的上传试卷，查看题目、解析阶段与 AI 费用，下载原始文件，修改试卷属性，重试 / 取消，移出试卷库或彻底删除（AI 用量记录保留）。
- **用户与在线**（`/api/admin/users`）：与题库「账号管理」相同的角色、学科授权，另可查看有效会话数并强制下线。
- **密钥配置**（`/api/admin/settings`）：大模型、看图模型、向量检索、MinerU 的地址 / Key / 模型，以及计费来源。保存到 `app_setting` 表并覆盖环境变量，各进程（含独立 Worker）5 秒内生效、无需重启；「恢复」即删除覆盖、回到环境变量。接口只返回密钥掩码，操作记录不含密钥值；可「测试连接」。
- **模型单价 / AI 用量**（`/api/admin/prices`、`/api/admin/usage/*`）：AI 成本分析；立即抓取单价、设置手动单价（阶梯、缓存价、峰谷时段），之后的调用按手动单价计价，定时抓取不会用 `LLM_PRICES` 覆盖后台设置的单价；「重新计价」按调用时的单价重算历史费用。
- 所有修改记录在 `console_audit` 表（操作人、对象、摘要）。
- 题库原来的「账号管理」（`/users`）与「AI 成本」（`/usage`）页面已并入后台，旧地址跳转到 `/admin/users`、`/admin/usage`；题库管理员在页头点「管理后台」进入，需另有后台账号。

## 配置

在线状态：`POST /api/auth/heartbeat` 使用当前登录 Cookie 更新心跳，不延长会话有效期；`GET /api/users` 仅向管理员返回 `isOnline` 与 `lastSeenAt`（UTC）。最近 90 秒内有登录或心跳且会话未过期的启用账号视为在线；最后在线时间持久保存，退出或撤销会话后仍可查看。启动时自动为旧用户表、会话表添加可空的 `last_seen_at` 列；旧账号在首次登录或心跳前暂无在线记录。

| 变量 | 说明 |
|---|---|
| `PARSER_CHAIN` | 解析引擎链，默认 `["mineru_cloud","lite"]`：未配置或失败时依次降级 |
| `MINERU_TOKEN` | MinerU 云端 Token（https://mineru.net/apiManage），未填时跳过云端 |
| `MINERU_MODEL_VERSION` | `vlm`（默认，公式更准）或 `pipeline` |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | OpenAI 兼容接口，三项齐全才启用；未配置时只用规则拆题 |
| `LLM_EXTRA_BODY` | 附加到请求体的厂商参数（JSON），如 `{"enable_thinking": false}` |
| `LLM_FALLBACK_MODEL` | 备用模型（可选，沿用大模型的地址与 Key）：重试后仍失败、额度用完或拒绝请求时改用 |
| `WORKER_CONCURRENCY` | 每个进程同时执行的任务数（解析、生成答案等），其余排队，默认 2 |
| `REDIS_URL` | 任务队列，如 `redis://localhost:6379/0`。配置后网页服务只负责入队，由 `python -m app.worker` 启动的独立进程执行（可运行多个）；未配置时在网页服务进程内执行 |
| `REDIS_PREFIX` | Redis 键前缀，多套环境共用一个 Redis 时区分，默认 `fg-quiz` |
| `RUN_WORKER` | 配置了 Redis 时网页服务进程也执行任务（单容器部署），默认 false |
| `EMBEDDING_MODEL` | 相似题语义检索的向量模型（如 `text-embedding-v4`），留空则只用字面相似度 |
| `EMBEDDING_BASE_URL` / `EMBEDDING_API_KEY` | 向量接口地址与 Key，留空沿用 `LLM_BASE_URL` / `LLM_API_KEY` |
| `ANSWER_CONCURRENCY` | AI 生成答案时同时进行的请求数，默认 3 |
| `LLM_PRICES` | 成本估算单价，按模型名，元 / 百万 tokens：`{"qwen-plus": {"input": 0.8, "output": 2, "cached_input": 0.16}}` |
| `MINERU_PRICE_PER_PAGE` | MinerU 单价，元 / 页 |
| `CURRENCY` | 金额前缀，默认 `¥` |
| `DATABASE_URL` | PostgreSQL，如 `postgresql+psycopg://user:pass@host:5432/db`；默认连接 docker compose 中的数据库（本机 5433 端口） |
| `SESSION_HOURS` | 会话有效期，默认 12 小时 |
| `COOKIE_SECURE` | HTTPS 部署设为 true，本地 HTTP 开发为 false |
| `CORS_ORIGINS` | 允许跨源访问的前端来源（JSON 数组），默认 `["http://localhost:5173","http://localhost:5174"]`；同源部署无需修改 |
| `MAX_FILE_MB` | 上传文件大小上限，默认 50 |
| `PAGE_DPI` | 页面图渲染分辨率，默认 110 |
| `DATA_DIR` | 本地存储的数据目录，默认 `server/data`（镜像内为 `/data`） |
| `STORAGE_BACKEND` | 文件存储：`local`（默认）、`cos`、`oss`，对应配置见 `.env.example` 与[部署指南](../docs/deployment.md#对象存储腾讯云-cos--阿里云-oss) |
| `VISION_MODEL` | 看图模型，AI 生成答案时含配图的题改用该模型，见[部署指南](../docs/deployment.md#大模型看图) |
| `AUTO_COMMIT` | 解析完成后自动入库可以使用的题，默认 true；其他条件见 `.env.example` |
| `AGENT_ENABLED` | Agent 复核拆题并逐题精修（排版、核对答案、讲解），默认 true；并发、步数、单题时限见 `.env.example` |
| `AUDIT_DAILY_QUESTIONS` | 题库巡检每天抽查的题数，默认 60，0 为关闭；时段为 `AUDIT_START_HOUR`–`AUDIT_END_HOUR`（北京时间，默认 0–7） |

## 流水线

```
上传（/api/uploads → PUT /api/files/…）→ 创建任务 → 进程内队列
  ocr        文件归一化（多张图片合成 PDF）→ 解析引擎链 → IR（parse_block）+ 页面图
  classify   标题规则 + 大模型 → 学段 / 学科 / 年级 / 类型 / 地区 / 学年 / 教材
  segment    规则切分 + 大模型分组（只返回单元 id）→ 有疑点时审卷 Agent 复核 → 草稿题（draft_question）
  agent      题目 Agent 逐题精修：整理排版、核对答案、编写讲解；未配置大模型或规则拆题时跳过
  knowledge  按知识树标注知识点（每题 1–3 个），同一次调用评估难度；未配置大模型时跳过，核对页可补标
  difficulty 难度系数 0–1，越高越难：0.7 × 大模型评估 + 0.3 × 按题位的基线，可校准
  dedupe     与校本题库查重（字面相似度，可叠加向量语义相似度），标记疑似重复
```

| 模块 | 说明 |
|---|---|
| `app/pipeline/parsers/mineru_cloud.py` | v4 批量上传接口：申请上传地址 → PUT → 轮询 → 下载 zip → `content_list.json` 转 IR |
| `app/pipeline/parsers/lite.py` | PyMuPDF 读取文字层，按行输出；按字号与基线识别上下标（O₂、x²），x^2、a_n、√(…) 转为上下标或 LaTeX；分式等二维公式仍为文字，扫描件、Word 不可用 |
| `app/pipeline/parsers/router.py` | 引擎链与降级 |
| `app/pipeline/docx_pdf.py` | 本地解析的 Word 用 LibreOffice 转 PDF 生成原图页面，按文字在 PDF 中定位各版面单元的页码与区域（图片取前后文字之间的 PDF 图片，公式等沿用相邻单元）；未安装 LibreOffice 或转换失败时没有原图，不影响解析 |
| `app/pipeline/segment.py` | 大题标题 / 题号 / 选项 / 分值 / 卷末答案的规则切分；大模型分组校验 |
| `app/ai/agent.py` | Agent 循环：工具调用、提交校验与退回、步数与时间上限 |
| `app/compose/agent.py` | 组卷 Agent：主 Agent 定蓝图、检查与修改，各大题的选题 Agent 并行挑题；修改都经过 `draft.py` 校验 |
| `app/pipeline/structure_agent.py` | 审卷 Agent：拆题有疑点时查看原文与原卷页面，调整单元归属 |
| `app/pipeline/question_agent.py` | 题目 Agent：排版、作答与独立复核、讲解；工具为查看原文、查看原卷、计算 |
| `app/pipeline/typeset.py` | 排版校验：内容是否与原文一致、LaTeX 能否正确显示 |
| `app/bank/audit.py` | 题库巡检：每天空闲时段抽查并修正已入库的题 |
| `app/pipeline/classify.py` | 试卷分类 |
| `app/ai/llm.py` | OpenAI 兼容 `/chat/completions` 客户端（JSON 输出） |
| `app/worker.py` | 任务队列：未配置 Redis 时为进程内队列；配置后为 Redis Streams 消费组（去重、续约、失联接手、启动时补排），`python -m app.worker` 启动独立 Worker |
| `app/files/storage.py` | 文件存储：本地磁盘、腾讯云 COS、阿里云 OSS |

### 知识树、难度模型与评测（P2）

- `app/bank/knowledge_tree.py`：知识树导入（JSON / CSV）、内置知识树同步（`app/data/knowledge/`）、按试卷选树、节点检索。
- `scripts/build_knowledge_trees.py`：由《基础学科知识点总纲》生成 23 个学段学科的内置知识树：

  ```bash
  uv run python scripts/build_knowledge_trees.py ../outputs/基础学科知识点总纲/知识点总纲.md --concurrency 8
  ```
- `app/pipeline/knowledge.py`：按知识树标注知识点（小树整表选择 / 大树检索候选后选择 / 无树自由生成），同一次调用评估难度。
- `app/pipeline/difficulty.py`：大模型评估与基线加权，可用评测拟合的校准直线修正。
- `app/pipeline/evaluation.py`：以核对结果为标准答案重新解析并计算指标；页面在「试卷解析 › 解析评测」。

### 校本题库选题与试卷库

- `app/bank/chapters.py`：内置教材章节目录（`app/data/chapters/*.json`，版本 → 册 → 章 → 节），每节的 `knowledge` 为对应的知识点名称；
  按章节筛选时，题目知识点（含各级上级名称）属于该节 `knowledge` 的即归入该节，题目无需单独标注章节。
- `scripts/crawl_textbooks.py`：从国家中小学智慧教育平台（同步课堂）抓取厦门市现用版本的教材目录并生成上述文件，只取目录标题；
  版本清单见脚本中的 `XIAMEN`，依据《厦门市小初高教材 PDF 检索与下载入口》。每节对应的知识点保留手工校订与大模型结果，其余用大模型
  （`--no-thinking` 关闭思考）或名称匹配生成：

  ```bash
  uv run python scripts/crawl_textbooks.py --no-thinking            # 抓取（缓存在 data/cache/smartedu）并生成
  uv run python scripts/crawl_textbooks.py --offline --only 高中数学  # 只用缓存重新生成某学科
  ```

- `app/bank/library.py`：按学段学科、知识点（含下级，节点 id 或路径匹配）、题型、难度、试卷类型、年份、关键词检索入库题；
  知识树各节点的题数；按解析任务聚合的试卷库（含年级、学科等 facets）。
- 普通题库查询在数据库中计数和分页；知识点、试卷类型、年份、关键词等复杂筛选每批读取 200 行必要字段，
  只加载当前页的完整题目。单校题量达到数万后，仍需改为「题目—知识点」关联表和数据库索引，减少扫描时间。
- 修改试卷分类或再次入库时，同步更新已入库题目的分类快照（`sync_meta`）。
- 入库前查重（`check_duplicates`）：相同文件、同名试卷或多数题目已入库时整卷不保存；单题与题库重复时跳过，老师确认后可强制保存。
  `DELETE /api/papers/{id}` 把重复入库的试卷移出试卷库。

### 相似题与批量解析

- `app/bank/similar.py`：字面 + 可选语义相似度；解析时查重，核对页与 `/api/similar/search` 查询相似题。
- `app/api/batches.py`：批量上传，每份试卷一个任务，由 worker 并发处理（Worker 数 × `WORKER_CONCURRENCY`）；支持取消与重试。

### AI 生成答案

核对页的「AI 生成答案」按钮或单题的「AI 解答」触发（`app/pipeline/answer.py`），后台逐题调用大模型，
结果标记为 AI 生成并附提示（如含图题答案可能不准确），老师修改后变为人工修改。

### 数据库迁移

启动时 `init_db()` 会给已有表补上新增的可空列（轻量迁移，只加列）。改列、删列或上线 PostgreSQL 前需换成 Alembic。

### AI 用量与成本

每次大模型 / MinerU 调用写入 `ai_usage` 表（`app/ai/usage.py`），失败的调用也会记录；被服务端直接拒绝的请求
（HTTP 4xx，如额度用完、限流）不计费，用量记 0。费用在调用时按当时的单价计算并写入；当时还没有单价的调用，在下次抓取单价后自动补算
（也可 `uv run python -m app.ai.pricing --backfill`）。单价请以厂商官网为准；没有单价的调用只统计 tokens 与页数。

### 自动入库与题库巡检

题目不完整、题干为空、公式未识别、缺少答案、疑似重复的题留作草稿，规则拆题的试卷整卷留作草稿，其余自动入库，没有逐题审阅。
答案存疑的题带提示（`answer_note`）入库，由巡检优先复查。

巡检（`app/bank/audit.py`）每天一次，由网页服务排队、Worker 执行：

- 时段：`AUDIT_START_HOUR`–`AUDIT_END_HOUR` 内，且不在计费模型的高峰时段（取自 `model_price`）；到时未查完的留到第二天。
- 顺序：答案有疑问的 → 从未巡检的（识别可靠程度低的在前）→ 最久未巡检的；每题至少间隔 `AUDIT_INTERVAL_DAYS` 天。
- 修正：AI 答案只有两次独立作答一致时才替换；原卷答案不替换；老师审核或修改过的题只整理排版。改动前的内容可由管理员恢复，恢复后不再巡检。

```bash
uv run python -m app.bank.audit --limit 5 --now   # 立即巡检 5 道，不受时段限制
```

## 测试

```bash
uv run ruff check .   # 代码检查，规则见 pyproject.toml [tool.ruff]；--fix 自动修复
uv run pytest
```

需要 PostgreSQL：默认使用 docker compose 中数据库服务器上的 `fg_quiz_test` 库（不存在时自动创建，先 `docker compose up -d db`），
不影响开发用的 `fg_quiz` 库。也可用 `TEST_DATABASE_URL` 指定；测试会清空重建库中的表，库名须以 `_test` 结尾。
任务队列测试默认用 fakeredis，设置 `TEST_REDIS_URL` 时连接真实 Redis（CI 两者都连真实服务）。

测试不访问外部服务：MinerU 与大模型通过 respx / MockTransport 模拟，端到端测试使用生成的电子版试卷（`tests/fixtures.py`）。

## 资源占用

- 本地上传边接收边写临时文件，超限、断连或取消时清理，完成后原子发布；计算本地文件指纹也分块读取。
- PDF 页面图每批渲染和上传 4 页，释放上一批后再处理下一批；每批显式关闭文档。
- 相似题候选每批读取 200 行，只保留前 `limit` 个命中；字面特征缓存最多 256 条，超过 2000 字符的题不缓存。
- AI 组卷的候选只读取题干、题型、难度、知识点，选中后再读取答案、解析和配图。
- 进度订阅运行中每 2 秒检查、排队中每 5 秒检查，取消后结束；前端离开解析或评测页面时停止订阅与轮询。

小内存机器可在 `server/.env` 设置 `WORKER_CONCURRENCY=1`、`ANSWER_CONCURRENCY=1`、`PAGE_DPI=80`、
`MAX_FILE_MB=20`。这会降低并行处理量、原图清晰度和上传大小上限；修改配置后需重启对应服务。
每个 Worker 的答案请求并发可达 `WORKER_CONCURRENCY × ANSWER_CONCURRENCY`，增加 Worker 数也会按比例增加占用。

这些改动限制了分页、结果缓存和页面图的内存增长；解析引擎仍会读取完整源文件，复杂筛选与相似题仍需遍历候选，
不能替代真实数据的负载测试。资源边界回归见 `tests/test_resources.py`。

## 当前限制（后续阶段）

- 内置知识树按知识领域组织（非教材章节），学校有正式知识体系时建议导入；相似题阈值需用真实题库校准。
- 难度模型尚无学生作答数据，校准依赖老师调整过难度的评测样本。
- 难度系数含义已改为「越高越难」，启动时会把旧数据一次性换算为 1 − 旧值（`app_meta.coef_semantics`）。
- 本地 MinerU（`mineru_local`）：P3；Word 由本地解析（`docx`）处理，MinerU 仅作识别不出题目时的备选。
- 大题标题后、第一题前的材料（如阅读材料）当前被视为标题说明而不归入题目，语文 / 英语试卷需在 P2 处理。
- 轻量引擎按坐标排序，双栏试卷的阅读顺序可能错乱；双栏试卷请使用 MinerU。

### 腾讯云 TokenHub 向量模型

`EMBEDDING_PROVIDER=multimodal`、`EMBEDDING_MODEL=kinfra-vl-embedding-8b` 调用 TokenHub 的
`/v1/embeddings/multimodal`（地址与 Key 默认沿用 `LLM_BASE_URL` / `LLM_API_KEY`）。该接口每次请求只返回一条向量，
按 `EMBEDDING_CONCURRENCY`（默认 4）并发请求，限流或服务端错误时自动重试。向量固定 4096 维，超过 pgvector HNSW 的
2000 维上限，`app.cli.search_indexes` 改为对二值量化向量（`binary_quantize`，汉明距离）建 HNSW 索引召回，再按原向量余弦精排。
迁移步骤与下文相同（迁移字段 → 回填 → 建索引），无需安装 embeddings extra。

### 本地 Hugging Face 嵌入与 pgvector

通过 `langchain-huggingface` 的 `HuggingFaceEmbeddings` 加载模型，默认在 CPU 上推理。
中文题库可使用 `BAAI/bge-small-zh-v1.5`（512 维）；模型下载到 `/data/models`，持久卷在重启后复用缓存。
Linux 的 PyTorch 使用 CPU wheel，避免下载 CUDA 运行库。每个启用语义检索的进程会各自加载一份模型。

1. 构建镜像：`EMBEDDINGS_EXTRA=1 docker compose build app`。
2. 在 `server/.env` 设置 `EMBEDDING_PROVIDER=huggingface`、`EMBEDDING_MODEL=BAAI/bge-small-zh-v1.5`。
3. 将 PostgreSQL 17 服务更新到 compose 中的 pgvector 镜像。升级前先备份数据库，并暂停应用和 Worker 写入。
4. 用新镜像执行 `python -m app.cli.embedding_backfill --migrate-only`，把三个表的 JSON 向量转为 pgvector，保留已有值；迁移可重复执行。
5. 启动服务后，执行 `python -m app.cli.embedding_backfill` 回填正式题库；可用 `--school-id` 限定学校。

回填按 `EMBEDDING_BATCH` 分批提交；同模型已有向量跳过，失败后重跑即可。
可用 `--after-id` / `--before-id` 限定 ID 范围（均不包含边界），将互不重叠的区间分给多个进程并行回填。
新解析的草稿题和正式入库流程沿用现有嵌入逻辑；草稿与知识点的历史向量会迁移类型，回填命令只生成正式题库向量。
相似题检索按学校、题型及草稿范围过滤。1,000 道以内精确比对；更大范围分别通过 HNSW 余弦近邻、
pg_trgm GiST 文字近邻召回，每路默认 200 条（`SIMILAR_CANDIDATES`），合并去重后沿用字面/语义混合评分精排。
文字召回只索引前 2,000 个归一化字符，精排仍使用完整题干和选项；无向量或向量过期时仍可文字召回。
大范围查询采用近似候选集，不保证与全量精排完全相同，可调高候选数量改善召回。
本地推理不写入远程供应商的 token 费用。

也可以叠加根目录的 `docker-compose.embeddings.yml`，统一给 app / worker 配置本地模型和 CPU 线程数：
`docker compose -f docker-compose.yml -f docker-compose.embeddings.yml up -d --build`。
已有数据库仍须先按上述步骤备份、暂停写入并运行迁移。

### 题目分值

拆题时分值按以下顺序确定，试卷上的分值优先（`app/pipeline/segment.py` 的 `assign_scores`）：

1. 题号后标注的分值：「17．（8 分）」「（本小题满分 8 分）」。
2. 大题标题：「每小题 4 分」，以及按题号单独说明的分值（「其中 11 题 6 分」「第 11 小题每空 2 分，共 8 分」
   「17-21 题每题 8 分」「第 24 题 12 分」）；「第 11 题每空 2 分」这类空数未知的题留给第 3 步。
   大模型拆题时，「每小题 N 分」只用于题型相同、题数与标题一致的大题，避免漏识别大题标题时错配。
3. 大题总分「共 86 分」：减去已确定的分值后分给其余的题。福建中考数学解答题（9 题共 86 分）按
   8、8、8、8、8、10、10、12、14 分配，其他情况尽量均分；大模型分值与总分一致时保留。
4. 整卷满分「试卷满分：150 分」：总分仍偏高时，按比例下调未在试卷上标注的分值（总分偏低时不放大）。

福建初中数学试卷多数只在解答题标题写「共 86 分」，此前解答题都按默认 12 分计，总分为 172 分。
已解析的试卷用 `python -m app.cli.rescore` 重算：默认只统计将改动的题，`--apply` 写入草稿题与正式题库
（入库后改过分值的题不覆盖），`--job ID` 只处理指定任务。

### Word 试卷原图补生成

镜像内置 LibreOffice 后，新解析的 Word 试卷自动生成原图。此前本地解析的 Word 试卷没有页面图，「查看原图」为空，
在 app 容器运行 `python -m app.cli.docx_pages` 补生成：逐份转换、渲染页面图，并按实际位置更新版面单元、题目的原图区域与页码
（同步正式题库的原卷页码）。已有页面图的任务跳过，失败可重跑；`--job ID` 只处理指定任务，`--limit N` 限制份数，
`--force` 重新生成。LibreOffice 在同一进程内逐份转换，每份数秒。

### 相似题索引升级

更新代码后，在 app 容器运行 `python -m app.cli.search_indexes`。
此命令回填题库与草稿的 `search_text`，并使用 `CREATE INDEX CONCURRENTLY` 在线创建索引：

- 文字召回：两张题目表的 GiST trigram 索引。
- 语义召回：按模型和维度隔离的 HNSW 余弦索引，正式题库与草稿各一份。
- 范围筛选：学校/题型/ID、任务/题型/ID、学校/任务状态/种类/ID 的 B-tree 索引。
- 迁移兼容：仅索引缺失检索文本的行，快速判断是否需要暂时退回精确比对。

命令可重跑，也会修复并发建索引失败留下的无效索引。更换嵌入模型并完成回填后，再运行一次即可。
应用新增、修改题干或选项时同步更新检索文本，并作废旧向量；索引由 PostgreSQL 自动维护。
