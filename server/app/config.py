from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVER_ROOT = Path(__file__).resolve().parent.parent

ParserName = Literal["mineru_cloud", "mineru_local", "lite", "docx"]


class Settings(BaseSettings):
    """所有配置均可通过环境变量或 server/.env 覆盖，变量名与字段名一致（大小写不敏感）。"""

    model_config = SettingsConfigDict(env_file=SERVER_ROOT / ".env", extra="ignore")

    data_dir: Path = SERVER_ROOT / "data"
    # 文件存储：local 为 data_dir/storage；oss 为阿里云 OSS，cos 为腾讯云 COS（上传文件、页面图、题目配图都存对象存储）
    storage_backend: Literal["local", "oss", "cos"] = "local"
    # 对象存储（OSS / COS）通用：浏览器直传签名地址、查看配图时重定向到的签名地址的有效期（秒）
    storage_upload_expires: int = 1800
    storage_url_expires: int = 600
    oss_bucket: str = ""
    oss_region: str = ""  # 如 cn-hangzhou
    # 服务端读写用的 Endpoint，留空按地域使用公网地址；与 OSS 同地域的 ECS 可填内网地址，如 oss-cn-hangzhou-internal.aliyuncs.com
    oss_endpoint: str = ""
    # 签名地址（浏览器直传、查看配图、大模型读图）用的公网 Endpoint；OSS_ENDPOINT 为内网地址时必填
    oss_public_endpoint: str = ""
    oss_access_key_id: str = ""
    oss_access_key_secret: str = ""
    # 对象名前缀，多套环境共用一个 Bucket 时区分，如 fg-quiz/prod
    oss_prefix: str = ""
    # 腾讯云 COS。Bucket 名称带 APPID，如 fg-quiz-1250000000；默认域名在同地域腾讯云内网会自动解析为内网地址
    cos_bucket: str = ""
    cos_region: str = ""  # 如 ap-guangzhou
    cos_secret_id: str = ""
    cos_secret_key: str = ""
    # 对象名前缀，多套环境共用一个 Bucket 时区分，如 fg-quiz/prod
    cos_prefix: str = ""
    # COS 读写超时（秒）与网络错误时的尝试次数（含读取响应体）
    cos_timeout: int = 60
    cos_attempts: int = 3
    # 构建好的前端目录（npm run build:api 的 dist）；设置后由本服务直接托管页面，Docker 镜像中为 /app/web
    static_dir: Path | None = None
    # PostgreSQL；默认连接 docker compose 中的数据库（本机 5433 端口）
    database_url: str = "postgresql+psycopg://fg_quiz:fg-quiz-local@127.0.0.1:5433/fg_quiz?sslmode=disable"
    cors_origins: list[str] = ["http://localhost:5173", "http://localhost:5174"]
    max_file_mb: int = 50
    session_hours: int = 12
    # HTTPS 部署时设为 true；本地 HTTP 开发为 false。
    cookie_secure: bool = False

    # 解析引擎：按顺序尝试，前一个不可用或失败时降级到下一个
    parser_chain: list[ParserName] = ["mineru_cloud", "lite"]
    # Word（.docx）的解析链：docx 为本地解析（文字、图片、表格，MathType 与 Word 公式转 LaTeX，不耗 MinerU 页数），
    # 内容主要是图片或公式无法转换时降级到 MinerU
    docx_parser_chain: list[ParserName] = ["docx", "mineru_cloud"]

    # MinerU 云端 https://mineru.net/apiManage
    mineru_token: str = ""
    mineru_base_url: str = "https://mineru.net"
    mineru_model_version: Literal["pipeline", "vlm"] = "vlm"
    mineru_poll_interval: float = 3.0
    mineru_timeout: float = 900.0

    # 大模型（OpenAI 兼容 /chat/completions 接口：DeepSeek、通义千问、Kimi 等）
    llm_base_url: str = ""  # 如 https://api.deepseek.com/v1
    llm_api_key: str = ""
    llm_model: str = ""  # 如 deepseek-chat、qwen-plus
    llm_timeout: float = 300.0
    # 附加到请求体的厂商参数（JSON），如通义千问关闭思考：{"enable_thinking": false}
    llm_extra_body: dict[str, Any] = {}
    # 备用模型（可选，沿用大模型的地址、Key 与附加参数）：大模型重试后仍失败、额度用完或拒绝请求时改用它
    llm_fallback_model: str = ""
    # AI 组卷可选的其他模型：模型 ID → 请求参数，沿用大模型的地址和 Key。
    compose_models: dict[str, dict[str, Any]] = {}
    # 看图模型（可选）：题目含配图时改用该模型并附上图片，如通义千问 qwen3-vl-plus；留空则大模型看不到图片。
    # 地址与 Key 留空时沿用 LLM_BASE_URL / LLM_API_KEY；附加参数留空时沿用 LLM_EXTRA_BODY
    vision_model: str = ""
    vision_base_url: str = ""
    vision_api_key: str = ""
    vision_extra_body: dict[str, Any] | None = None
    # 图片传给模型的方式：url 为对象存储签名地址（模型服务自行下载，请求体小），base64 为内嵌图片数据；
    # auto 在使用 OSS / COS 时用 url，否则用 base64（本地存储的地址模型服务访问不到）
    vision_image_mode: Literal["auto", "url", "base64"] = "auto"
    # 每道题最多附带的图片数，控制费用
    vision_max_images: int = 6
    # 相似题语义检索（可选）：OpenAI 兼容 /embeddings；地址与 Key 留空时沿用 LLM_BASE_URL / LLM_API_KEY
    # 如通义千问：EMBEDDING_MODEL=text-embedding-v4
    embedding_model: str = ""
    # openai：OpenAI 兼容 /embeddings，可批量；multimodal：/embeddings/multimodal（如腾讯云 TokenHub
    # kinfra-vl-embedding-8b），每次请求一段文本，按 EMBEDDING_CONCURRENCY 并发；huggingface：本地模型
    embedding_provider: Literal["openai", "multimodal", "huggingface"] = "openai"
    embedding_device: str = "cpu"
    embedding_cache_dir: str = "/data/models"
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_batch: int = Field(10, ge=1)
    embedding_concurrency: int = Field(4, ge=1, le=32)
    similar_candidates: int = Field(200, ge=20, le=2000)

    # 每个进程同时执行的任务数（解析、生成答案等；批量上传时其余排队），1–10。
    # 线程池与数据库连接池按此自动放大；多个 Worker 时总并发 = Worker 数 × 该值
    worker_concurrency: int = Field(2, ge=1, le=10)
    # 任务队列：配置 REDIS_URL 后由独立 Worker 进程（python -m app.worker）执行任务，可运行多个；
    # 未配置时在网页服务进程内执行。RUN_WORKER=true 时网页服务进程也执行任务（单容器部署）
    redis_url: str = ""
    redis_prefix: str = "fg-quiz"
    run_worker: bool = False

    # 自动入库：解析完成后直接存入校本题库，只有不能直接使用的题留给人工处理：
    # 题目不完整、题干为空、公式未识别、缺少答案（AUTO_COMMIT_REQUIRE_ANSWER）、疑似重复、规则拆题未经大模型核对，或整份试卷已在试卷库中。入库后分配给教师的审核（/api/bank/review）不变
    auto_commit: bool = True
    auto_commit_require_answer: bool = True
    # 规则拆题（未配置大模型，或大模型不可用、额度用完时降级）的试卷也自动入库；默认留给人工审核
    auto_commit_rule_only: bool = False

    # Agent 精修（需要大模型）：拆题有疑点时由审卷 Agent 复核；之后每道题由一个 Agent 排版、核对或给出答案、写讲解，
    # 关闭后只做规则 + 大模型拆题
    agent_enabled: bool = True
    # 同时精修的题数，以及每道题最多几步（每步一次大模型调用）
    agent_concurrency: int = Field(10, ge=1, le=32)
    # 单题用时上限（秒）：超过后要求 Agent 立即提交，避免个别难题拖慢整份试卷
    agent_time_limit: float = Field(150, gt=0)
    agent_max_steps: int = Field(8, ge=2, le=30)
    # AI 给出的答案再独立作答一次，两次一致才算可靠；关闭后 AI 答案一律带「未经复核」提示
    agent_verify: bool = True

    # 题库巡检（需要大模型）：每天在空闲时段抽查一部分已入库的题，由 Agent 复查并修正排版、答案与讲解。
    # 先查答案有疑问、识别可靠程度低的题，再查从未巡检的；每题至少间隔 AUDIT_INTERVAL_DAYS 天。AUDIT_DAILY_QUESTIONS=0 关闭
    audit_daily_questions: int = Field(60, ge=0, le=5000)
    audit_interval_days: int = Field(90, ge=1)
    # 空闲时段（北京时间，时），可以跨零点，如 22–6；模型按峰谷计价时还会避开高峰时段，到时未查完的留到第二天
    audit_start_hour: int = Field(0, ge=0, le=23)
    audit_end_hour: int = Field(7, ge=0, le=24)

    # AI 生成答案时同时进行的请求数
    answer_concurrency: int = 3
    #  单次拆题请求最多发送的版面单元数，超过则只用规则结果
    llm_max_units: int = 800

    # 成本估算单价（留空则只统计用量，不估算费用）。按模型配置，单位：元 / 百万 tokens
    # 例：LLM_PRICES={"qwen-plus": {"input": 0.8, "output": 2, "cached_input": 0.16}}
    llm_prices: dict[str, dict[str, float]] = {}
    # MinerU 单价：元 / 页
    mineru_price_per_page: float | None = None
    currency: str = "¥"

    # 在线单价：每隔 PRICE_REFRESH_HOURS 小时（0 为不抓取）抓取各来源单价写入 model_price；
    # 每次调用按当时计费来源的单价计算定价成本写入 ai_usage。LLM_PRICES 手动配置的单价优先
    price_refresh_hours: int = 24
    # 抓取的来源：tencent 腾讯云 TokenHub 模型价格文档（元），aliyun 百炼定价页（美元），openrouter 列表价（美元）。
    # 各来源的单价都存入数据库；计算成本只用计费来源（及 LLM_PRICES 手动单价），其余作为参考
    price_sources: list[Literal["tencent", "aliyun", "openrouter"]] = ["tencent", "aliyun", "openrouter"]
    # 计费来源：auto 按 LLM_BASE_URL 判断（tokenhub.tencentmaas.com → tencent，阿里云百炼 → aliyun，其他 → openrouter）
    price_billing_source: Literal["auto", "tencent", "aliyun", "openrouter"] = "auto"
    # TokenHub 价格文档中的地域（广州 / 新加坡）
    price_tencent_region: str = "广州"
    # 百炼定价页中按地域、部署范围选取单价
    price_region: str = "Singapore"
    price_scope: str = "International"
    # 缓存命中的输入 token 按输入单价的比例计费（百炼隐式缓存为 20%），可按模型覆盖
    llm_cache_hit_ratio: float = 0.2
    llm_model_cache_ratio: dict[str, float] = {"deepseek-v4.1-flash": 0.1}

    # 页面渲染分辨率（查看原图）
    page_dpi: int = 110

    # 管理后台（/admin）：首次启动时若还没有 root 账号，用这两项创建（之后可删除，改密码请在后台操作）。
    # 也可运行 uv run python -m app.create_root EMAIL 交互创建
    console_root_email: str = ""
    console_root_password: str = ""
    console_session_hours: int = 8

    @property
    def db_url(self) -> str:
        return self.database_url

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_base_url and self.llm_api_key and self.llm_model)

    @property
    def compose_model_ids(self) -> list[str]:
        if not self.llm_enabled:
            return []
        return list(dict.fromkeys([self.llm_model, *self.compose_models]))

    @property
    def vision_enabled(self) -> bool:
        return bool(self.vision_model and (self.vision_base_url or self.llm_base_url)
                    and (self.vision_api_key or self.llm_api_key))


@lru_cache
def get_settings() -> Settings:
    return Settings()
