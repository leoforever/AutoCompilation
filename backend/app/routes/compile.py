"""
Compile task routes
Based on design doc section 11.1: POST /api/compile/submit, GET /api/compile/tasks

改动（集成 compile_engine 后）：
- POST /submit 现在调 task_queue.enqueue 让 worker 能抢到任务
- WS /ws/compile/log/{id} 改用 worker.BROADCASTER 实时推送
- POST /upload 新增：上传源码包 + 创建 task（source_type=upload，git 路径不变）
"""
from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect, Query, UploadFile, File, Form
from fastapi.responses import FileResponse
from pathlib import Path
from sqlalchemy.orm import Session
from typing import List, Optional
import uuid
import json
import asyncio
import re
import os
from datetime import datetime
from app.dependencies import get_current_user
from app.services.audit import log_audit
from app.models import User

from app.models import get_db, CompileTask, TaskStatus, TargetSystem, Skill, ArtifactIndex
from app.schemas import (
    CompileTaskCreate, CompileTaskRetry, CompileTaskResponse, CompileTaskListResponse,
    ApiResponse
)
from app.services import task_queue
from app.config import get_settings

router = APIRouter()


# 上传源码包允许的扩展名（白名单）
_ALLOWED_EXT = {".tar.gz", ".zip", ".tgz"}
_ALLOWED_NAME_RE = re.compile(r"^[\w\-. ]+\.(tar\.gz|zip|tgz|tar\.xz|txz)$", re.IGNORECASE)


def _system_names_for_tasks(db: Session, system_ids: list[int]) -> dict[int, str]:
    """批量取 system_id → name 映射（一次查询，避免 N+1）"""
    if not system_ids:
        return {}
    rows = db.query(TargetSystem.system_id, TargetSystem.name).filter(
        TargetSystem.system_id.in_(set(system_ids))
    ).all()
    return {sid: name for sid, name in rows}


def _guard_active_quota(db: Session, user_id: int, current_user, request, action_suffix: str = "") -> None:
    """每用户在途任务限流（2026-10-28：max_active_per_user，默认 1）。
    目的：防单用户霸屏 worker 槽位 + 刷爆共享 AI 配额（30A127 教训）。
    边界如实：DB count 非原子，同秒并发提交理论可超限 1——内网低频按"近似限流"
    取舍，不上 advisory lock（过度设计）。"""
    from app.config import get_cfg
    cap = int(get_cfg("compile.max_active_per_user", 1))
    active = db.query(CompileTask).filter(
        CompileTask.user_id == user_id,
        CompileTask.status.in_(["submitted", "compiling"]),
    ).count()
    if active >= cap:
        from app.services.audit import log_audit
        log_audit(db, user_id=user_id, action="task_submit_rejected", target_type="compile_task",
                  request=request, details=f"active={active} cap={cap}{action_suffix}")
        db.commit()
        raise HTTPException(status_code=400,
                            detail=f"你已有 {active} 个进行中任务（每人上限 {cap}，管理员可在配置调整）——"
                                   "可等待收工，或到「编译任务管理」页查看在途任务进度")


