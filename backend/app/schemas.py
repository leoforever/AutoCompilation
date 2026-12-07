"""
Pydantic schemas for request/response validation
"""
import json
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator
from typing import Optional, List, Any, Union
from datetime import datetime
from app.models import CompileMode, TaskStatus, TicketStatus, ExperienceStatus, UserRole


# ==================== 用户相关 ====================

class UserCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=6)
    role: UserRole = UserRole.USER


class RegisterRequest(BaseModel):
    """自助注册（12-01 审批流）：字段全机械校验；密码强度比 admin 直建更严
    （≥8 且字母+数字+符号），存量/admin 路径不经过本模型=零扰动。"""
    model_config = ConfigDict(str_strip_whitespace=True)
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=8)
    email: str = Field(..., min_length=5, max_length=120)
    real_name: str = Field(..., min_length=2, max_length=50)
    department: str = Field(..., min_length=2, max_length=80)
    disclaimer_version: str = Field(..., min_length=1, max_length=20)

    @field_validator("password")
    @classmethod
    def _pw_strong(cls, v: str) -> str:
        import re
        if not (re.search(r"[A-Za-z]", v) and re.search(r"\d", v)
                and re.search(r"[^A-Za-z0-9]", v)):
            raise ValueError("密码需同时包含字母、数字和符号")
        return v

    @field_validator("email")
    @classmethod
    def _email_shape(cls, v: str) -> str:
        import re
        if not re.match(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", v):
            raise ValueError("邮箱格式不正确")
        return v.lower()


class UserApprove(BaseModel):
    """admin 审批注册：approve 免理由，reject 理由必填≥5字（端点校验）"""
    model_config = ConfigDict(str_strip_whitespace=True)
    action: str = Field(..., pattern="^(approve|reject)$")
    reason: str = Field("", max_length=200)


class PasswordChange(BaseModel):
    """用户自改密码（C-1：原 query 明文进 URL/access log，收进 body；
    端点当前无前端消费方，改动零波及）"""
    model_config = ConfigDict(str_strip_whitespace=True)
    old_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=6)


class UserPasswordReset(BaseModel):
    """管理员重置指定用户密码"""
    model_config = ConfigDict(str_strip_whitespace=True)
    new_password: str = Field(..., min_length=6)


class UserAdminCreate(BaseModel):
    """管理员新增用户（角色可选，默认普通用户）"""
    model_config = ConfigDict(str_strip_whitespace=True)
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=6)
    role: str = Field(default="user", pattern="^(user|admin)$")


class UserAdminUpdate(BaseModel):
    """管理员编辑用户（角色 + 启用/禁用，均可选）"""
    role: Optional[str] = Field(default=None, pattern="^(user|admin)$")
    is_active: Optional[bool] = None


class UserLogin(BaseModel):
    username: str
    password: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    user_id: int
    username: str
    role: UserRole
    last_active: Optional[datetime]
    is_active: bool


# ==================== 目标系统 ====================

class TargetSystemCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(..., min_length=1, max_length=100)
    # 镜像（不含 tag，admin 写完整 image:tag 字符串，如 loongnix-build:23.2）
    # 默认值给老数据迁移兜底（init_db seed 走老 path 时不写也会用默认）
    base_image: str = Field(default="loongnix-build:23.2", min_length=1)
    glibc_version: str = Field(default="", max_length=20)   # 11-05 公共池配给基线（SP2=2.38）
    pkg_format: str = Field(default="", pattern="^(|rpm|deb)$")  # 11-17 交付矩阵（空=未知不过滤）
    arch: str = Field(default="loongarch64", max_length=20)   # 11-26 多执行机：选机第④硬过滤（默认龙芯=存量零变化）


class TargetSystemUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    base_image: Optional[str] = Field(None, min_length=1)
    glibc_version: Optional[str] = Field(None, max_length=20)   # 空串=显式清空基线
    pkg_format: Optional[str] = Field(None, pattern="^(|rpm|deb)$")  # 11-17 交付矩阵
    arch: Optional[str] = Field(None, max_length=20)
    is_active: Optional[bool]


