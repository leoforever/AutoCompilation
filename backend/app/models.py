"""
Database models for LoongArch Compile Platform
"""
from sqlalchemy import create_engine, Column, Integer, String, Text, DateTime, ForeignKey, Boolean, Index, BigInteger, Float
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
from datetime import datetime
import enum
import logging

logger = logging.getLogger(__name__)

# 加载配置文件
import os
import yaml
from pathlib import Path

# 仓库根：默认从本文件位置推断（backend/app/models.py → 往上跳 2 层是仓库根）
# 可被 COMPILE_PLATFORM_DIR 环境变量覆盖（与 setup.sh 同源）
# 用法：COMPILE_PLATFORM_DIR=/your/path python -m ...
_PROJECT_ROOT_ENV = os.environ.get("COMPILE_PLATFORM_DIR")
if _PROJECT_ROOT_ENV:
    BASE_DIR = os.path.join(_PROJECT_ROOT_ENV, "backend")
else:
    # models.py 在 backend/app/，往上两级到仓库根，再加 backend
    BASE_DIR = str(Path(__file__).resolve().parents[1])
CONFIG_PATH = os.path.join(BASE_DIR, 'config.yaml')

def load_db_config():
    """数据库配置：env > config.yaml（T-9 2026-10-26：口令出清 git 并轮换；
    口令唯 .env.compile 的 DB_PASSWORD，yaml 无值且 env 无值 → 拒绝启动）"""
    with open(CONFIG_PATH) as f:
        cfg = yaml.safe_load(f)
    db = cfg.get('database', {})
    db_type = db.get('type', 'postgresql')
    if db_type == 'postgresql':
        pg = dict(db.get('postgresql', {}) or {})
        host = os.environ.get("DB_HOST") or pg.get('host', 'localhost')
        port = os.environ.get("DB_PORT") or pg.get('port', 5432)
        user = os.environ.get("DB_USER") or pg.get('username')
        dbname = os.environ.get("DB_NAME") or pg.get('database')
        password = os.environ.get("DB_PASSWORD") or pg.get('password')
        if not password:
            raise RuntimeError(
                "DB_PASSWORD 未配置，拒绝启动。生成：bash setup.sh rotate-db-password"
                "（ALTER USER + 写 .env.compile 一步闭环），或手动 openssl rand -hex 16"
                " 追加 DB_PASSWORD=<串> 到 backend/.env.compile"
            )
        from urllib.parse import quote_plus
        return {
            'url': f"postgresql://{quote_plus(user)}:{quote_plus(str(password))}@{host}:{port}/{dbname}",
            'pool_pre_ping': True,
            'pool_recycle': 3600
        }
    elif db_type == 'sqlite':
        sqlite = db.get('sqlite', {})
        path = sqlite.get('path', './cache/compile_platform.db')
        if not os.path.isabs(path):
            path = os.path.join(BASE_DIR, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        return {
            'url': f"sqlite:///{path}",
            'check_same_thread': False
        }
    else:
        raise ValueError(f"不支持的数据库类型: {db_type}")

db_cfg = load_db_config()
# 审查 #15 修复（2026-10-23 配置链落地顺带）：旧版只展开 db_cfg.get('extra')（恒不存在）
# → pool_pre_ping/pool_recycle/check_same_thread 静默蒸发，PG 重启后死连接打 500
engine = create_engine(db_cfg['url'], **{k: v for k, v in db_cfg.items() if k != 'url'})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class CompileMode(str, enum.Enum):
    CONTAINER = "container"
    LOCAL = "local"


class TaskStatus(str, enum.Enum):
    SUBMITTED = "submitted"
    COMPILING = "compiling"
    SUCCESS = "success"
    FAILED = "failed"


class TicketStatus(str, enum.Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    RESOLVED = "resolved"
    CLOSED = "closed"


class ExperienceStatus(str, enum.Enum):
    SUBMITTED = "submitted"
    UNDER_REVIEW = "under_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    SYNCED = "synced"
    # 已被新版本/删除取代（旧 approved 行被新 approve 或被删 Skill 级联清时标）
    SUPERSEDED = "superseded"


class UserRole(str, enum.Enum):
    USER = "user"
    ADMIN = "admin"

# 兼容字符串存储
UserRoleStr = {"user": UserRole.USER, "admin": UserRole.ADMIN}


# ==================== 数据库表定义 ====================

class User(Base):
    __tablename__ = "users"

    user_id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    original_username = Column(String(50), nullable=True)  # 软删时原名快照（用于恢复 / 审计 / 显示）
    password_hash = Column(String(255), nullable=False)
    role = Column(String(20), default="user", nullable=False)  # user | admin
    created_at = Column(DateTime, default=datetime.utcnow)
    last_active = Column(DateTime, default=datetime.utcnow)
    is_active = Column(Boolean, default=True)
    # 软删：NULL = 正常；非 NULL = 注销时间（行不删、引用不断、统计可用）
    # 删除时同时：is_active=False + 改名 deleted_<uid>_<ts>（释放 username unique）+ 清空 password_hash
    deleted_at = Column(DateTime, nullable=True)
    deleted_by = Column(Integer, ForeignKey("users.user_id"), nullable=True)  # 谁操作的（admin 注销他人/自己）

    # 注册审批流（12-01）：存量/admin 直建恒 approved（默认值即回填），
    # 自助注册= pending；pending/rejected 一律进不了 login
    email = Column(String(120), nullable=True)
    real_name = Column(String(50), nullable=True)
    department = Column(String(80), nullable=True)
    reg_status = Column(String(16), default="approved", nullable=False)  # pending|approved|rejected
    reg_meta = Column(Text, default="")   # JSON: {disclaimer_version, accepted_at, ip, reject_reason?, resubmit_count?}

    # 关系
    compile_tasks = relationship("CompileTask", back_populates="user")
    tickets = relationship("Ticket", back_populates="user")
    experiences = relationship("Experience", back_populates="user", foreign_keys="[Experience.user_id]")
    audit_logs = relationship("AuditLog", back_populates="user")



class ArtifactIndex(Base):
    """产物复用库账本（P1，11-03 总设计 §2）：行=一个可复用文件。
    AI 永不接触本表（AI 只读 /work/cache 与 INDEX.md）；hits/last_used_at
    由引擎扫命令被动记账；库的生死归管理员（无自动逐出，11-03 拍板）。
    status：pending=待晋升(等审批) approved=在架 rejected=驳回留痕 ""=存量/上传直入。"""
    __tablename__ = "artifact_index"

    id = Column(Integer, primary_key=True)
    name = Column(String(200), index=True)              # 货架文件名（带版本，命名规则见总档§5）
    name_norm = Column(String(200), index=True)         # 归一软件名（匹配/目录键）
    version = Column(String(100), default="")
    system_id = Column(Integer, index=True)             # 复用必须同系统（分池第一道隔离）
    kind = Column(String(20), default="other")          # whl/tgz/rpm/binary/node_binding/so/a/tool
    origin = Column(String(10), default="task")         # task=晋升 | upload=管理员
    status = Column(String(12), default="")             # pending|approved|rejected|""
    audience = Column(String(8), default="both")        # 货架v2 用途：both=人+AI / ai=仅供复用 / human=仅供下载；""存量=both 语义
    source_task_id = Column(Integer, nullable=True)
    source_task_key = Column(String(50), default="")
    uploader = Column(String(50), default="")
    build_env = Column(Text, default="")                # meta.toolchain JSON（ABI 决策依据）
    image = Column(String(200), default="")
    cache_path = Column(String(400), default="")        # approved 后相对 cache 根；pending 空
    size_bytes = Column(BigInteger, default=0)
    glibc_requires = Column(String(20), default="")   # 运行需求下限（入库时 objdump 机提，不信自报；公共池配给判据）
    runtime_env = Column(Text, default="")            # meta.runtime_libs JSON（运行期共享库需求，RUN.md 同源；货架展示+复用预检）
    visible_systems = Column(Text, default="")        # 12-16 适用系统覆盖层：JSON 数组（显式勾选=跨池可见）；空=原分池/配给行为
    hits = Column(Integer, default=0)
    views = Column(Integer, default=0)               # 查阅计数（cat/ls/tar -t；与 hits=消费分开，11-04 拍板）
    # 人气账（11-25 拍板）：人下载次数——与 hits/views"机器账"严格分列，互不掺水
    dl_count = Column(Integer, default=0)
    dl_last_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    source_commit = Column(String(64), default="")   # 身份钉①：产出货的源码 commit（晋升自 state）
    sha256 = Column(String(64), default="")          # 身份钉②：平台自算文件指纹（不信 AI 自报；审批复核）
    note = Column(String(300), default="")
    created_at = Column(DateTime, default=datetime.utcnow)   # 全链 naive UTC 纪律
    deleted_at = Column(DateTime, nullable=True)


class TargetSystem(Base):
    __tablename__ = "target_systems"

    system_id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False)  # 如：openEuler 24.03 LTS
    base_image = Column(String(255), nullable=False)  # Docker/Podman 镜像（不含 tag）
    glibc_version = Column(String(20), default="")    # 系统 glibc 基线（11-05 公共池配给闸：SP2=2.38 等，管理员填）
    pkg_format = Column(String(10), default="")       # 包格式 rpm/deb（11-17 交付矩阵：货架格式过滤+AI 产包指向；空=未知不过滤）
    arch = Column(String(20), default="loongarch64")  # 目标 CPU 架构（11-26 多执行机：选机第④硬过滤依据；存量全是龙芯镜像，默认值零行为变化）
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    compile_tasks = relationship("CompileTask", back_populates="system")


class TaskLlmStats(Base):
    """任务 LLM 用量账（11-23 token-stats-design.md）：一任务×一模型一行。

    只存数字不存 prompt——无敏感数据入表。stage5 周期 flush + 终 flush 覆盖式
    upsert（快照=实例全量累计，天然幂等无双计）。熔断切备用按 model 分桶两行并存。
    """
    __tablename__ = "task_llm_stats"

    task_id = Column(Integer, ForeignKey("compile_tasks.id"), primary_key=True)
    model = Column(String(40), primary_key=True)          # slot.id（qwen-flash/minimax-m31）
    calls = Column(Integer, default=0)
    input_tokens = Column(BigInteger, default=0)
    output_tokens = Column(BigInteger, default=0)
    reasoning_tokens = Column(BigInteger, default=0)      # 输出中的思考部分
    cache_read_tokens = Column(BigInteger, default=0)     # 输入中的缓存命中（DEMO-4 实证字段）
    llm_seconds = Column(Float, default=0.0)              # 含闸内等待的墙钟
    llm_wait_s = Column(Float, default=0.0)               # 其中节流等待
    usage_missing = Column(Boolean, default=False)        # 连续零 usage=网关不回账；防"没数"读成"没花钱"
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CompileTask(Base):
    __tablename__ = "compile_tasks"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(String(50), unique=True, index=True, nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    system_id = Column(Integer, ForeignKey("target_systems.system_id"), nullable=False)
    software_name = Column(String(100), nullable=False)
    source_type = Column(String(20), nullable=False)
    source_path = Column(String(255))
    # 上传源码包指纹（upload 路身份链，11-04 拍板）：落盘即算，"产物=哪包编的"硬证
    source_sha256 = Column(String(64), default="")
    git_url = Column(String(500))
    git_branch = Column(String(100))
    build_args = Column(Text)  # JSON 字符串
    compile_mode = Column(String(20), default="container")
    status = Column(String(20), default="submitted")
    matched_skills = Column(Text)  # JSON 字符串：匹配的 Skill ID 列表
    depend_tree = Column(Text)  # JSON 字符串：依赖树
    log_output = Column(Text)  # 编译日志
    artifact_path = Column(Text)  # 产物路径 JSON 列表（多产物时 > 255 字符，不能用 String(255)）
    error_message = Column(Text)
    container_id = Column(String(64))  # 编译容器 ID（cancel 时用于 docker stop）
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    started_at = Column(DateTime)
    completed_at = Column(DateTime)
    # 软删（admin 删除功能 2026-10-30）：行保留、外键零破坏；purge 才清磁盘/容器
    deleted_at = Column(DateTime)
    # 阶段5 子阶段（2026-11-02）：编译/验证分段——编译成功但验证失败时产物仍保留可下载
    compiled_ok = Column(Boolean, default=False)      # 5-编译 子阶段是否绿
    verified_ok = Column(Boolean, default=False)      # 5-验证 子阶段是否绿
    artifact_partial = Column(Boolean, default=False)  # 产物=未验证半成品（下载需标注）
    phase_state = Column(Text)                        # JSON：子阶段快照（只存 5-compile/5-verify）
    duration_seconds = Column(Integer)
    executor_id = Column(Integer)               # 派单归属（11-26 多执行机；NULL/0=本机存量）——观测+重试排除依据

    # 关系
    user = relationship("User", back_populates="compile_tasks")
    system = relationship("TargetSystem", back_populates="compile_tasks")
    ticket = relationship("Ticket", back_populates="task", uselist=False)
    experience = relationship("Experience", back_populates="task", uselist=False)


class TaskLedger(Base):
    """任务机器台账（12-08 压缩免疫架构 L2，docs/context-compression-immunity-design.md §6）：
    引擎在既有里程碑点代笔记录，agent 经 get_task_ledger()/system 投影读取。
    设计对立点：摘要=让 LLM 回忆（有损），台账=平台记录（无损、机器代笔、
    agent 躺平账也在）。行量级=每任务几十条，暂不建 FK（retry 复制简单）。"""
    __tablename__ = "task_ledger"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(String(50), index=True, nullable=False)
    ts = Column(DateTime, default=datetime.utcnow, nullable=False)   # 全链 naive UTC
    kind = Column(String(20), nullable=False)   # stage|artifact|verify|skill|promote
    event = Column(String(300), nullable=False)  # 事件名/关键行（≤300）
    detail = Column(Text, default="")            # 关键数值原文（文件名/计数/结论）

    def __repr__(self):
        return f"<TaskLedger {self.task_id} {self.kind} {self.event[:40]}>"


class Executor(Base):
    """执行机登记表（多执行机池，11-26 设计档 §五①/§八/§五注）：
    控制机=内置项 is_builtin（本机 docker unix socket，永远在线，选机兜底）；
    外接=裸 docker daemon + ssh 隧道起步（实测 .91 全链路 0.3s 级，TLS 备用）。
    纪律：host 路径与 NFS 挂载同路径（§二.1），docker 存储根本地大盘（§二.3）。"""
    __tablename__ = "executors"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(64), unique=True, nullable=False)       # 人话名：本机 / .91试验田
    docker_host = Column(String(255), default="")                # "" =本机 socket；或 ssh://root@ip
    arch = Column(String(20), default="loongarch64")             # 选机第④硬过滤
    images = Column(Text, default="[]")                          # JSON 镜像清单（预热能力声明=硬过滤①依据）
    nproc = Column(Integer, default=0)                           # 实际核数（限核联动/负载排序参考，登记时 ping 探或人填）
    status = Column(String(12), default="online")                # online / cooldown / removed
    cooldown_until = Column(DateTime)                            # 冷却到期时间（派失败置，选机跳过未到期）
    last_ping_at = Column(DateTime)                              # 最近心跳/自检成功时间
    note = Column(String(300), default="")
    checks = Column(Text, default="{}")        # 最近一次进池自检结果 JSON：arch/disk_free_gb/mount_ok/checked_at
    is_builtin = Column(Boolean, default=False)                  # 内置控制机=不可删，永远候选兜底
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Ticket(Base):
    __tablename__ = "tickets"

    ticket_id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("compile_tasks.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    source = Column(String(20), nullable=False)  # 来源
    status = Column(String(20), default="pending")
    title = Column(String(255), nullable=False)
    description = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    resolved_at = Column(DateTime)
    resolution = Column(Text)
    deleted_at = Column(DateTime)  # 软删，同 CompileTask  # 管理员填的解决方案（必填，admin 标记已解决时写）

    # 关系
    task = relationship("CompileTask", back_populates="ticket")
    user = relationship("User", back_populates="tickets")
    messages = relationship("TicketMessage", back_populates="ticket", order_by="TicketMessage.created_at")
    agent_record = relationship("TicketAgent", back_populates="ticket", uselist=False, cascade="all, delete-orphan")


class TicketMessage(Base):
    __tablename__ = "ticket_messages"

    id = Column(Integer, primary_key=True, index=True)
    ticket_id = Column(Integer, ForeignKey("tickets.ticket_id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    role = Column(String(20), nullable=False)
    # T8: 消息线别——chat=用户可见对话 / agent_cmd=admin→Agent 工作台指令（用户端不返回）
    kind = Column(String(12), default="chat", nullable=False)
    content = Column(Text, nullable=False)
    # T8: 用户侧已读标记（admin 回复→用户红点；打开对话面板清零）。历史行由 init 迁移全标 True
    is_read = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    ticket = relationship("Ticket", back_populates="messages")
    user = relationship("User")


class TicketAgent(Base):
    """工单答疑 agent 持久化记录（容器 + work_dir + checkpoint）

    设计目的：解决"每次接单都重新 git clone + docker run 5-30s"问题
    - container_id: 上次的容器 ID（复用时 docker start）
    - work_dir: artifacts/{task_id}-TKT{n}/ 路径（永不删；agent checkpoint 在这里）
    - checkpoint_path: langgraph state 序列化文件路径
    - skills_snapshot: 接单时一次注入的 skills 列表（resume 时一致）
    - last_error: 启动失败时记这里（admin 端可见）
    """
    __tablename__ = "ticket_agents"

    ticket_id = Column(Integer, ForeignKey("tickets.ticket_id"), primary_key=True)
    container_id = Column(String(64))
    work_dir = Column(Text)
    checkpoint_path = Column(Text)
    # checkpoint_state: langgraph state 序列化 JSON（跨进程/重启恢复多轮对话）
    checkpoint_state = Column(Text)
    # 2026-10-19 B3：agent 消息持久化（解决"退出再进 agent 消息丢"问题）
    # 存最近一轮的 messages list JSON（不存 DB ticket_messages，遵循 §62 决策）
    # admin 抽屉打开时 GET /agent/messages 拉取
    last_messages_json = Column(Text)
    skills_snapshot = Column(Text)  # JSON list[str]
    last_error = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    ticket = relationship("Ticket", back_populates="agent_record")


class Experience(Base):
    __tablename__ = "experiences"

    experience_id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("compile_tasks.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False)
    skill_name = Column(String(100), nullable=False)
    skill_type = Column(String(20), nullable=False)  # 通用/专用
    system_id = Column(Integer, ForeignKey("target_systems.system_id"), nullable=False)
    status = Column(String(20), default="submitted")
    skill_content = Column(Text)  # SKILL.md 内容
    rejection_reason = Column(Text)
    ticket_id = Column(Integer, ForeignKey("tickets.ticket_id"), nullable=True)  # 来源工单（工单经验专用）
    submitted_at = Column(DateTime, default=datetime.utcnow)
    reviewed_at = Column(DateTime)
    reviewer_id = Column(Integer, ForeignKey("users.user_id"))

    # 关系
    task = relationship("CompileTask", back_populates="experience")
    user = relationship("User", back_populates="experiences", foreign_keys="[Experience.user_id]")
    system = relationship("TargetSystem")
    reviewer = relationship("User", foreign_keys="[Experience.reviewer_id]")


class Skill(Base):
    __tablename__ = "skills"

    skill_id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), unique=True, nullable=False)
    type = Column(String(20), nullable=False)
    description = Column(Text)
    system_ids = Column(Text)  # JSON 字符串：适用的系统 ID 列表
    version = Column(String(20))
    skill_content = Column(Text)  # SKILL.md 内容（DB 备份用，磁盘为准）
    script_content = Column(Text)  # run.sh 脚本内容
    is_active = Column(Boolean, default=True)
    # 来源：admin（管理页面创建）/ experience（用户提交经验通过审核）
    # 默认 admin；老记录没填也按 admin 视之
    source = Column(String(20), default="admin")
    # 软删：磁盘文件被删后，reconcile 把 deleted_at 设上（DB 行保留作备份）
    # 恢复 = write_skill_to_disk + deleted_at = None
    # 永久删除 = db.delete()（admin 手动操作）
    deleted_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = Column(Integer, ForeignKey("users.user_id"))

    # 关系
    creator = relationship("User")


class Notification(Base):
    """站内消息提醒（T12 2026-10-28 →references/notify-design-20261028.md）

    append-only + 例外 update 路径（ticket_reply ×N 合并计数、置读 read_at）。
    link=前端路由串（点击跳转）；一期无 WS 实时推，route change 拉取。"""
    __tablename__ = "notifications"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=False, index=True)
    type = Column(String(20), nullable=False)      # task_done | ticket_reply | exp_result
    title = Column(String(200), nullable=False)
    body = Column(Text)
    link = Column(String(200))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    read_at = Column(DateTime, nullable=True)      # NULL=未读；naive UTC 纪律

    __table_args__ = (Index("ix_notifications_user_read", "user_id", "read_at"),)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    # T10（2026-10-27）：user_id 可空——登录失败时账号可能不存在，无主可挂
    user_id = Column(Integer, ForeignKey("users.user_id"), nullable=True)
    action = Column(String(100), nullable=False, index=True)  # 操作类型（T10 加索引）
    target_type = Column(String(50))  # 目标类型：task/ticket/experience/user
    target_id = Column(Integer)
    # T10：业务号（T-…/工单号/skill 名）——界面只显它，内部整数 ID 不上界面
    target_key = Column(String(100))
    details = Column(Text)  # JSON 字符串
    ip_address = Column(String(50))
    created_at = Column(DateTime, default=datetime.utcnow, index=True)

    user = relationship("User", back_populates="audit_logs")


# ==================== 初始化函数 ====================

def _safe_add_column(table_name: str, column_name: str, ddl_type: str):
    """幂等 ALTER TABLE ADD COLUMN（PostgreSQL / SQLite 都吃）"""
    from sqlalchemy import text, inspect
    insp = inspect(engine)
    if column_name in {c["name"] for c in insp.get_columns(table_name)}:
        return  # 已存在
    with engine.begin() as conn:
        conn.execute(text(f'ALTER TABLE {table_name} ADD COLUMN {column_name} {ddl_type}'))
    logger.info("Added column %s.%s (%s)", table_name, column_name, ddl_type)


def _safe_drop_column(table_name: str, column_name: str):
    """幂等 ALTER TABLE DROP COLUMN（PostgreSQL/SQLite 都吃）"""
    from sqlalchemy import text, inspect
    insp = inspect(engine)
    if column_name not in {c["name"] for c in insp.get_columns(table_name)}:
        return  # 不存在，no-op
    with engine.begin() as conn:
        # PG 用 DROP COLUMN；SQLite 也支持，括号防 keyword
        conn.execute(text(f'ALTER TABLE {table_name} DROP COLUMN "{column_name}"'))
    logger.info("Dropped column %s.%s", table_name, column_name)


def ensure_softdelete_columns():
    """软删两列幂等 DDL（_safe_add_column 同族；存量行 NULL=未删，无需回填）"""
    _safe_add_column("compile_tasks", "deleted_at", "TIMESTAMP")
    _safe_add_column("tickets", "deleted_at", "TIMESTAMP")
    # 多执行机池（11-26）：任务归属列 + 目标系统架构列（存量默认龙芯=零行为变化）
    _safe_add_column("compile_tasks", "executor_id", "INTEGER")
    _safe_add_column("target_systems", "arch", "VARCHAR(20) DEFAULT 'loongarch64'")
    _safe_add_column("executors", "checks", "TEXT DEFAULT '{}'")
    with engine.begin() as conn:      # 存量系统行补默认（ADD COLUMN 带 DEFAULT 在 PG 已回填，此处兜空）
        from sqlalchemy import text as _t0
        conn.execute(_t0("UPDATE target_systems SET arch='loongarch64' "
                         "WHERE arch IS NULL OR arch=''"))
    # 注册审批流（12-01）：users 五列（DEFAULT 'approved' 使存量行天然回填，
    # admin/直建账号不受影响）；email 部分唯一索引——软删行不挡重注册
    _safe_add_column("users", "email", "VARCHAR(120)")
    _safe_add_column("users", "real_name", "VARCHAR(50)")
    _safe_add_column("users", "department", "VARCHAR(80)")
    _safe_add_column("users", "reg_status", "VARCHAR(16) DEFAULT 'approved'")
    _safe_add_column("users", "reg_meta", "TEXT DEFAULT ''")
    with engine.begin() as conn:
        from sqlalchemy import text as _t1
        # 邮箱部分唯一索引（12-03 收口：谓词补 reg_status<>'rejected'，
        # 与 auth.register 预检同口径——被驳回的申请不占邮箱坑；
        # 同邮箱"一在册+若干驳回档案"并存，按邮箱查人必须带 reg_status 条件）
        _row = conn.execute(_t1("SELECT indexdef FROM pg_indexes WHERE indexname='ux_users_email_active'")).first()
        if _row is None or "reg_status" not in _row[0]:
            conn.execute(_t1("DROP INDEX IF EXISTS ux_users_email_active"))
            conn.execute(_t1("CREATE UNIQUE INDEX ux_users_email_active ON users (email) "
                             "WHERE email IS NOT NULL AND deleted_at IS NULL AND reg_status <> 'rejected'"))


def seed_builtin_executor():
    """内置执行机=控制机自身（幂等 seed）：选机永远有兜底项，池子不会因
    外接机全灭而停摆；不可删（admin 端点拒）。"""
    from sqlalchemy import text as _t
    with engine.begin() as conn:
        conn.execute(_t(
            "INSERT INTO executors (name, docker_host, arch, status, is_builtin, nproc, "
            " images, note, created_at, updated_at) "
            "SELECT '控制机(本机)', '', 'loongarch64', 'online', TRUE, 0, '[]', "
            "       '内置=本机 docker unix socket，永远候选，不可删除', "
            "       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
            "WHERE NOT EXISTS (SELECT 1 FROM executors WHERE is_builtin = TRUE)"))


def ensure_artifact_identity_columns():
    """产物账本身份/查用列（11-04 补刀：commit+sha256 硬钉、views 与 hits 分账）"""
    _safe_add_column("artifact_index", "source_commit", "VARCHAR(64) DEFAULT ''")
    _safe_add_column("artifact_index", "sha256", "VARCHAR(64) DEFAULT ''")
    _safe_add_column("artifact_index", "views", "INTEGER DEFAULT 0")
    _safe_add_column("compile_tasks", "source_sha256", "VARCHAR(64) DEFAULT ''")
    # 公共池三层闸（11-05 用户指出"SP2 产物老 Loongnix 跑不了"后的配给设计）
    _safe_add_column("target_systems", "glibc_version", "VARCHAR(20) DEFAULT ''")
    _safe_add_column("artifact_index", "glibc_requires", "VARCHAR(20) DEFAULT ''")
    # RUN.md 运行依赖（一期二期）：meta.runtime_libs 落库，与 toolchain 分列各表语义
    _safe_add_column("artifact_index", "runtime_env", "TEXT DEFAULT ''")
    # 交付矩阵（11-17）：目标系统包格式登记（rpm/deb），空=未知=按现行行为不过滤
    _safe_add_column("target_systems", "pkg_format", "VARCHAR(10) DEFAULT ''")


def ensure_stage5_phase_columns():
    """阶段5 子阶段四列幂等 DDL（2026-11-02；存量行默认 false/null=未分段，不回填）"""
    _safe_add_column("compile_tasks", "compiled_ok", "BOOLEAN DEFAULT FALSE")
    _safe_add_column("compile_tasks", "verified_ok", "BOOLEAN DEFAULT FALSE")
    _safe_add_column("compile_tasks", "artifact_partial", "BOOLEAN DEFAULT FALSE")
    _safe_add_column("compile_tasks", "phase_state", "TEXT")
    # 货架 v2（11-25）：用途列，DEFAULT 'both'=存量/上传行为逐字不变（设计档 §2）
    _safe_add_column("artifact_index", "audience", "VARCHAR(8) NOT NULL DEFAULT 'both'")
    # 下载统计（11-25）：幂等两列，存量=0 次无需回填
    _safe_add_column("artifact_index", "dl_count", "INTEGER DEFAULT 0")
    _safe_add_column("artifact_index", "dl_last_at", "TIMESTAMP")
    _safe_add_column("artifact_index", "visible_systems", "TEXT DEFAULT ''")


def _relax_auditlog_user_notnull():
    """T10：存量 audit_logs.user_id 解 NOT NULL（超出 _safe_add_column 能力的已有列约束变更，
    显式幂等 SQL；PG 对已 nullable 是 no-op）"""
    from sqlalchemy import text
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE audit_logs ALTER COLUMN user_id DROP NOT NULL"))
    except Exception as e:
        logger.warning("[init_db] audit_logs.user_id 解 NOT NULL 跳过: %s", e)


def _ensure_audit_indexes():
    """T10：审计查询三索引（CREATE INDEX IF NOT EXISTS，PG/SQLite3 均幂等）"""
    from sqlalchemy import text
    try:
        with engine.begin() as conn:
            for stmt in (
                "CREATE INDEX IF NOT EXISTS ix_audit_created_at ON audit_logs (created_at)",
                "CREATE INDEX IF NOT EXISTS ix_audit_user_id ON audit_logs (user_id)",
                "CREATE INDEX IF NOT EXISTS ix_audit_action ON audit_logs (action)",
            ):
                conn.execute(text(stmt))
    except Exception as e:
        logger.warning("[init_db] audit 索引跳过: %s", e)


def init_db():
    """初始化数据库（创建所有表 + 幂等迁移 + 种子数据）"""
    Base.metadata.create_all(bind=engine)
    # 幂等迁移：新增字段（老库升级用）
    _safe_add_column("skills", "source", "VARCHAR(20) DEFAULT 'admin'")
    _safe_add_column("skills", "deleted_at", "TIMESTAMP NULL")
    _safe_add_column("tickets", "resolution", "TEXT")
    # 幂等迁移：删字段
    _safe_drop_column("skills", "sync_status")
    # 2026-10-13: TargetSystem 简化（drop arch / tag，只用 name + base_image）
    # 2026-11-26 反转一半：多执行机池需要 arch（异构选机第④硬过滤）——不再 drop，
    # 改由 ensure 迁移补回（带 loongarch64 默认值）；tag 维持退役
    _safe_drop_column("target_systems", "tag")
    # 2026-10-16: User 软删（deleted_at + deleted_by + original_username）
    _safe_add_column("users", "deleted_at", "TIMESTAMP NULL")
    _safe_add_column("users", "deleted_by", "INTEGER NULL")
    _safe_add_column("users", "original_username", "VARCHAR(50) NULL")
    # 2026-10-20: 工单经验统一走 experience 审批流（ticket_id 标识来源工单）
    _safe_add_column("experiences", "ticket_id", "INTEGER NULL")
    # T8 工单对话线：ticket_messages.is_read（2026-10-22）。存量历史消息一律标已读，
    # 防功能上线瞬间满屏红点（用户拍板）；新 admin 回复默认未读由写入侧显式置 False
    # 回填由 DDL 的 DEFAULT TRUE 天然完成（ADD COLUMN 存量行自动填默认值，无需 UPDATE；
    # 别在这写 db.execute——init_db 作用域没有 session，2026-10-22 启动炸 NameError 教训）
    _safe_add_column("ticket_messages", "is_read", "BOOLEAN NOT NULL DEFAULT TRUE")
    _safe_add_column("ticket_messages", "kind", "VARCHAR(12) NOT NULL DEFAULT 'chat'")
    # T10 操作审计（2026-10-27）：存量库幂等三段——新库由 create_all 成型，这里全 no-op
    _safe_add_column("audit_logs", "target_key", "VARCHAR(100)")
    ensure_softdelete_columns()
    ensure_stage5_phase_columns()
    ensure_artifact_identity_columns()
    _relax_auditlog_user_notnull()
    _ensure_audit_indexes()
    seed_builtin_executor()   # 多执行机池（11-26）：内置本机项幂等 seed（create_all 已建表）
    logger.info("Database initialized")


def get_db():
    """获取数据库会话"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