@router.post("/submit", response_model=ApiResponse)
async def submit_compile_task(
    task_data: CompileTaskCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    提交编译任务

    - system_id: 目标系统 ID
    - software_name: 软件名称/版本
    - source_type: upload 或 git
    - compile_mode: container 或 local
    """
    # 验证目标系统存在
    system = db.query(TargetSystem).filter(
        TargetSystem.system_id == task_data.system_id,
        TargetSystem.is_active == True
    ).first()
    if not system:
        raise HTTPException(status_code=404, detail="目标系统不存在或已禁用")

    _guard_active_quota(db, current_user.user_id, current_user, request)

    # 生成任务 ID
    task_id = f"T-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

    # 创建任务记录
    task = CompileTask(
        task_id=task_id,
        user_id=current_user.user_id,  # 从 JWT 取，不再 hardcoded 1
        system_id=task_data.system_id,
        software_name=task_data.software_name,
        source_type=task_data.source_type,
        source_path=task_data.source_path,
        git_url=task_data.git_url,
        git_branch=task_data.git_branch,
        build_args=json.dumps(task_data.build_args) if task_data.build_args else None,
        compile_mode=task_data.compile_mode,
        status=TaskStatus.SUBMITTED,
    )
    db.add(task)
    db.flush()   # 拿主键（审计 target_id；T10 时序教训：add 前 id=None）
    log_audit(db, user_id=current_user.user_id, action="task_submit", target_type="compile_task",
              target_id=task.id, target_key=task_id, request=request,
              details=f"software={task_data.software_name} system_id={task_data.system_id} "
                      f"source={task_data.source_type} git={task_data.git_url or ''}@{task_data.git_branch or 'default'} "
                      f"mode={task_data.compile_mode}")
    db.commit()
    db.refresh(task)

    # 进队列让 worker 抢
    task_queue.enqueue(task_id)

    return ApiResponse(
        code=200,
        message="编译任务已提交",
        data={
            "task_id": task.task_id,
            "status": str(task.status),
        }
    )


@router.post("/upload", response_model=ApiResponse)
async def upload_and_submit(
    file: UploadFile = File(..., description=".tar.gz / .zip / .tgz 源码包"),
    system_id: int = Form(...),
    software_name: str = Form(...),
    git_branch: str = Form("main"),
    compile_mode: str = Form("container"),
    build_args: Optional[str] = Form(None, description='JSON 字符串，如 {"KEY":"VAL"}'),
    request: Request = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    上传源码包 + 提交编译任务

    - multipart/form-data：file + system_id + software_name + 可选 git_branch/compile_mode/build_args
    - 文件保存到 artifacts/sources/{task_id}.tar.gz（实际扩展名按文件原样）
    - worker stage4a 会按 source_type='upload' 解压到容器 /work/src

    与 POST /submit (git 路径) 是并行路径，互不影响
    """
    # 1. 校验文件名 + 扩展名
    original_name = file.filename or "upload.bin"
    if not _ALLOWED_NAME_RE.match(original_name):
        raise HTTPException(
            status_code=400,
            detail=f"不支持的源码包格式：{original_name}（仅接受 .tar.gz / .zip / .tgz / .tar.xz / .txz）",
        )

    # 2. 校验目标系统
    system = db.query(TargetSystem).filter(
        TargetSystem.system_id == system_id,
        TargetSystem.is_active == True,
    ).first()
    if not system:
        raise HTTPException(status_code=404, detail="目标系统不存在或已禁用")

    # 在途限流放写文件之前——拒绝时零副作用可清理（时序考量）
    _guard_active_quota(db, current_user.user_id, current_user, request, action_suffix=" via=upload")

    # 3. 校验 compile_mode
    if compile_mode not in ("container", "local"):
        raise HTTPException(status_code=400, detail="compile_mode 必须是 .container 或 .local")

    # 4. 生成 task_id + 写文件到 artifacts/sources/
    settings = get_settings()
    # Q2 步3：统一走 config.artifacts_dir()（与引擎同口径，此前同款逻辑双份实现）
    from app.config import artifacts_dir as _adir
    sources_dir = _adir() / "sources"
    sources_dir.mkdir(parents=True, exist_ok=True)

    task_id = f"T-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"

    # 用 task_id 命名避免路径冲突（保留原扩展名）
    # 注意 .tar.gz 有两个点，Path.suffix 只取最后一个（.gz），会丢 .tar
    name_lower = original_name.lower()
    if name_lower.endswith(".tar.gz"):
        suffix = ".tar.gz"
    elif name_lower.endswith(".tgz"):
        suffix = ".tar.gz"  # 内部统一存为 .tar.gz
    elif name_lower.endswith(".tar.xz"):
        suffix = ".tar.xz"
    elif name_lower.endswith(".txz"):
        suffix = ".tar.xz"  # 归一全写；解包端 tarfile 按内容嗅探，扩展名仅人读
    else:
        suffix = Path(original_name).suffix.lower()  # .zip 等
    stored_name = f"{task_id}{suffix}"
    stored_path = sources_dir / stored_name

    # 写文件（限制大小）
    from app.config import get_cfg
    max_size = int(get_cfg("upload.max_size", settings.max_upload_size, env_alias="UPLOAD_MAX_SIZE"))
    bytes_written = 0
    try:
        with open(stored_path, "wb") as f:
            while True:
                chunk = await file.read(1024 * 1024)  # 1MB chunks
                if not chunk:
                    break
                bytes_written += len(chunk)
                if bytes_written > max_size:
                    # 清理已写部分
                    f.close()
                    stored_path.unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=413,
                        detail=f"源码包过大：>{max_size // (1024*1024)} MB",
                    )
                f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        stored_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"保存源码包失败：{e}")

    # 4.5 包指纹（身份钉·upload 路）：权威时刻=落盘即算；算失败不挡任务（reindex 可补）
    source_sha = ""
    try:
        from app.services.artifact_lib import sha256_of
        source_sha = sha256_of(stored_path)
    except Exception:
        pass

    # 5. 解析 build_args
    parsed_build_args = None
    if build_args:
        try:
            parsed_build_args = json.loads(build_args)
        except json.JSONDecodeError:
            stored_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="build_args 必须是合法 JSON")

    # 6. 创建 CompileTask 记录
    try:
        task = CompileTask(
            task_id=task_id,
            user_id=current_user.user_id,
            system_id=system_id,
            software_name=software_name,
            source_type="upload",
            source_path=str(stored_path),
            source_sha256=source_sha,
            git_url=None,
            git_branch=git_branch,
            build_args=json.dumps(parsed_build_args) if parsed_build_args else None,
            compile_mode=compile_mode,
            status=TaskStatus.SUBMITTED,
        )
        log_audit(db, user_id=current_user.user_id, action="task_submit", target_type="compile_task",
                  target_key=task_id, request=request,
                  details=f"software={software_name} system_id={system_id} source=upload "
                          f"pkg={original_name} mode={compile_mode}")
        db.add(task)
        db.commit()
        db.refresh(task)
    except Exception as e:
        # DB 失败回滚 + 删文件
        db.rollback()
        stored_path.unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"创建任务失败：{e}")

    # 7. 入队列让 worker 抢
    task_queue.enqueue(task_id)

    return ApiResponse(
        code=200,
        message="源码包已上传，编译任务已提交",
        data={
            "task_id": task.task_id,
            "status": str(task.status),
            "source_path": str(stored_path),
            "bytes": bytes_written,
        },
    )