class ArtifactBatchRequest(BaseModel):
    """货架批量操作（11-06 拍板：pending 积压逐件点之痛）。上限 100 防误刷大事务面。"""
    ids: List[int]
    reason: str = "批量驳回"      # reject 用
    audience: str = "both"        # 货架v2：approve 用（both/ai/human 三去向）
    purge: bool = False           # delete 用；前端预览默认不勾


class ArtifactDedupeRequest(BaseModel):
    """重复合并（货架卫生 D2，11-25）：keep_id 保留，同系统同 sha 其余并账软删。"""
    keep_id: int


class TargetSystemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    system_id: int
    name: str
    base_image: str
    glibc_version: str = ""
    pkg_format: str = ""     # 11-17 交付矩阵 rpm/deb/空
    arch: str = "loongarch64"   # 11-26 多执行机（选机第④硬过滤依据）
    is_active: bool
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

# ==================== 编译任务 ====================

class CompileTaskCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    system_id: int
    software_name: str = Field(..., min_length=1, max_length=100)
    source_type: str = Field(..., pattern="^(upload|git)$")
    source_path: Optional[str] = None
    git_url: Optional[str] = None

    @field_validator("git_url")
    @classmethod
    def _git_url_scheme(cls, v):
        # 3f（2026-10-23）：仅 http(s)/git 协议。file://可 clone 宿主机任意 git 仓
        # （含他人任务源码），ssh://带宿主 key 可内网横探测；git:// 必须放行
        # （skaware 系源码 443 被墙时唯一通道，93/801346 实测）。
        import re as _re
        if v and not _re.match(r"^(https?|git)://", v):
            raise ValueError("git_url 仅支持 http(s):// 或 git:// 协议")
        return v

    @field_validator("source_path")
    @classmethod
    def _source_path_scope(cls, v):
        # 3a：source_path 只允许平台 artifacts 区（upload 落盘 sources/ 或任务工作区），
        # 防"提交任务指向宿主机任意路径"的读取通道。resolve 后判前缀（兼容符号链接目录）。
        if not v:
            return v
        import os as _os
        # 与引擎同口径：公共权威 config.artifacts_dir（config 不依赖 models/schemas，无环）
        try:
            from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有
            root = str(_artifacts_dir().resolve())
        except Exception:
            root = _os.path.realpath(_os.path.join(
                _os.path.dirname(_os.path.abspath(__file__)), "..", "..", "artifacts"))
        rp = _os.path.realpath(v)
        try:
            ok = _os.path.commonpath([root, rp]) == root
        except ValueError:
            ok = False
        if not ok:
            raise ValueError("source_path 仅允许指向平台 artifacts 目录内")
        return v
    git_branch: Optional[str] = "main"
    build_args: Optional[dict] = None
    compile_mode: CompileMode = CompileMode.CONTAINER


class CompileTaskRetry(BaseModel):
    """重试可编辑弹框载荷（11-20 设计 B）：全部可选，收到才覆盖、没收到沿用原值。
    source_path 不在覆盖面——换源码包=走上传端点新建任务，retry 只复用原包。"""
    model_config = ConfigDict(str_strip_whitespace=True)
    software_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    git_url: Optional[str] = None
    git_branch: Optional[str] = Field(default=None, max_length=100)

    @field_validator("git_url")
    @classmethod
    def _git_url_scheme(cls, v):
        # 与 CompileTaskCreate/3f 同口径：重试不得绕过协议白名单
        import re as _re
        if v and not _re.match(r"^(https?|git)://", v):
            raise ValueError("git_url 仅支持 http(s):// 或 git:// 协议")
        return v


class LlmStatRow(BaseModel):
    """任务 LLM 用量一行（11-23 设计档 token-stats-design.md，一任务×一模型）"""
    model_config = ConfigDict(from_attributes=True)
    model: str
    calls: int = 0
    input: int = 0
    output: int = 0
    reasoning: int = 0        # 输出中的思考部分
    cache_read: int = 0       # 输入中的缓存命中
    seconds: float = 0.0
    wait_s: float = 0.0
    usage_missing: bool = False   # 连续零 usage=网关不回账，防"没数"读成"没花钱"


class CompileTaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    task_id: str
    user_id: int
    system_id: int
    # 目标系统名（从 TargetSystem.name 拼进来，list/get 端点 join 后填）
    system_name: Optional[str] = None
    software_name: str
    source_type: str
    source_path: Optional[str]
    git_url: Optional[str]
    git_branch: Optional[str]
    compile_mode: CompileMode
    # status 用 str 而非 TaskStatus 枚举：支持 cancelled（用户主动取消）
    # 是合法状态但不在原枚举里，序列化用 str 避免 500
    status: str
    # matched_skills 列是 Text（JSON 字符串 list[str]，2026-10-20 起落 agent 实际读过的 SKILL.md 名单）
    # 声明成 dict 会在非空值时 Pydantic 校验 500——用 str，前端 JSON.parse
    matched_skills: Optional[str]
    depend_tree: Optional[dict]   # ORM 为 Text 存 JSON str；validator 出参对齐 dict（11-04 血缘首次写值暴露）
    artifact_path: Optional[str]
    bundle_size: Optional[int] = None  # artifacts.tar.gz 真实字节数=下载传输量（非 ORM 列，路由注入）
    # 阶段5 子阶段（2026-11-02）：编译/验证分段 + 未验证产物标记
    compiled_ok: bool = False
    verified_ok: bool = False
    artifact_partial: bool = False
    phase_state: Optional[str]
    username: Optional[str] = None   # 11-23 任务管理"提交人"列（列表端点批量注入）
    executor_name: Optional[str] = None   # 11-26 多执行机：派单归属（列表端点批量注入；None=本机）
    llm_stats: List["LlmStatRow"] = []   # 11-23 任务 LLM 用量账（无账=空列表）

    @field_validator("depend_tree", mode="before")
    @classmethod
    def _parse_depend_tree(cls, v):
        """ORM Text 列存 JSON 字符串；出参契约保持 dict（str 直喂 dict 字段=11-04 任务列表 500 事故）。
        坏 JSON 返回 None 不炸——血缘是可观测数据，解析失败不该拖垮整个列表页。"""
        if isinstance(v, str):
            import json as _j
            try:
                return _j.loads(v)
            except ValueError:
                return None
        return v
    error_message: Optional[str]
    created_at: datetime
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    duration_seconds: Optional[int]
    updated_at: Optional[datetime]

    @field_serializer('created_at', 'updated_at', 'started_at', 'completed_at', check_fields=False)
    def _serialize_dt(self, v):
        """DB 写的是 datetime.utcnow()（naive UTC）；序列化时加 'Z' 后缀

        前端 new Date(...Z) 正确解析为 UTC，toLocaleString 自动转本地时区
        naive datetime（无 tzinfo）一律当 UTC 处理
        """
        if v is None:
            return None
        if v.tzinfo is None:
            return v.isoformat() + 'Z'
        return v.isoformat()



class CompileTaskListResponse(BaseModel):
    total: int
    tasks: List[CompileTaskResponse]


# ==================== 工单 ====================

class TicketCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    task_id: int
    source: str = Field(..., pattern="^(cloud|client)$")
    title: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None  # 选填（用户可以留空，附 build.log 末 50 行兜底）
    include_log_tail: bool = True       # 描述空时是否附日志


class TicketMessageCreate(BaseModel):
    content: str = Field(..., min_length=1)


class TicketResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    ticket_id: int
    task_id: int
    user_id: int
    source: str
    status: TicketStatus
    title: str
    description: Optional[str]
    created_at: datetime
    updated_at: datetime
    resolved_at: Optional[datetime]
    messages: List[dict]


# ==================== 经验 ====================