@router.get("/options/systems", response_model=ApiResponse)
async def list_system_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """编译工作台公开的目标系统选项 — 仅 active，只给 system_id/name。
    （base_image 是部署信息不外泄，admin 走 /admin/systems）"""
    rows = db.query(TargetSystem).filter(TargetSystem.is_active == True).all()
    return ApiResponse(data=[
        {"system_id": s.system_id, "name": s.name, "is_active": True}
        for s in rows
    ])


@router.get("/options/skills", response_model=ApiResponse)
async def list_skill_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """编译工作台公开的已加载 Skill 清单 — 仅 name/type（正文与元数据走 /admin/skills）"""
    rows = db.query(Skill).filter(Skill.is_active == True).all()
    return ApiResponse(data=[
        {"name": s.name, "type": s.type}
        for s in rows
    ])


def _bundle_size_for(task_id: str) -> int | None:
    """下载真实传输量=artifacts.tar.gz 字节（与产物清单口径配套，2026-10-22）"""
    from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有
    b = _artifacts_dir() / task_id / "artifacts.tar.gz"
    try:
        return b.stat().st_size if b.is_file() else None
    except OSError:
        return None


def _usernames_for_tasks(db: Session, user_ids: list[int]) -> dict[int, str]:
    """批量取 user_id → username（一次查询防 N+1，与 _system_names 同款）"""
    if not user_ids:
        return {}
    rows = db.query(User.user_id, User.username).filter(
        User.user_id.in_(set(user_ids))
    ).all()
    return {uid: name for uid, name in rows}


@router.get("/tasks", response_model=CompileTaskListResponse)
async def list_compile_tasks(
    status: Optional[str] = Query(default=None),
    search: Optional[str] = Query(default=None),
    mine: bool = Query(default=False),
    user: Optional[str] = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    获取编译任务列表

    - status: 状态筛选（submitted/compiling/success/failed）
    - search: 搜索软件名或任务 ID
    - user: 按提交人用户名精确筛选（仅 admin 生效，11-23 任务管理加列配套）
    - mine: 只看自己名下（11-19 Workbench 接管查询用——admin 看全部是列表页语义，
      "接管我自己的在途任务"对 admin 也必须限自己，否则 admin 进新建页会
      认领别人的任务、表单被顶掉无法新建；任务管理页不传=行为不变）
    - 权限：非 admin 只能看自己名下的任务；admin 看全部（mine=true 除外）
    """
    query = db.query(CompileTask).filter(CompileTask.deleted_at.is_(None))  # 软删不可见（2026-10-30 删除功能）

    # 用户隔离：非 admin 强制 user_id 过滤；mine=true 对 admin 同样限自己
    if current_user.role != "admin" or mine:
        query = query.filter(CompileTask.user_id == current_user.user_id)
    # admin 按人筛选：用户名精确命中（非 admin 传了也无效——本来就只见自己）
    if user and current_user.role == "admin":
        _uids = db.query(User.user_id).filter(User.username == user).all()
        query = query.filter(CompileTask.user_id.in_([u[0] for u in _uids]))

    if status:
        query = query.filter(CompileTask.status == TaskStatus(status))
    if search:
        query = query.filter(
            CompileTask.software_name.ilike(f"%{search}%") |
            CompileTask.task_id.ilike(f"%{search}%")
        )
    
    total = query.count()
    tasks = query.order_by(CompileTask.created_at.desc()).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    # 批量取 system_name（一次 join 查所有 task 的 system_id 对应的 name）
    sys_names = _system_names_for_tasks(db, [t.system_id for t in tasks])
    unames = _usernames_for_tasks(db, [t.user_id for t in tasks])
    # 11-26 多执行机：派单归属名（一次 IN 查；本机/未派=不显示）
    _eids = sorted({t.executor_id for t in tasks if getattr(t, "executor_id", 0)})
    executor_names = {}
    if _eids:
        from app.models import Executor
        executor_names = {e.id: e.name for e in db.query(Executor).filter(
            Executor.id.in_(_eids)).all()}

    return CompileTaskListResponse(
        total=total,
        tasks=[
            CompileTaskResponse(
                system_name=sys_names.get(t.system_id),
                username=unames.get(t.user_id),
                executor_name=(executor_names.get(t.executor_id)
                               if getattr(t, "executor_id", 0) else None),
                **CompileTaskResponse.model_validate(t).model_dump(exclude={"system_name", "bundle_size", "username", "executor_name"}),   # executor_name 非 ORM 列，model_dump 出的 None 默认值必须排掉否则双 kwarg（11-27 500 教训）
                bundle_size=_bundle_size_for(t.task_id),
            )
            for t in tasks
        ],
    )


@router.get("/tasks/{task_id}", response_model=ApiResponse)
async def get_compile_task(
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取编译任务详情（非 admin 只能看自己名下）"""
    task = db.query(CompileTask).filter(CompileTask.task_id == task_id, CompileTask.deleted_at.is_(None)).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 权限校验：非 admin 不能看别人的任务
    if current_user.role != "admin" and task.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")

    sys_names = _system_names_for_tasks(db, [task.system_id])
    # 11-23 用量账：任务详情带 LLM 消耗（按 model 分行的数组，无账=空）
    from app.models import TaskLlmStats
    stats = db.query(TaskLlmStats).filter(TaskLlmStats.task_id == task.id).all()
    return ApiResponse(data=CompileTaskResponse(
        system_name=sys_names.get(task.system_id),
        **CompileTaskResponse.model_validate(task).model_dump(exclude={"system_name", "bundle_size", "llm_stats"}),
        bundle_size=_bundle_size_for(task.task_id),
        llm_stats=[dict(model=s.model, calls=s.calls, input=s.input_tokens,
                        output=s.output_tokens, reasoning=s.reasoning_tokens,
                        cache_read=s.cache_read_tokens, seconds=s.llm_seconds,
                        wait_s=s.llm_wait_s, usage_missing=bool(s.usage_missing))
                   for s in stats],
    ).model_dump())


@router.get("/tasks/{task_id}/log")
async def get_compile_log(
    task_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取编译日志 — 优先 build.log 文件全文（实时追加、含全部行），无文件回退 DB"""
    task = db.query(CompileTask).filter(CompileTask.task_id == task_id, CompileTask.deleted_at.is_(None)).first()
    if not task:
        # 兼容：用数字主键 id 查（工单详情里 task_id 是 db.id 而非字符串）
        try:
            task = db.query(CompileTask).filter(CompileTask.id == int(task_id), CompileTask.deleted_at.is_(None)).first()
        except (ValueError, TypeError):
            task = None
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 用真实的字符串 task_id 取日志文件（artifacts/{task_id}/build.log）
    real_task_id = task.task_id
    # 权限校验
    if current_user.role != "admin" and task.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")

    from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有
    log_file = _artifacts_dir() / real_task_id / "build.log"
    if log_file.exists():
        try:
            return {"task_id": real_task_id, "log": log_file.read_text(encoding="utf-8", errors="replace")}
        except Exception:
            pass
    return {"task_id": real_task_id, "log": task.log_output or ""}


@router.get("/tasks/{task_id}/log/download")
async def download_compile_log(
    task_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """下载完整日志文件（artifacts/{task_id}/build.log）

    文件兜底：每个任务运行时的所有 _log() 都会 append 到 build.log
    前端 onMounted 恢复路径用这个端点拉历史日志
    """
    from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有
    task = db.query(CompileTask).filter(CompileTask.task_id == task_id, CompileTask.deleted_at.is_(None)).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 权限校验
    if current_user.role != "admin" and task.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")

    log_file = _artifacts_dir() / task_id / "build.log"
    # 读型交付不记审计（设计原则"写必录、读不录"；11-02 用户拍板废除下载留痕——
    # 高频运维动作淹安全事件；DB 兜底分支 source 字段响应体保留，与审计无关）
    if not log_file.exists():
        return {"task_id": task_id, "log": task.log_output or "", "source": "db"}
    return FileResponse(
        path=str(log_file),
        media_type="text/plain",
        filename=f"{task_id}.log",
    )


def _sys_tag(system_id, db) -> str:
    """系统短代号：loongnix-25→loongnix25、openEuler-24.03-LTS-SP2→openeuler2403
    （只取字母数字、去 LTS/-server 类噪声词、截 20）。查不到=空串省略该段。"""
    import re
    try:
        from app.models import TargetSystem
        row = db.query(TargetSystem.name).filter(TargetSystem.system_id == system_id).first()
        if not row or not row[0]:
            return ""
        toks = [t for t in re.split(r"[^A-Za-z0-9]+", row[0]) if t and t.lower() not in ("lts", "server", "sp", "build")]
        tag = re.sub(r"[^a-z0-9]", "", "-".join(toks).lower())
        return tag[:20]
    except Exception:
        return ""


def _bundle_filename(task, task_id: str, db) -> str:
    """下载展示名 = 软件名-版本-T日期-短id.tar.gz（11-16 拍板：只改 filename，
    盘上物理名恒 artifacts.tar.gz——下载/清单/对账/备份三方共用那个事实源不动）。
    版本经货架账 source_task_key 反查（approved 优先），查不到省略版本段，降级不报错。
    软件名消毒：保留 [A-Za-z0-9._-] 其余折叠为连字符（自由文本进文件名/HTTP 头的
    注入面，同 upload original_name 清洗一个口径）。"""
    import re
    raw = (task.software_name or "artifacts").strip()
    safe = re.sub(r"\.{2,}", ".", re.sub(r"[^A-Za-z0-9._-]+", "-", raw)).strip("-.") or "artifacts"
    ver = ""
    try:
        # 不过滤软删行：版本只用于展示命名，已下架/清除的历史账同样是"这单编过什么版本"
        # 的事实源（11-16 实案：typstyle 三单账在架后被撤，硬过滤 deleted 会莫名丢版本段）
        row = db.query(ArtifactIndex).filter(
            ArtifactIndex.source_task_key == task_id,
        ).order_by((ArtifactIndex.status == "approved").desc(), ArtifactIndex.id.desc()).first()
        if row and (row.version or "").strip():
            ver = re.sub(r"[^A-Za-z0-9._-]+", "-", row.version.strip()).strip("-.")
    except Exception:
        ver = ""  # 版本是增益信息，账本异常绝不拦下载
    # T-20261109114747-996D1D → 日期 8 位 + 短 id（全量 14 位时分秒无增益，砍掉）
    m = re.match(r"T-(\d{8})\d{6}-([0-9A-Za-z]{4,8})$", task_id)
    tid = f"{m.group(1)}-{m.group(2)}" if m else task_id
    # 系统段（11-17 拍板①）：治"历史包看不出给谁编的"（jd 案）；未登记系统=省略段
    seg = _sys_tag(task.system_id, db)
    mid = "-".join(x for x in (ver, seg, tid) if x)
    return f"{safe}-{mid}.tar.gz"


@router.get("/tasks/{task_id}/artifacts/download")
async def download_artifacts_bundle(
    task_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """下载全部产物（一个 .tar.gz 包）

    优先级：
      1. 优先用 stage6 预打的 artifacts/{task_id}.tar.gz（CPU 0 成本，瞬时返）
      2. 缺失则实时打包（兜底，stage6 失败时也能下载）
    """
    from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有

    task = db.query(CompileTask).filter(CompileTask.task_id == task_id, CompileTask.deleted_at.is_(None)).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if current_user.role != "admin" and task.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")

    artifacts_root = _artifacts_dir()
    # 与 stage6 预打包同路径（教训 2026-10-22：旧代码找 artifacts/<tid>.tar.gz 少一层目录，
    # 永远 miss → 每次下载都走兜底，且兜底打的是整任务目录=包中包+build.log，体积与 bundle_size 对不上）
    task_dir = artifacts_root / task_id
    bundle_path = task_dir / "artifacts.tar.gz"

    if not task_dir.is_dir():
        # A3（2026-10-30）：目录整体不存在=产物现场已灭（如 10-27 半截 uninstall 磁盘清空、
        # 10-27 批量清理），与"有目录未打包"（下方兜底/404）分口径——410 Gone 语义诚实：
        # 资源曾存在且不会回来。日志不受此影响（DB log_output 兜底仍在任务页可读）。
        raise HTTPException(
            status_code=410,
            detail=f"任务 {task_id} 的产物目录已不存在（历史清理所致），无法下载；"
                   "编译日志仍可在任务页查看",
        )

    if not bundle_path.exists():
        # 兜底：实时打包产物树（arcname 与预包对齐；打完留在正式路径，下次秒回）
        tree = task_dir / "artifacts"
        if not tree.is_dir() or not any(tree.iterdir()):
            raise HTTPException(
                status_code=404,
                detail=f"产物不存在（任务 {task_id} 未成功或产物已被清理）",
            )
        import tarfile

        def _pack_now():  # 同步压缩不占事件循环（D1；gzip 200MB 实测≈8s，大树窗口真存在）
            with tarfile.open(bundle_path, "w:gz") as t:
                t.add(tree, arcname=tree.name)

        await asyncio.to_thread(_pack_now)

    # 下载留痕（12-02 用户拍板：产物下载要记录；查看编译日志仍不录——
    # 修正 11-02"读不录"一刀切，口径=产物交付记、日志阅读不记）
    log_audit(db, user_id=current_user.user_id, action="artifact_bundle_downloaded",
              target_type="compile_task", target_key=task_id,
              details=f"software={task.software_name} owner={task.user_id}", request=request)
    db.commit()   # log_audit 只 add 不 commit（helper 约定）——本端点此前无提交点
    return FileResponse(
        path=str(bundle_path),
        media_type="application/gzip",
        filename=_bundle_filename(task, task_id, db),
    )


@router.post("/tasks/{task_id}/cancel")
async def cancel_compile_task(
    task_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """取消编译任务

    - 权限：非 admin 必须是任务拥有者
    - 状态：必须在 submitted / compiling 之一（已终态不能取消）
    - 行为：标 status='cancelled' + error_message；best-effort 杀容器
    - worker 退场：依赖 stage5 每 chunk 查 DB 状态感知（_periodic_persist 机制），
      下个 chunk 看到 cancelled 旗就 return state。最坏 1-2 分钟后真正退
    """
    task = db.query(CompileTask).filter(CompileTask.task_id == task_id, CompileTask.deleted_at.is_(None)).first()
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 权限
    if current_user.role != "admin" and task.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")
    # 状态
    if task.status not in ("submitted", "compiling"):
        raise HTTPException(
            status_code=400,
            detail=f"任务状态为 {task.status}，无法取消（只能取消 submitted / compiling）"
        )

    log_audit(db, user_id=current_user.user_id, action="task_cancel", target_type="compile_task",
              target_id=task.id, target_key=task_id, request=request,
              details=f"pre_status={task.status} container={task.container_id or '无'}")
    # 标 cancelled（worker 下一轮 _periodic_persist 会感知到）
    task.status = "cancelled"
    task.error_message = f"用户 {current_user.username} 主动取消"
    task.completed_at = datetime.utcnow()
    if task.started_at:
        task.duration_seconds = int((task.completed_at - task.started_at).total_seconds())
    # T12：admin 代取消→通知属主；本人取消被自发排除兜住
    from app.services.notify import notify
    notify(db, user_id=task.user_id, type="task_done",
           title=f"[已取消] {task.software_name}",
           link=f"/tasks?focus={task.task_id}", actor_user_id=current_user.user_id)
    db.commit()

    # best-effort 杀容器（不影响 API 响应，异步）
    if task.container_id:
        try:
            import threading
            from app.services.docker_backend import get_docker_client
            _ehost = ""   # 11-26 多执行机：远程单杀回归属执行机
            try:
                if getattr(task, "executor_id", 0):
                    from app.models import Executor as _EXk
                    _ek = db.query(_EXk).filter(_EXk.id == task.executor_id).first()
                    _ehost = (_ek.docker_host or "") if _ek else ""
            except Exception:
                _ehost = ""
            def _stop_container():
                try:
                    if _ehost:
                        from app.services.executor_pool import client_for
                        cli = client_for(_ehost)
                    else:
                        cli = get_docker_client()
                    if cli is None:
                        return
                    c = cli.containers.get(task.container_id)
                    c.stop(timeout=5)
                except Exception:
                    pass  # 容器已退/不存在，忽略
            threading.Thread(target=_stop_container, daemon=True).start()
        except Exception:
            pass

    return ApiResponse(data={"task_id": task_id, "status": "cancelled"})


@router.post("/tasks/{task_id}/retry", response_model=ApiResponse)
async def retry_compile_task(
    task_id: str,
    request: Request,
    body: Optional[CompileTaskRetry] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """重试编译任务（11-20 设计 B：可编辑重试）

    - 默认（body=None）行为与旧版逐字等价：复制原任务 payload 建新任务
    - body 携带字段=覆盖复制值（软件名/git 地址/分支），校验与首次提交同口径
    - upload 任务：源码包指向原文件（sources/ 永久保留）；建任务前预检包在盘，
      不在就 400——把失败从 stage4a 提前到点击瞬间。换包请走上传新建，不走重试。
    - git 任务的 git_url/git_branch 可覆盖；upload 任务覆盖这两项无意义，忽略。
    - 权限：非 admin 必须是任务拥有者；仅终态可重试
    """
    src = db.query(CompileTask).filter(CompileTask.task_id == task_id, CompileTask.deleted_at.is_(None)).first()
    if not src:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 权限
    if current_user.role != "admin" and src.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="无权访问该任务")
    # 状态
    if src.status not in ("success", "failed", "cancelled"):
        raise HTTPException(
            status_code=400,
            detail=f"任务状态为 {src.status}，无法重试（只能重试 success / failed / cancelled）"
        )

    # upload 预检：包不在盘就别排队了（stage6 不清 sources/，此为异常兜底）
    if src.source_type == "upload":
        _pkg = Path(src.source_path) if src.source_path else None
        if not _pkg or not _pkg.exists():
            raise HTTPException(
                status_code=400,
                detail="原上传源码包已不在平台，请重新上传源码包新建任务（重试只复用原包）",
            )

    # 覆盖合并（只收显式非空值；upload 任务忽略 git 两项覆盖）
    overrides: dict = {}
    software_name = src.software_name
    git_url, git_branch = src.git_url, src.git_branch
    if body is not None:
        if body.software_name:
            software_name = body.software_name
            overrides["software_name"] = 1
        if src.source_type == "git":
            if body.git_url is not None:
                if not body.git_url:
                    raise HTTPException(status_code=400, detail="git 任务 git_url 不能清空")
                git_url = body.git_url
                overrides["git_url"] = 1
            if body.git_branch:
                git_branch = body.git_branch
                overrides["git_branch"] = 1

    # 生成新 task_id + 复用 payload（或按上面覆盖）
    new_task_id = f"T-{datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
    new_task = CompileTask(
        task_id=new_task_id,
        user_id=src.user_id,  # 保持原 owner
        system_id=src.system_id,
        software_name=software_name,
        source_type=src.source_type,
        source_path=src.source_path,
        git_url=git_url,
        git_branch=git_branch,
        build_args=src.build_args,
        compile_mode=src.compile_mode,
        status=TaskStatus.SUBMITTED.value,
    )
    db.add(new_task)
    db.flush()   # 拿主键（T10：add 前 id=None）
    changed = "，改动了：" + "、".join(overrides) if overrides else ""
    log_audit(db, user_id=current_user.user_id, action="task_retry", target_type="compile_task",
              target_id=new_task.id, target_key=new_task_id, request=request,
              details=f"from={task_id} software={software_name}{changed}")
    db.commit()
    db.refresh(new_task)

    # 入队等 worker 抢
    task_queue.enqueue(new_task_id)

    return ApiResponse(data={
        "new_task_id": new_task_id,
        "source_task_id": task_id,
        "status": "submitted",
    })