class ExperienceSubmit(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    task_id: int
    skill_name: str = Field(..., min_length=1, max_length=100)
    skill_type: str = Field(..., pattern="^(generic|specific)$")
    system_id: int
    skill_content: str = Field(..., min_length=1)


class ExperienceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    experience_id: int
    task_id: int
    user_id: int
    skill_name: str
    skill_type: str
    system_id: int
    status: ExperienceStatus
    submitted_at: datetime
    reviewed_at: Optional[datetime]
    # 来源工单（工单经验专用；用户经验为 None）
    ticket_id: Optional[int] = None
    # SKILL.md 内容（经验贡献核心字段，列表接口也返方便前端预览）
    # 体量：单条经验 markdown 通常 < 10KB，可接受
    skill_content: Optional[str] = None
    rejection_reason: Optional[str] = None



# ==================== Skill ====================

class SkillCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(..., min_length=1, max_length=100)
    type: str = Field(..., pattern="^(generic|specific)$")
    description: Optional[str]
    system_ids: List[Union[int, str]]   # 12-04 丙案：兼容 "all" 通配（含未来新建系统）
    # version 列 String(20)：schema 先拦超长，防 DB 层"值太长"500（同 SkillUpdate，2026-10-21）
    version: Optional[str] = Field(None, max_length=20)
    skill_content: str
    script_content: Optional[str] = None


class SkillUpdate(BaseModel):
    # 全部 = None：Pydantic v2 里 Optional[X] 无默认值=必填字段，
    # 前端编辑表单不带 is_active/部分字段 → 422 Field required → 用户端显示"网络错误"（2026-10-21 事故）
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    description: Optional[str] = None
    system_ids: Optional[List[Union[int, str]]] = None   # "all" 通配见 SkillCreate（12-04 丙案）
    # version 列 String(20)：超长会在 DB 层炸 500"值太长了(20)"（2026-10-21 实测），schema 先拦成 422 可读错误
    version: Optional[str] = Field(None, max_length=20)
    is_active: Optional[bool] = None
    skill_content: Optional[str] = None


class SkillResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    skill_id: int
    name: str
    type: str
    description: Optional[str]
    # system_ids 持久化时是 JSON 字符串（'[]' / '[1,2]'），model_validate 直接拿 ORM
    # 字段会是 str。接受 str/None/list，缺省空 list。
    system_ids: List[Union[int, str]] = []   # 12-04：可含 "all" 通配项
    version: Optional[str]
    is_active: bool
    source: Optional[str] = "admin"  # admin | experience
    # 列表接口返这两个字段可能让响应变大，但前端 editSkill 需要填充编辑器；
    # 如果嫌大可以另开 /admin/skills/{id} 详情接口
    skill_content: Optional[str] = ""
    script_content: Optional[str] = ""
    deleted_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime

    @field_validator("system_ids", mode="before")
    @classmethod
    def _parse_system_ids(cls, v):
        def _one(x):
            try:
                return int(x)
            except (ValueError, TypeError):
                s = str(x).strip().lower()
                return "all" if s == "all" else None   # 12-04：'all' 通配保真，杂值丢弃
        if v is None or v == "":
            return []
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    return [y for y in (_one(x) for x in parsed) if y is not None]
            except (json.JSONDecodeError, ValueError, TypeError):
                return []
            return []
        if isinstance(v, list):
            return [y for y in (_one(x) for x in v) if y is not None]
        return []


# ==================== 统计 ====================

class StatsOverview(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    success_rate: float
    total_tasks: int
    total_experiences: int
    active_users: int
    recent_success_rate_trend: List[dict]
    top_errors: List[dict]
    cluster_nodes: List[dict]
    skill_sync_summary: dict


# ==================== 认证相关 ====================

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 86400


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    user_id: int
    username: str
    role: str
    is_active: bool
    last_active: Optional[datetime] = None
    email: Optional[str] = None
    real_name: Optional[str] = None
    department: Optional[str] = None
    reg_status: Optional[str] = "approved"


class LoginResponse(BaseModel):
    code: int = 200
    message: str = "success"
    data: TokenResponse
    user: UserOut


# ==================== 统一响应 ====================

class ApiResponse(BaseModel):
    code: int = 200
    message: str = "success"
    data: Any = None


class ErrorResponse(BaseModel):
    code: int
    message: str
    detail: Optional[str] = None
