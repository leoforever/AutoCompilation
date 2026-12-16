"""
Admin routes
Based on design doc section 11.2: stats, tickets management, skill CRUD, users, systems
"""
from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from typing import List, Optional
from datetime import datetime, timedelta
import json
import re
import time
from pathlib import Path
import bcrypt

from app.models import get_db, Ticket, Experience, Skill, User, TargetSystem, CompileTask, \
    TicketStatus, ExperienceStatus, UserRole, TaskStatus, AuditLog
from app.schemas import (
    TargetSystemCreate, TargetSystemUpdate, TargetSystemResponse,
    SkillCreate, SkillUpdate, SkillResponse,
    UserPasswordReset, UserAdminCreate, UserAdminUpdate, UserApprove,
    ArtifactBatchRequest,
    ArtifactDedupeRequest,
    StatsOverview, ApiResponse
)
from app.dependencies import get_current_user, require_preset_admin, require_admin
from app.services.audit import log_audit
from app.services.notify import notify
from app.services.skill_loader import write_skill_to_disk, read_skill_from_disk, remove_skill_from_disk
import logging

router = APIRouter()
logger = logging.getLogger(__name__)


# ==================== 统计看板 ====================

@router.get("/stats/overview", response_model=ApiResponse)
async def get_stats_overview(db: Session = Depends(get_db)):
    """统计看板数据 — 2026-10-20 重构：全部字段来自真实表聚合，无任何写死兜底。

    返回：
    - kpi: 本月/上月成功率+环比、任务总数/本周新增、工单解决率/平均时长、待审经验、Agent 对话本周、活跃用户
    - trend: 近 7 天每日 {date,total,success,failed}（1 次 group by，替代原 60 次循环 SQL；样本少时前端自行标注）
    - top_errors: 失败原因归类 TOP（关键词规则基于真实 error_message 形态；空消息归"未记录错误"）
    - ticket_pipeline: 工单四段状态分布
    - experience_funnel: 工单解决→经验提交→审批通过→Skill 落盘 闭环漏斗
    """
    from pathlib import Path as _P
    from sqlalchemy import func as _f
    now = datetime.utcnow()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev_month_start = (month_start - timedelta(days=1)).replace(day=1)
    week_start = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    # created_at 是 naive datetime（utcnow 默认），与本地表一致直接用 Python 边界过滤

    def _task_stats(lo, hi):
        total = db.query(CompileTask).filter(CompileTask.created_at >= lo, CompileTask.created_at < hi, CompileTask.deleted_at.is_(None)).count()
        succ = db.query(CompileTask).filter(CompileTask.created_at >= lo, CompileTask.created_at < hi,
                                            CompileTask.status == "success", CompileTask.deleted_at.is_(None)).count()
        return total, succ

    def _rate(total, succ):
        return round(succ / total * 100, 1) if total > 0 else 0.0

    m_total, m_succ = _task_stats(month_start, now + timedelta(days=1))
    p_total, p_succ = _task_stats(prev_month_start, month_start)
    m_rate, p_rate = _rate(m_total, m_succ), _rate(p_total, p_succ)

    total_tasks = db.query(CompileTask).filter(CompileTask.deleted_at.is_(None)).count()
    # ---- 任务卡三窗口（11-23 拍板：全部/本周/本月 切换，与 LLM 用量卡同构）----
    # 口径统一：新增=窗口内创建，成功=窗口内创建且 success（"这个窗口干了几单成几单"）；
    # 全部窗口=建库至今累计。软删任务一律不计。
    task_windows = {}
    for _wk, _lo in (("all", None), ("week", week_start), ("month", month_start)):
        _tq = db.query(CompileTask)
        if _lo is not None:
            _tq = _tq.filter(CompileTask.created_at >= _lo)
        _tot = _tq.filter(CompileTask.deleted_at.is_(None)).count()
        _suc = _tq.filter(CompileTask.deleted_at.is_(None), CompileTask.status == "success").count()
        task_windows[_wk] = {"total": _tot, "success": _suc}

    # ---- 工单 ----
    t_counts = {str(k): int(v) for k, v in db.query(Ticket.status, _f.count(Ticket.ticket_id)).filter(Ticket.deleted_at.is_(None)).group_by(Ticket.status).all()}
    t_total = sum(t_counts.values())
    t_solved = t_counts.get("resolved", 0) + t_counts.get("closed", 0)
    # 平均解决时长：resolved_at 有值的工单（秒→小时，1 位小数）
    avg_solve_h = db.query(_f.avg(_f.extract("epoch", Ticket.resolved_at) - _f.extract("epoch", Ticket.created_at))).filter(
        Ticket.resolved_at.isnot(None), Ticket.deleted_at.is_(None)).scalar()
    # PG avg 返回 Decimal → 必须转 float，否则 JSON 序列化成字符串 "19.6"
    avg_solve_hours = round(float(avg_solve_h) / 3600, 1) if avg_solve_h else None

    # ---- 经验 / Skill ----
    pending_exp = db.query(Experience).filter(Experience.status == "submitted").count()
    approved_exp = db.query(Experience).filter(Experience.status == "approved").count()
    from app.services.skill_loader import SKILLS_DIR_HOST
    disk_specific = len([d for d in (_P(SKILLS_DIR_HOST) / "specific").iterdir() if d.is_dir()]) if (_P(SKILLS_DIR_HOST) / "specific").is_dir() else 0

    # ---- 活跃用户（7 天）----
    active_users = db.query(User).filter(User.last_active >= week_start, User.is_active == True).count()  # noqa: E712

    # ---- 近 7 天趋势：1 次 group by（date_trunc 用 UTC 与 created_at 存储一致）----
    trend_rows = db.query(
        _f.date_trunc("day", CompileTask.created_at).label("d"),
        _f.count().label("total"),
        _f.count().filter(CompileTask.status == "success").label("succ"),
        _f.count().filter(CompileTask.status == "failed").label("fail"),
    ).filter(CompileTask.created_at >= (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0), CompileTask.deleted_at.is_(None)
     ).group_by("d").all()
    by_day = {r.d.strftime("%m-%d"): r for r in trend_rows}
    trend = []
    for i in range(7):
        day = (now - timedelta(days=6 - i)).replace(hour=0, minute=0, second=0, microsecond=0)
        key = day.strftime("%m-%d")
        r = by_day.get(key)
        trend.append({"date": key, "total": (r.total if r else 0), "success": (r.succ if r else 0), "failed": (r.fail if r else 0)})

    # ---- 失败原因归类（关键词规则源自真实 error_message 形态；按优先级首个命中）----
    failed_msgs = [m or "" for (m,) in db.query(CompileTask.error_message).filter(CompileTask.status == "failed").all()]
    _RULES = [
        ("LLM 限流（429/Token Plan）", lambda e: "429" in e or "rate_limit" in e),
        ("编译超时", lambda e: "超时" in e or "timeout" in e.lower()),
        ("源码获取失败（git/下载）", lambda e: "git clone" in e or "仓库" in e or "Repository not found" in e or "下载失败" in e),
        ("内存溢出（OOM）", lambda e: "OOM" in e or "out of memory" in e.lower() or "内存不足" in e),
        ("依赖缺失", lambda e: "devel" in e or "依赖" in e or "not found" in e.lower() and "repo" not in e.lower()),
    ]
    bucket = {}
    for e in failed_msgs:
        label = next((name for name, fn in _RULES if fn(e)), "未记录错误信息" if not e.strip() else "其它")
        bucket[label] = bucket.get(label, 0) + 1
    n_failed = len(failed_msgs)
    top_errors = sorted(
        [{"error_type": k, "count": v, "percentage": round(v / n_failed * 100, 1)} for k, v in bucket.items()],
        key=lambda x: -x["count"])[:5] if n_failed else []

    # ---- LLM 用量账（11-23 全档）：总量/本周/本月 / 近7天走势 / 按软件 TOP5 / 最近明细 ----
    # 口径：只统计未软删任务（账随任务行走，按任务 created_at 归周/月）；
    # 思考与缓存都是既有列的加法。周=近7天滚动（与任务卡 week_start 同界）。
    from app.models import TaskLlmStats
    from sqlalchemy import case as _case_f

    def _usage_agg(lo=None):
        """一段范围的用量聚合；lo=None=全量。join 任务按 created_at 卡下界。"""
        q = db.query(
            _f.coalesce(_f.sum(TaskLlmStats.calls), 0),
            _f.coalesce(_f.sum(TaskLlmStats.input_tokens), 0),
            _f.coalesce(_f.sum(TaskLlmStats.output_tokens), 0),
            _f.coalesce(_f.sum(TaskLlmStats.reasoning_tokens), 0),
            _f.coalesce(_f.sum(TaskLlmStats.cache_read_tokens), 0),
            _f.coalesce(_f.sum(TaskLlmStats.llm_seconds), 0.0),
            _f.coalesce(_f.sum(_case_f((TaskLlmStats.usage_missing.is_(True), 1), else_=0)), 0),
        ).join(CompileTask, CompileTask.id == TaskLlmStats.task_id).filter(
            CompileTask.deleted_at.is_(None))
        if lo is not None:
            q = q.filter(CompileTask.created_at >= lo)
        c, i, o, rea, cache, sec, miss = q.one()
        return {"calls": int(c), "input": int(i), "output": int(o),
                "reasoning": int(rea), "cache_read": int(cache),
                "cache_pct": round(cache / i * 100, 1) if i else 0.0,
                "seconds": round(float(sec)), "usage_missing_rows": int(miss)}

    llm_usage = _usage_agg()            # 全部累计
    llm_usage_week = _usage_agg(week_start)
    llm_usage_month = _usage_agg(month_start)
    _lt = _f.date_trunc("day", CompileTask.created_at).label("d")
    llm_trend = [{
        "date": r.d.strftime("%m-%d"), "calls": int(r.calls or 0), "input": int(r.i or 0),
        "output": int(r.o or 0),
    } for r in db.query(_lt, _f.sum(TaskLlmStats.calls).label("calls"),
                        _f.sum(TaskLlmStats.input_tokens).label("i"),
                        _f.sum(TaskLlmStats.output_tokens).label("o")
                        ).join(CompileTask, CompileTask.id == TaskLlmStats.task_id
                        ).filter(CompileTask.deleted_at.is_(None),
                                 CompileTask.created_at >= (now - timedelta(days=7)).replace(hour=0, minute=0)
                        ).group_by("d").order_by("d").all()]
    llm_top_software = [{
        "software": r.software_name or "-", "calls": int(r.calls or 0),
        "input": int(r.i or 0), "output": int(r.o or 0), "seconds": round(float(r.sec or 0)),
    } for r in db.query(CompileTask.software_name,
                        _f.sum(TaskLlmStats.calls).label("calls"),
                        _f.sum(TaskLlmStats.input_tokens).label("i"),
                        _f.sum(TaskLlmStats.output_tokens).label("o"),
                        _f.sum(TaskLlmStats.llm_seconds).label("sec")
                        ).join(CompileTask, CompileTask.id == TaskLlmStats.task_id
                        ).filter(CompileTask.deleted_at.is_(None)
                        ).group_by(CompileTask.software_name
                        ).order_by(_f.sum(TaskLlmStats.input_tokens).desc()).limit(5).all()]
    llm_recent = [{
        "task_id": r.task_id_str, "software": r.software_name, "status": r.status,
        "calls": int(r.calls or 0), "input": int(r.i or 0), "output": int(r.o or 0),
        "reasoning": int(r.rea or 0), "cache_read": int(r.c or 0),
        "seconds": round(float(r.sec or 0)), "missing": bool(r.m),
    } for r in db.query(CompileTask.task_id.label("task_id_str"), CompileTask.software_name,
                        CompileTask.status,
                        _f.sum(TaskLlmStats.calls).label("calls"),
                        _f.sum(TaskLlmStats.input_tokens).label("i"),
                        _f.sum(TaskLlmStats.output_tokens).label("o"),
                        _f.sum(TaskLlmStats.reasoning_tokens).label("rea"),
                        _f.sum(TaskLlmStats.cache_read_tokens).label("c"),
                        _f.sum(TaskLlmStats.llm_seconds).label("sec"),
                        # PG 无 max(boolean)：case 折 0/1 再 max（组内任一行未回账即标）
                        _f.max(_case_f((TaskLlmStats.usage_missing.is_(True), 1), else_=0)).label("m")
                        ).join(CompileTask, CompileTask.id == TaskLlmStats.task_id
                        ).filter(CompileTask.deleted_at.is_(None)
                        ).group_by(CompileTask.id, CompileTask.task_id,
                                   CompileTask.software_name, CompileTask.status
                        ).order_by(CompileTask.id.desc()).limit(10).all()]

    # 入库健康（Step 0）：persist 失败计数 + 上轮对账结果 + 滞留任务数 —— 消灭静默失败
    from app.services.task_writer import persist_error_stats
    from app.services.task_reconciler import last_result as _recon_last
    _stuck_n = db.query(_f.count(CompileTask.id)).filter(
        CompileTask.status == TaskStatus.COMPILING.value,
        CompileTask.updated_at < now - timedelta(seconds=600)).scalar() or 0
    _health = {
        "persist_errors": persist_error_stats(),
        "last_reconcile": _recon_last,
        "stale_compiling_count": int(_stuck_n),
    }
    return ApiResponse(data={
        "health": _health,
        "kpi": {
            "month_success_rate": m_rate,
            "month_delta": round(m_rate - p_rate, 1),
            "month_has_data": m_total > 0,
            "total_tasks": total_tasks,
            "task_windows": task_windows,
            "ticket_total": t_total,
            "ticket_solve_rate": _rate(t_total, t_solved),
            "ticket_avg_solve_hours": avg_solve_hours,
            "pending_experiences": pending_exp,
            "active_users": active_users,
        },
        "recent_success_rate_trend": trend,
        "llm_usage": llm_usage,
        "llm_usage_week": llm_usage_week,
        "llm_usage_month": llm_usage_month,
        "llm_trend": llm_trend,
        "llm_top_software": llm_top_software,
        "llm_recent": llm_recent,
        "top_errors": top_errors,
        "failed_samples": n_failed,  # TOP 归类样本数（<10 前端显示"样本积累中"）
        "ticket_pipeline": [{"status": s, "count": t_counts.get(s, 0)} for s in ("pending", "processing", "resolved", "closed")],
        "experience_funnel": [
            {"stage": "工单解决", "count": t_solved},
            {"stage": "经验提交", "count": db.query(Experience).count()},
            {"stage": "审批通过", "count": approved_exp},
            {"stage": "Skill 落盘", "count": disk_specific},
        ],
        "generated_at": now.isoformat(),
    })


# ==================== 工单管理 ====================

@router.get("/tickets", response_model=ApiResponse)
async def list_tickets(
    status: Optional[str] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """获取工单列表（管理员，含软删用户原名 + 软件名/工单号/描述/原名 多字段搜索）"""
    from sqlalchemy import func as _f, String as _S
    query = db.query(Ticket).filter(Ticket.deleted_at.is_(None))  # 软删不可见

    if status:
        query = query.filter(Ticket.status == TicketStatus(status))
    if search:
        like = f"%{search}%"
        from sqlalchemy import or_ as _or
        query = query.outerjoin(CompileTask, Ticket.task_id == CompileTask.id) \
                     .outerjoin(User, Ticket.user_id == User.user_id)
        query = query.filter(
            _or(
                Ticket.title.ilike(like),
                Ticket.description.ilike(like),
                _f.cast(Ticket.ticket_id, _S).ilike(like),
                CompileTask.software_name.ilike(like),
                User.original_username.ilike(like),
                User.username.ilike(like),
            )
        )

    tickets = query.order_by(Ticket.created_at.desc()).limit(200).all()

    # 软删用户原名回显
    user_cache = {}
    def _uname(uid):
        if uid not in user_cache:
            u = db.query(User).filter(User.user_id == uid).first()
            user_cache[uid] = (u.original_username or u.username) if (u and u.deleted_at) else (u.username if u else "已注销")
        return user_cache[uid]

    return ApiResponse(data=[
        {
            "ticket_id": t.ticket_id,
            "task_id": t.task_id,
            "user_id": t.user_id,
            "username": _uname(t.user_id),
            "source": t.source,
            "status": str(t.status) if not hasattr(t.status, "value") else t.status.value,
            "title": t.title,
            # 解决说明：列表直接可见，不用点详情抽屉（截短防撑爆，完整在详情里）
            "resolution": (t.resolution or "")[:120],
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        }
        for t in tickets
    ])


@router.post("/tickets/{ticket_id}/messages", response_model=ApiResponse)
async def send_ticket_message(
    ticket_id: int,
    content: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """管理员回复工单（接 get_current_user 而非硬编码 admin_id=1）"""
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if ticket.status == TicketStatus.CLOSED:
        raise HTTPException(status_code=400, detail="工单已关闭，无法追加消息")
    if not content or not content.strip():
        raise HTTPException(status_code=400, detail="消息内容不能为空")

    from app.models import TicketMessage, AuditLog
    message = TicketMessage(
        ticket_id=ticket_id,
        user_id=current_user.user_id,
        role="admin",
        content=content.strip(),
        is_read=False,  # T8: 管理员回复→用户侧红点
    )
    db.add(message)

    # pending 状态下 admin 首次回复 → processing
    old_status = ticket.status
    if ticket.status == TicketStatus.PENDING:
        ticket.status = TicketStatus.PROCESSING
    # T12：通知工单属主（×N 合并去刷屏）；agent_cmd 指令线不通知（非面向用户对话）
    from app.services.notify import notify
    _lk = f"/tickets?focus={ticket_id}"
    notify(db, user_id=ticket.user_id, type="ticket_reply",
           title=f"管理员回复了你的工单 #{ticket_id}", body=content.strip()[:200],
           link=_lk, merge_key=_lk)
    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_message",
        target_type="ticket",
        target_id=ticket_id,
        # status 列是 Column[str]，ORM 拉回是裸 str 没有 .value（§2e 同款陷阱；
        # 本端点此前前端零入口从未触发，T8 接通后首爆——str() 兜底两头兼容）
        details=f"status={str(old_status)}→{str(ticket.status)}",
    ))
    db.commit()
    return ApiResponse(message="消息已发送")


@router.post("/tickets/{ticket_id}/resolve", response_model=ApiResponse)
async def resolve_ticket(
    ticket_id: int,
    resolution: str = "",  # admin 必填的解决说明
    auto_generate_skill: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """标记工单为已解决（必填 resolution；可选自动归档 agent 容器产物 + 生成 SKILL.md）

    流程：
    1. 写 ticket.resolution + status=resolved + resolved_at
    2. 若 agent session 还活着：归档 /work/output/ 到 host artifacts/{原 task_id}-R{N}/
    3. 若 auto_generate_skill=true：调 /generate-skill 逻辑
    """
    if not resolution or not resolution.strip():
        raise HTTPException(status_code=400, detail="解决说明 resolution 必填")

    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if ticket.status == TicketStatus.RESOLVED:
        return ApiResponse(message="工单已是已解决状态")
    if ticket.status == TicketStatus.CLOSED:
        raise HTTPException(status_code=400, detail="工单已关闭，无法标记")

    from app.models import AuditLog
    old = ticket.status
    ticket.resolution = resolution.strip()
    ticket.status = TicketStatus.RESOLVED
    ticket.resolved_at = datetime.utcnow()

    # 归档 agent 容器产物（如果 session 还活着）
    new_task_id = None
    from app.services.ticket_agent import MANAGER
    # 修复 DetachedInstanceError：上方 db.expunge_all()（或 commit 后 expire）会让
    # 老 ticket 对象访问关系属性爆炸 → 重新取一份绑定当前 session 的
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    sess = MANAGER.get(ticket_id)
    if sess is not None and ticket:
        try:
            from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有
            # sess.task 是接单时那个 request session 的对象，已 Detached →
            # 用当前 session 重新 join 的 ticket.task（同一行，绑定本 session）
            src_task = ticket.task
            # 计算 task_id 后缀 R{N}
            base = src_task.task_id
            existing = db.query(CompileTask).filter(
                CompileTask.task_id.like(f"{base}-R%")
            ).count()
            new_task_id = f"{base}-R{existing + 1}"
            # 拷产物到 host artifacts/{new_task_id}/
            host_out = _artifacts_dir() / new_task_id
            host_out.mkdir(parents=True, exist_ok=True)
            # 用 docker cp 拷 /work/output/ 到 host
            cli = __import__("app.services.compile_engine", fromlist=["get_docker_client"]).get_docker_client()
            if cli:
                try:
                    c = cli.containers.get(sess.container_id)
                    bits, _ = c.get_archive("/work/output")
                    import tempfile
                    from app.services import safe_extract
                    tmp_path = None
                    try:
                        with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
                            for chunk in bits:
                                tmp.write(chunk if isinstance(chunk, bytes) else chunk.encode())
                            tmp_path = tmp.name
                        # 批3 3b：产物 tar 同样过安全解包（此前裸 extractall，
                        # 恶意上游可在构建时植入越界/symlink 成员二次传导到宿主机）
                        safe_extract.safe_extract_tar(tmp_path, host_out)
                    finally:
                        if tmp_path:
                            import os as _os
                            _os.unlink(tmp_path)
                except Exception as e:
                    print(f"[resolve] 产物归档失败: {e}")
            # 写新 task 行（继承原 task 的 user_id/system/source）
            new_task = CompileTask(
                task_id=new_task_id,
                user_id=src_task.user_id,
                system_id=src_task.system_id,
                software_name=src_task.software_name,
                source_type=src_task.source_type,
                git_url=src_task.git_url,
                git_branch=src_task.git_branch,
                source_path=src_task.source_path,
                status=TaskStatus.SUCCESS.value if (host_out.exists() and any(host_out.iterdir())) else TaskStatus.FAILED.value,
                artifact_path=str(host_out),
            )
            db.add(new_task)
        except Exception as e:
            print(f"[resolve] 归档新 task 失败: {e}")

    from app.services.notify import notify
    notify(db, user_id=ticket.user_id, type="ticket_reply",
           title=f"你的工单 #{ticket_id} 已解决", link=f"/tickets?focus={ticket_id}",
           actor_user_id=current_user.user_id, merge_key=None)
    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_resolve",
        target_type="ticket",
        target_id=ticket_id,
        details=f"status={old.value if hasattr(old, 'value') else old}→resolved, new_task={new_task_id or 'none'}",
    ))
    db.commit()

    # resolve 终态：agent 使命完成 → 停容器（stop 不删，重新接单可 docker start 复用）
    # 经验草稿/审计都不依赖活容器；孤儿扫描兜底漏网
    if sess is not None:
        import asyncio
        async def _stop_agent():
            try:
                await MANAGER.destroy(ticket_id, stop_only=True)
            except Exception as e:
                print(f"[resolve] agent 容器停止失败: {e}")
        asyncio.create_task(_stop_agent())

    # 可选：自动生成经验草稿 —— 不再同步调 LLM（60-240s 会撞超时），
    # 起后台预览 job，前端 resolve 成功后直接开预览弹窗（复用 job 秒开进度态）
    draft_job_started = False
    if auto_generate_skill and ticket.resolution:
        from app.services.skill_draft import start_preview_job
        from app.models import SessionLocal
        try:
            start_preview_job(SessionLocal, ticket_id)
            draft_job_started = True
        except Exception as e:
            print(f"[resolve] 草稿 job 启动失败: {e}")

    return ApiResponse(
        data={
            "new_task_id": new_task_id,
            "draft_job_started": draft_job_started,
        },
        message="工单已标记为已解决" + ("，经验草稿生成中，请在预览窗口确认" if draft_job_started else ""),
    )


@router.post("/tickets/{ticket_id}/status", response_model=ApiResponse)
async def admin_change_ticket_status(
    ticket_id: int,
    new_status: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """通用状态变更端点：admin 改工单 status（pending→processing 接单 / →resolved 已解决 / →closed 关闭）

    resolve 端点保留兼容老前端；新代码优先用这个 /status 端点。
    """
    from app.models import AuditLog
    try:
        target = TicketStatus(new_status)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"非法状态: {new_status}（仅支持 pending/processing/resolved/closed）")
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if ticket.status == TicketStatus.CLOSED:
        raise HTTPException(status_code=400, detail="工单已关闭，无法变更")
    if ticket.status == target:
        return ApiResponse(message="状态未变化")
    old = ticket.status
    ticket.status = target
    if target == TicketStatus.RESOLVED and not ticket.resolved_at:
        ticket.resolved_at = datetime.utcnow()
    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_status_change",
        target_type="ticket",
        target_id=ticket_id,
        details=f"status={old.value if hasattr(old, 'value') else old}→{target.value}",
    ))
    db.commit()

    # 关闭工单 → 终态回收容器（stop+rm，异步不卡关闭接口）；work_dir/checkpoint/对话记录保留
    if target == TicketStatus.CLOSED:
        import asyncio
        from app.services.ticket_agent import MANAGER
        async def _recycle():
            try:
                r = await MANAGER.recycle(ticket_id)
                print(f"[closed] tkt={ticket_id} 容器回收: {r}")
            except Exception as e:
                print(f"[closed] tkt={ticket_id} 回收异常: {e}")
        asyncio.create_task(_recycle())

    # 接单（pending→processing）→ 异步启动 agent session
    msg_extra = ""
    if (old == TicketStatus.PENDING and target == TicketStatus.PROCESSING):
        import asyncio
        from app.services.ticket_agent import MANAGER
        # 批2-①：闭包不再捕获请求级 ticket/db（原病：响应返回 session 即关，
        # 后台 get_or_create 用死 session/detached ORM）——MANAGER 自建 session 收口
        asyncio.create_task(MANAGER.start_agent_background(ticket.ticket_id))
        msg_extra = "，agent session 正在创建（容器 + 拉源码 + DeepAgent 启动）"

    return ApiResponse(message=f"工单状态已变更为 {target.value}{msg_extra}")


def _task_has_log(t) -> bool:
    """详情懒加载判断：build.log 文件非空 或 DB log_output 非空 → 前端才给"展开日志"入口。
    纯 stat/length 判断不读全文，成本可忽略；任何异常按"无日志"处理（宁缺勿错）。"""
    try:
        from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有
        lf = _artifacts_dir() / t.task_id / "build.log"
        if lf.is_file() and lf.stat().st_size > 0:
            return True
    except Exception:
        pass
    try:
        return bool(t.log_output and t.log_output.strip())
    except Exception:
        return False


@router.get("/tickets/{ticket_id}", response_model=ApiResponse)
async def admin_get_ticket(
    ticket_id: int,
    db: Session = Depends(get_db),
):
    """admin 视角工单详情（含消息流、task 完整信息、resolution、agent session 状态）"""
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    from app.models import TicketMessage, TargetSystem
    # 只返 admin/user 之间的对话（agent 内部消息不入库，不返）
    msgs = db.query(TicketMessage).filter(
        TicketMessage.ticket_id == ticket_id,
        TicketMessage.role.in_(["user", "admin"]),  # 不返 agent/tool（不入库）
    ).order_by(TicketMessage.created_at.asc()).all()

    submitter = db.query(User).filter(User.user_id == ticket.user_id).first()
    if submitter and submitter.deleted_at:
        uname = submitter.original_username or submitter.username
    elif submitter:
        uname = submitter.username
    else:
        uname = "已注销"

    # 任务详情（admin 复现需要）
    task_info = None
    if ticket.task:
        t = ticket.task
        sys_name = None
        if t.system_id:
            ts = db.query(TargetSystem).filter(TargetSystem.system_id == t.system_id).first()
            sys_name = ts.name if ts else None
        # source_size（upload 类型）
        source_size_mb = None
        if t.source_type == "upload" and t.source_path:
            try:
                from pathlib import Path
                p = Path(t.source_path)
                if p.exists():
                    source_size_mb = p.stat().st_size // 1024 // 1024
            except Exception:
                pass
        task_info = {
            "task_str_id": t.task_id,  # T-20261016-...
            "db_id": t.id,
            "has_log_content": _task_has_log(t),  # 懒加载用：日志区默认折叠，有此标记才给"展开"按钮
            "software_name": t.software_name,
            "system_id": t.system_id,
            "system_name": sys_name,
            "source_type": t.source_type,
            "git_url": t.git_url,
            "git_branch": t.git_branch,
            "source_path": t.source_path,
            "source_size_mb": source_size_mb,
            "task_status": str(t.status) if not hasattr(t.status, "value") else t.status.value,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "duration_seconds": t.duration_seconds,
        }

    # agent session 是否活跃
    from app.services.ticket_agent import MANAGER
    from app.models import TicketAgent
    sess = MANAGER.get(ticket_id)
    agent_active = sess is not None
    container_short = sess.container_id[:12] if sess else None

    return ApiResponse(data={
        "ticket_id": ticket.ticket_id,
        "task_id": ticket.task_id,
        "user_id": ticket.user_id,
        "username": uname,
        "title": ticket.title,
        "description": ticket.description,
        "resolution": ticket.resolution,
        "status": str(ticket.status) if not hasattr(ticket.status, "value") else ticket.status.value,
        "source": ticket.source,
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
        "resolved_at": ticket.resolved_at.isoformat() if ticket.resolved_at else None,
        "task": task_info,  # 新：完整任务详情
        "agent_active": agent_active,  # 新
        "container_id_short": container_short,  # 新
        # T8: 是否曾有 agent 会话（Tab2 可用性：接单建过会话才允许切到工作台看历史指令）
        "agent_session_exists": db.query(TicketAgent).filter(TicketAgent.ticket_id == ticket_id).first() is not None,
        "messages": [
            {
                "id": m.id, "role": m.role, "content": m.content,
                "kind": m.kind or "chat",  # T8: chat=对话线(用户可见) / agent_cmd=工作台指令
                "user_id": m.user_id,
                "username": (
                    (m.user.username if m.user and not m.user.deleted_at
                     else (m.user.original_username if m.user else "已注销"))
                ),
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    })


# ==================== Skill 管理 ====================

def _skill_system_ids(sk) -> list:
    """skills.system_ids 是 Text 列存 JSON 字符串（'[3]'）——统一解析出口。
    旧写法 isinstance(x, list) 对 str 恒 False：读侧永远吐 []，前端编辑弹框
    回填即空，保存把看到的空写回库=静默清值（11-27"无法保存"根因实测）。"""
    try:
        v = json.loads(sk.system_ids) if sk.system_ids else []
    except ValueError:
        v = []
    return v if isinstance(v, list) else []

@router.get("/skills", response_model=ApiResponse)
async def list_skills(
    skill_type: Optional[str] = None,
    is_active: Optional[bool] = None,
    search: Optional[str] = None,
    include_deleted: bool = False,
    db: Session = Depends(get_db)
):
    """获取 Skill 列表（按 name/description 模糊匹配）

    默认不显示已软删的（deleted_at IS NOT NULL），传 include_deleted=true 显示全部

    3e（2026-10-23）：列表 defer 掉 skill_content/script_content 大字段（MB 级 TOAST 读，
    编辑器填充改走 /admin/skills/{skill_id} 详情端点单查）；ORM 未加载列序列化恒 None，
    前端旧消费点形状兼容。
    """
    from sqlalchemy.orm import defer
    query = db.query(Skill).options(defer(Skill.skill_content), defer(Skill.script_content))

    if not include_deleted:
        query = query.filter(Skill.deleted_at.is_(None))
    if skill_type:
        query = query.filter(Skill.type == skill_type)
    if is_active is not None:
        query = query.filter(Skill.is_active == is_active)
    if search:
        # 用 ilike 做大小写不敏感模糊匹配（PostgreSQL/SQLite 都支持）
        from sqlalchemy import or_
        like = f"%{search}%"
        query = query.filter(or_(Skill.name.ilike(like), Skill.description.ilike(like)))

    skills = query.order_by(Skill.created_at.desc()).all()

    # 3e：手搭 dict 而非 model_validate——后者 from_attributes 会 getattr 触发
    # defer 列懒加载，defer 白做（实测击穿）。正文两字段恒 None，编辑器走详情端点
    data = []
    for sk in skills:
        data.append({
            "skill_id": sk.skill_id, "name": sk.name, "type": sk.type,
            "description": sk.description,
            "system_ids": _skill_system_ids(sk),   # Text 列存 JSON 字符串——此前 isinstance(list) 判据恒 False：读侧洗 []→编辑一次静默清值（11-27"无法保存"根因）
            "version": sk.version, "is_active": sk.is_active, "source": sk.source,
            "skill_content": None, "script_content": None,
            "deleted_at": sk.deleted_at.isoformat() if sk.deleted_at else None,
        })
    return ApiResponse(data=data)


@router.get("/llm/stats", response_model=ApiResponse)
async def llm_stats():
    """LLM 模型池状态（2026-11-03）：限流/切换可观测——谈提额与排障的唯一数据源。"""
    from app.services.llm_client import llm_stats as _stats
    return ApiResponse(data=_stats())


@router.post("/skills", response_model=ApiResponse)
async def create_skill(
    skill_data: SkillCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """新增 Skill（同步写盘到 skills/<type>/<name>/SKILL.md）"""
    # 检查名称是否已存在
    existing = db.query(Skill).filter(Skill.name == skill_data.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Skill 名称已存在")

    # skill_name 必须合法（slug 校验交给 write_skill_to_disk，这里提前校验友好报错）
    from app.services.skill_loader import _validate_skill_name, _validate_type
    try:
        _validate_skill_name(skill_data.name)
        _validate_type(skill_data.type)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    skill = Skill(
        name=skill_data.name,
        type=skill_data.type,
        description=skill_data.description,
        system_ids=json.dumps(skill_data.system_ids),
        version=skill_data.version,
        skill_content=skill_data.skill_content,
        script_content=skill_data.script_content,
        source="admin",  # 管理页面创建
    )
    db.add(skill)
    # T9批1: 先写盘后 commit（原时序"commit→写盘失败 rollback=no-op"是假回滚）。
    # 新建场景磁盘原无此 skill（name 唯一约束+前面 400 挡过），写盘失败 DB 回滚即全净
    try:
        write_skill_to_disk(
            skill_type=str(skill_data.type),
            skill_name=str(skill_data.name),
            content=str(skill_data.skill_content or ""),
            version=skill_data.version,
        )
    except (ValueError, RuntimeError) as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"SKILL.md 写盘失败（DB 已回滚）: {e}")
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        try:
            remove_skill_from_disk(str(skill_data.type), str(skill_data.name))  # 反向：盘已写 DB 未落
        except Exception as de:
            import logging as _lg; _lg.getLogger(__name__).error("[create_skill] 盘回滚失败: %s", de)
        raise HTTPException(status_code=500, detail=f"DB 写入失败: {e}")
    db.refresh(skill)
    log_audit(db, user_id=current_user.user_id, action="skill_created", target_type="skill",
              target_id=skill.skill_id, target_key=skill.name, request=request,
              details=f"type={skill.type} version={skill.version}")
    db.commit()

    return ApiResponse(data=SkillResponse.model_validate(skill).model_dump())


@router.put("/skills/{skill_id}", response_model=ApiResponse)
async def update_skill(
    skill_id: int,
    skill_data: SkillUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """更新 Skill（同步刷新磁盘 SKILL.md）"""
    skill = db.query(Skill).filter(Skill.skill_id == skill_id).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill 不存在")

    # 改名时校验新名 slug（type 不允许改 — SkillUpdate schema 无该字段）
    if skill_data.name and skill_data.name != skill.name:
        from app.services.skill_loader import _validate_skill_name
        try:
            _validate_skill_name(skill_data.name)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    old_type = str(skill.type)
    old_name = str(skill.name)

    if skill_data.name:
        skill.name = skill_data.name
    if skill_data.description:
        skill.description = skill_data.description
    if skill_data.system_ids is not None:
        skill.system_ids = json.dumps(skill_data.system_ids)
    if skill_data.version:
        skill.version = skill_data.version
    if skill_data.is_active is not None:
        skill.is_active = skill_data.is_active
    if skill_data.skill_content:
        skill.skill_content = skill_data.skill_content

    new_name = str(skill.name)
    # T9批1: 时序=快照旧盘→写新盘→commit→成功后才删旧目录。
    # 原时序两处坑：commit 后写盘失败"回滚"是 no-op；改名先删旧目录、新盘再写失败=旧盘已毁 DB 未提交
    old_disk = read_skill_from_disk(old_type, old_name) if old_name == new_name else None
    try:
        write_skill_to_disk(
            skill_type=old_type,
            skill_name=new_name,
            content=str(skill.skill_content or ""),
            version=str(skill.version) if skill.version else None,
        )
    except (ValueError, RuntimeError) as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"SKILL.md 写盘失败（DB 已回滚）: {e}")
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        try:
            if old_name != new_name:
                remove_skill_from_disk(old_type, new_name)   # 新建的撤掉，旧目录本就未动
            elif old_disk is not None:
                write_skill_to_disk(old_type, old_name, old_disk)  # 恢复快照
        except Exception as de:
            import logging as _lg; _lg.getLogger(__name__).error("[update_skill] 盘回滚失败: %s", de)
        raise HTTPException(status_code=500, detail=f"DB 更新失败: {e}")

    # commit 成功后才清旧目录（改名场景；失败不致命——残留旧目录由 sweep/人工清）
    if old_name != new_name:
        try:
            remove_skill_from_disk(old_type, old_name)
        except RuntimeError as e:
            import logging
            logging.warning("改名时清旧目录失败: %s", e)

    db.refresh(skill)
    _ch = []
    if skill_data.name: _ch.append(f"name={skill_data.name}")
    if skill_data.description: _ch.append("desc")
    if skill_data.system_ids is not None: _ch.append(f"systems={skill_data.system_ids}")
    if skill_data.version: _ch.append(f"ver={skill_data.version}")
    if skill_data.is_active is not None: _ch.append(f"active={skill_data.is_active}")
    if skill_data.skill_content: _ch.append(f"content_len={len(skill_data.skill_content)}")
    log_audit(db, user_id=current_user.user_id, action="skill_updated", target_type="skill",
              target_id=skill_id, target_key=str(skill.name), request=request,
              details="changed:" + ",".join(_ch))
    db.commit()

    return ApiResponse(data=SkillResponse.model_validate(skill).model_dump())


@router.delete("/skills/{skill_id}", response_model=ApiResponse)
async def delete_skill(
    skill_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """删除 Skill（真删）：DB 硬删 Skill 行 + 删磁盘 SKILL.md + 级联清关联 Experience 行

    一致性保证：磁盘 = source of truth，DB = derived cache。删 Skill 后：
      - 磁盘 SKILL.md 删
      - DB Skills 行删
      - 关联的 Experience 行（同 skill_name 且 status='approved'/'synced'）一并删
        避免下次有人提交同 task 时 400 报"已有经验"但实际 Skill 已被删

    旧版设计有"软删 + 回收站"，已废弃（接口保留返回 404/空避免前端点错）
    """
    from app.models import Experience, ExperienceStatus

    skill = db.query(Skill).filter(Skill.skill_id == skill_id).first()
    if not skill:
        raise HTTPException(status_code=404, detail="Skill 不存在")

    skill_type = str(skill.type)
    skill_name = str(skill.name)

    # 1) 级联清关联 Experience 行（approved/synced 状态；submitted/rejected 留给用户后续走完）
    related_exps = db.query(Experience).filter(
        Experience.skill_name == skill_name,
        Experience.status.in_([ExperienceStatus.APPROVED.value, ExperienceStatus.SYNCED.value]),
    ).all()
    related_count = len(related_exps)
    for e in related_exps:
        db.delete(e)
    if related_count:
        logger.info("[delete_skill] 级联清 %d 条关联 Experience 行（skill_name=%s）", related_count, skill_name)

    # 2) DB 硬删 Skill 行
    db.delete(skill)
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"DB 删 Skill 失败: {e}")

    # 3) 同步删磁盘（失败不致命 — DB 已删；磁盘残留下次 reconcile 会清）
    try:
        remove_skill_from_disk(skill_type, skill_name)
    except RuntimeError as e:
        logger.warning("清磁盘失败（DB 已删）: %s", e)

    msg = f"Skill 已删除：{skill_name}"
    if related_count:
        msg += f"（同时清理 {related_count} 条关联经验）"
    log_audit(db, user_id=current_user.user_id, action="skill_deleted", target_type="skill",
              target_id=skill_id, target_key=skill_name, request=request,
              details=f"type={skill_type} cascaded_experiences={related_count}")
    db.commit()
    return ApiResponse(message=msg)


def _parse_frontmatter_field(content: str, field: str) -> str | None:
    """简单 YAML frontmatter 解析（只解顶层 key: value 或 key: [list]）

    不依赖 PyYAML（保持后端 minimal）
    返回字段值；不存在返回 None
    """
    import re
    if not content.startswith("---\n"):
        return None
    end = content.find("\n---", 4)
    if end < 0:
        return None
    fm = content[4:end]
    # 匹配 `field: value` 或 `field: [a, b]`
    m = re.search(rf"^{re.escape(field)}:\s*(.+?)\s*$", fm, re.MULTILINE)
    if not m:
        return None
    val = m.group(1).strip()
    if val.startswith("[") and val.endswith("]"):
        # 列表语法 [a, b] 留给上层处理，这里只返回原始字符串
        return val
    # 去掉行尾注释
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    # 去掉引号
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        val = val[1:-1]
    return val


@router.post("/skills/reconcile", response_model=ApiResponse)
async def reconcile_skills(request: Request, db: Session = Depends(get_db),
                           current_user: User = Depends(get_current_user)):
    """手动触发 reconcile（磁盘 → DB 同步）

    2 状态机：
    - disk_only : 磁盘有，DB 没有 → 插入 DB
    - db_only   : DB 有，磁盘没  → 软删（设 deleted_at），DB 行保留作备份

    前端在进入 SkillLib 页面时自动调一次。
    """
    from app.services.skill_loader import reconcile_all
    stats = reconcile_all(db)
    msg = (
        f"reconcile 完成：磁盘 {stats['total_disks']} / DB {stats['total_dbs']}，"
        f"新增 {stats['disk_only']}，软删 {stats['db_only']}"
    )
    log_audit(db, user_id=current_user.user_id, action="skill_reconcile", target_type="skill",
              request=request, details=msg)
    return ApiResponse(message=msg, data=stats)


@router.post("/skills/sync-content", response_model=ApiResponse)
async def sync_skills_content(request: Request, db: Session = Depends(get_db),
                              current_user: User = Depends(get_current_user)):
    """从磁盘同步 Skill 正文进数据库（页面按钮显式触发，reconcile 只报不写）。
    场景：git pull 更新了 skills/ 磁盘文件，DB 备份行仍旧文本。"""
    from app.services.skill_loader import sync_disk_content
    st = sync_disk_content(db)
    msg = (f"已从磁盘同步 {len(st['synced'])} 篇：" + "、".join(st["synced"][:8])) if st["synced"] else "没有需要同步的内容（磁盘与数据库一致）"
    if st["synced"]:
        log_audit(db, user_id=current_user.user_id, action="skill_sync_content", target_type="skill",
                  request=request, details=f"disk→db synced={st['synced']}")
        db.commit()
    return ApiResponse(message=msg, data=st)


@router.get("/skills/trash", response_model=ApiResponse)
async def list_trash_skills(db: Session = Depends(get_db)):
    """回收站机制已下线（删 = 真删）。保留接口返空，兼容前端可能残留的菜单"""
    return ApiResponse(message="回收站机制已下线，删除即真删", data=[])


@router.get("/skills/{skill_id}", response_model=ApiResponse)
async def get_skill_detail(skill_id: int, db: Session = Depends(get_db)):
    """3e：单 Skill 详情（含正文大字段）——列表已 defer，编辑器/预览从这里取"""
    sk = db.query(Skill).filter(Skill.skill_id == skill_id).first()
    if not sk:
        raise HTTPException(status_code=404, detail="Skill 不存在")
    return ApiResponse(data={
        "skill_id": sk.skill_id, "name": sk.name, "type": sk.type,
        "description": sk.description,
        "system_ids": _skill_system_ids(sk),   # 同列表端点：JSON 字符串解析（11-27 修读侧洗 []）
        "version": sk.version, "is_active": sk.is_active, "source": sk.source,
        "skill_content": str(sk.skill_content or ""),
        "script_content": str(sk.script_content or ""),
        "deleted_at": sk.deleted_at.isoformat() if sk.deleted_at else None,
    })


@router.post("/skills/{skill_id}/restore", response_model=ApiResponse)
async def restore_skill_from_trash(
    skill_id: int,
    db: Session = Depends(get_db)
):
    """回收站机制已下线，永远 410"""
    raise HTTPException(status_code=410, detail="回收站机制已下线，无法恢复；如需重新入库请走 experience 流程")


@router.delete("/skills/{skill_id}/permanent", response_model=ApiResponse)
async def permanently_delete_skill(
    skill_id: int,
    db: Session = Depends(get_db)
):
    """兼容保留：调 DELETE /skills/{id} 即真删（包括磁盘），permanent 端点不再额外做事

    旧版语义：从 DB 硬删（磁盘文件不管）。新版 DELETE /skills/{id} 已包含磁盘删。
    留这个接口兼容老前端，但功能已被 DELETE 覆盖。
    raise HTTPException 让前端明确：本路由该 skill 不存在即可
    """
    skill = db.query(Skill).filter(Skill.skill_id == skill_id).first()
    if skill:
        # 走 DELETE /skills/{id} 的逻辑：DB 硬删 + 磁盘删 + 级联清 Experience
        # 这里直接调 delete_skill 实现（避免重复代码）
        return await delete_skill(skill_id, db)
    raise HTTPException(status_code=404, detail="Skill 不存在（请用 DELETE /admin/skills/{id}）")


# ==================== 目标系统管理 ====================

@router.get("/systems", response_model=ApiResponse)
async def list_systems(
    is_active: Optional[bool] = None,
    db: Session = Depends(get_db)
):
    """获取目标系统列表"""
    query = db.query(TargetSystem)
    
    if is_active is not None:
        query = query.filter(TargetSystem.is_active == is_active)
    
    systems = query.order_by(TargetSystem.created_at.desc()).all()
    
    return ApiResponse(data=[TargetSystemResponse.model_validate(s).model_dump() for s in systems])


@router.post("/systems", response_model=ApiResponse)
async def create_system(
    system_data: TargetSystemCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """新增目标系统"""
    # 唯一性检查（schema 不会报，但 DB unique constraint 会让 commit 抛 IntegrityError）
    existing = db.query(TargetSystem).filter(TargetSystem.name == system_data.name).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"系统名已存在: {system_data.name}")
    system = TargetSystem(
        name=system_data.name,
        base_image=system_data.base_image.strip(),   # 11-04 事故根治：带空格=invalid reference format
        # 11-17 修既有缺口：这两项此前只 update 支持、create 漏传（新建系统填了不生效）
        glibc_version=(system_data.glibc_version or "").strip(),
        pkg_format=(system_data.pkg_format or "").strip(),
        arch=(system_data.arch or "loongarch64").strip().lower(),   # 11-26 多执行机
    )
    db.add(system)
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"DB 写入失败: {e}")
    db.refresh(system)
    log_audit(db, user_id=current_user.user_id, action="system_created", target_type="system",
              target_id=system.system_id, target_key=system.name, request=request,
              details=f"base_image={system.base_image}")
    db.commit()

    return ApiResponse(data=TargetSystemResponse.model_validate(system).model_dump())


@router.put("/systems/{system_id}", response_model=ApiResponse)
async def update_system(
    system_id: int,
    system_data: TargetSystemUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """更新目标系统配置"""
    system = db.query(TargetSystem).filter(TargetSystem.system_id == system_id).first()
    if not system:
        raise HTTPException(status_code=404, detail="目标系统不存在")

    # 改名时检查新名不冲突
    if system_data.name and system_data.name != system.name:
        clash = db.query(TargetSystem).filter(
            TargetSystem.name == system_data.name,
            TargetSystem.system_id != system_id,
        ).first()
        if clash:
            raise HTTPException(status_code=400, detail=f"系统名已存在: {system_data.name}")
        system.name = system_data.name
    if system_data.base_image:
        system.base_image = system_data.base_image.strip()   # 11-04 事故根治：手滑带空格=invalid reference format
    if system_data.glibc_version is not None:
        system.glibc_version = system_data.glibc_version.strip()   # 11-05 配给基线
    if system_data.pkg_format is not None:
        system.pkg_format = system_data.pkg_format.strip()         # 11-17 交付矩阵 rpm/deb
    if system_data.arch is not None:
        system.arch = system_data.arch.strip().lower() or "loongarch64"   # 11-26 多执行机
    if system_data.is_active is not None:
        system.is_active = system_data.is_active

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"DB 更新失败: {e}")
    db.refresh(system)
    log_audit(db, user_id=current_user.user_id, action="system_updated", target_type="system",
              target_id=system_id, target_key=system.name, request=request,
              details=f"fields={list(system_data.model_dump(exclude_unset=True).keys())}")
    db.commit()

    return ApiResponse(data=TargetSystemResponse.model_validate(system).model_dump())


# ==================== 执行机池（11-26 多执行机，设计档 §五①④/§五注/§八） ====================

class ExecutorCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    docker_host: str = Field(default="", max_length=255)   # ""=本机；ssh://root@ip 起步（TLS 备用）
    arch: str = Field(default="loongarch64", max_length=20)
    images: List[str] = Field(default_factory=list)        # 预热镜像清单（面板信息，不做否决）
    nproc: int = Field(default=0, ge=0)
    note: str = Field(default="", max_length=200)


class ExecutorUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=64)
    docker_host: Optional[str] = Field(None, max_length=255)
    arch: Optional[str] = Field(None, max_length=20)
    images: Optional[List[str]] = None
    nproc: Optional[int] = Field(None, ge=0)
    status: Optional[str] = Field(None, pattern="^(online|cooldown|removed)$")
    note: Optional[str] = Field(None, max_length=200)


def _exec_row(e, running: int = 0) -> dict:
    import json as _j
    try:
        _ck = _j.loads(e.checks or "{}")
    except ValueError:
        _ck = {}
    return {"id": e.id, "name": e.name, "docker_host": e.docker_host or "",
            "arch": e.arch or "loongarch64", "images": _j.loads(e.images or "[]"),
            "nproc": e.nproc or 0, "status": e.status or "online",
            "cooldown_until": e.cooldown_until.strftime("%Y-%m-%d %H:%M") if e.cooldown_until else "",
            "last_ping_at": e.last_ping_at.strftime("%m-%d %H:%M") if e.last_ping_at else "",
            "is_builtin": bool(e.is_builtin), "note": (e.note or "")[:120],
            "checks": _ck, "running": running,
            "created_at": e.created_at.strftime("%Y-%m-%d") if e.created_at else ""}


@router.get("/executors", response_model=ApiResponse)
async def list_executors(db: Session = Depends(get_db),
                         current_user: User = Depends(require_admin)):
    """执行机列表 + 在跑任务聚合（面板=选机黑箱的钥匙，设计档§④优先级）"""
    from app.models import Executor
    es = db.query(Executor).order_by(Executor.is_builtin.desc(), Executor.id.asc()).all()
    from sqlalchemy import func as _f
    cnt = dict(db.query(CompileTask.executor_id, _f.count())
               .filter(CompileTask.status == "compiling",
                       CompileTask.executor_id.isnot(None))
               .group_by(CompileTask.executor_id).all())
    return ApiResponse(data={"items": [_exec_row(e, int(cnt.get(e.id, 0))) for e in es]})


@router.post("/executors", response_model=ApiResponse)
async def create_executor(body: ExecutorCreate, request: Request,
                          db: Session = Depends(get_db),
                          current_user: User = Depends(require_admin)):
    """登记执行机（先 ping 通才收——收一台连不上的机器=选机天天冷却 churn）"""
    import json as _j
    from app.models import Executor
    from app.services.executor_pool import client_for
    if db.query(Executor).filter(Executor.name == body.name).first():
        raise HTTPException(status_code=400, detail=f"名称已存在: {body.name}")
    _h = body.docker_host.strip()
    if _h:
        # 12-04 简化：页面只填服务器 IP——裸 IP（v4[:端口]）自动补
        # ssh://root@ 前缀；已是完整 URI（ssh://、tcp://…）原样保留
        if re.fullmatch(r"[\d.]+(:\d+)?", _h):
            _h = f"ssh://root@{_h}"
        if client_for(_h) is None:
            raise HTTPException(status_code=400,
                                detail="连接失败：docker API 不可达（检查 ssh 免密/地址/docker 服务）")
    e = Executor(name=body.name.strip(), docker_host=_h,
                 arch=(body.arch or "loongarch64").strip().lower(),
                 images=_j.dumps([i.strip() for i in body.images if i.strip()]),
                 nproc=body.nproc, note=body.note.strip(), status="online")
    db.add(e)
    db.commit()
    from app.services.audit import log_audit
    log_audit(db, user_id=current_user.user_id, action="executor_created",
              target_type="executor", target_id=e.id, target_key=e.name,
              details=f"host={e.docker_host or '本机'} arch={e.arch}")
    return ApiResponse(data=_exec_row(e))


@router.put("/executors/{exec_id}", response_model=ApiResponse)
async def update_executor(exec_id: int, body: ExecutorUpdate, request: Request,
                          db: Session = Depends(get_db),
                          current_user: User = Depends(require_admin)):
    """更新登记 / 人工处置：online 回池、cooldown 强制挂起、removed 摘除"""
    import json as _j
    from app.models import Executor
    e = db.query(Executor).filter(Executor.id == exec_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="执行机不存在")
    if body.name is not None and not e.is_builtin:
        e.name = body.name.strip()
    if body.docker_host is not None:
        if e.is_builtin:
            raise HTTPException(status_code=400, detail="内置执行机地址不可改")
        e.docker_host = body.docker_host.strip()
    if body.arch is not None:
        e.arch = body.arch.strip().lower()
    if body.images is not None:
        e.images = _j.dumps([i.strip() for i in body.images if i.strip()])
    if body.nproc is not None:
        e.nproc = body.nproc
    if body.note is not None:
        e.note = body.note.strip()
    if body.status is not None:
        if e.is_builtin and body.status == "removed":
            raise HTTPException(status_code=400, detail="内置执行机不可摘除（池子的最后兜底）")
        e.status = body.status
        if body.status == "cooldown":
            from datetime import datetime as _dt, timedelta as _td
            e.cooldown_until = _dt.utcnow() + _td(hours=1)   # 人工挂起 1h，ping 提前回池
        elif body.status == "online":
            e.cooldown_until = None
    db.commit()
    from app.services.audit import log_audit
    log_audit(db, user_id=current_user.user_id, action="executor_updated",
              target_type="executor", target_id=e.id, target_key=e.name,
              details=f"fields={list(body.model_dump(exclude_unset=True).keys())}")
    return ApiResponse(data=_exec_row(e))


@router.delete("/executors/{exec_id}", response_model=ApiResponse)
async def delete_executor(exec_id: int, request: Request,
                          db: Session = Depends(get_db),
                          current_user: User = Depends(require_admin)):
    """摘除=软处理 status=removed（任务归属历史保留）；物理删仅限从未接活的外接机"""
    from app.models import Executor
    e = db.query(Executor).filter(Executor.id == exec_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="执行机不存在")
    if e.is_builtin:
        raise HTTPException(status_code=400, detail="内置执行机不可删除")
    used = db.query(CompileTask).filter(CompileTask.executor_id == e.id).count()
    if used:
        e.status = "removed"
        db.commit()
        from app.services.audit import log_audit
        log_audit(db, user_id=current_user.user_id, action="executor_removed",
                  target_type="executor", target_id=e.id, target_key=e.name,
                  details=f"曾派 {used} 任务，软摘")
        return ApiResponse(message=f"已摘除（曾派 {used} 个任务，登记保留供审计）", data=_exec_row(e))
    db.delete(e)
    db.commit()
    from app.services.audit import log_audit
    log_audit(db, user_id=current_user.user_id, action="executor_deleted",
              target_type="executor", target_id=e.id, target_key=e.name, details="零任务物理删")
    return ApiResponse(message="已删除（无历史任务）")


@router.post("/executors/{exec_id}/probe", response_model=ApiResponse)
async def probe_executor(exec_id: int, db: Session = Depends(get_db),
                         current_user: User = Depends(require_admin)):
    """进池自检/面板刷新：ping+版本+架构+核数+盘水位；通过自动回池、失败如实报"""
    import json as _j
    from app.models import Executor
    from app.services.executor_pool import probe
    e = db.query(Executor).filter(Executor.id == exec_id).first()
    if not e:
        raise HTTPException(status_code=404, detail="执行机不存在")
    r = probe(db, e)
    e.checks = _j.dumps({**r, "checked_at": datetime.utcnow().strftime("%m-%d %H:%M")},
                        ensure_ascii=False)
    db.commit()
    return ApiResponse(data=_exec_row(e), message="自检通过" if r["ok"] else f"自检失败：{r['reason']}")


@router.delete("/systems/{system_id}", response_model=ApiResponse)
async def delete_system(
    system_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """删除目标系统"""
    system = db.query(TargetSystem).filter(TargetSystem.system_id == system_id).first()
    if not system:
        raise HTTPException(status_code=404, detail="目标系统不存在")
    
    # 检查是否有正在运行的任务
    active_tasks = db.query(CompileTask).filter(
        CompileTask.system_id == system_id,
        CompileTask.status.in_(["submitted", "compiling"])
    ).count()
    
    if active_tasks > 0:
        raise HTTPException(status_code=400, detail=f"该系统有 {active_tasks} 个进行中任务，无法删除")
    
    log_audit(db, user_id=current_user.user_id, action="system_deleted", target_type="system",
              target_id=system_id, target_key=system.name, request=request,
              details="result=deleted")
    db.delete(system)
    db.commit()
    
    return ApiResponse(message="目标系统已删除")


# ==================== 用户管理 ====================

@router.get("/users", response_model=ApiResponse)
async def list_users(
    include_deleted: bool = False,
    db: Session = Depends(get_db),
):
    """获取用户列表（默认不显示已软删）"""
    query = db.query(User).order_by(User.created_at.desc())
    if not include_deleted:
        query = query.filter(User.deleted_at.is_(None))
    # 12-02 拍板：未过审的注册申请不进用户列表（只在本页顶部"注册审批"
    # 卡出现）——待审/驳回不是"用户"，混进列表会让权限管理误操作。
    # 存量回填值 approved 不受影响；include_deleted 视图同规则（恢复流
    # 只管已注销，审批归审批卡）。
    query = query.filter(User.reg_status != "pending", User.reg_status != "rejected")
    users = query.all()

    return ApiResponse(data=[
        {
            "user_id": u.user_id,
            "username": u.username,
            "original_username": u.original_username,  # 已软删用户回显真实名
            "role": u.role,
            "last_active": u.last_active.isoformat() if u.last_active else None,
            "is_active": u.is_active,
            "deleted_at": u.deleted_at.isoformat() if u.deleted_at else None,
            "email": u.email, "real_name": u.real_name,
            "department": u.department, "reg_status": u.reg_status,
        }
        for u in users
    ])


@router.get("/users/pending-registrations", response_model=ApiResponse)
async def pending_registrations(db: Session = Depends(get_db)):
    """待审批注册列表（12-01 审批流）"""
    rows = (db.query(User).filter(User.deleted_at.is_(None),
              User.reg_status.in_(["pending", "rejected"]))
            .order_by(User.created_at.desc()).all())
    import json as _json
    return ApiResponse(data=[
        {"user_id": u.user_id, "username": u.username, "email": u.email,
         "real_name": u.real_name, "department": u.department,
         "reg_status": u.reg_status,
         "submitted_at": u.created_at.isoformat() if u.created_at else None,
         "reject_reason": (_json.loads(u.reg_meta or "{}") or {}).get("reject_reason", ""),
         "resubmit_count": (_json.loads(u.reg_meta or "{}") or {}).get("resubmit_count", 0)}
        for u in rows])


@router.get("/users/registrations", response_model=ApiResponse)
async def registration_history(
    include_deleted: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """注册历史（12-02）：走过注册流程的全量账号（reg_meta 非空即注册流
    产物），含已注销行——供管理员统计与追溯。软删只隐行，审计时间线不动。"""
    import json as _json
    q = db.query(User).filter(User.reg_meta.isnot(None), User.reg_meta != "")
    if not include_deleted:
        q = q.filter(User.deleted_at.is_(None))
    rows = q.order_by(User.created_at.desc()).all()
    out = []
    for u in rows:
        try:
            m = _json.loads(u.reg_meta or "{}")
        except ValueError:
            m = {}
        out.append({
            "user_id": u.user_id,
            "username": u.original_username or u.username,
            "real_name": u.real_name or "",
            "department": u.department or "",
            "email": u.email or "",
            "reg_status": u.reg_status,
            "deleted": u.deleted_at is not None,
            "submitted_at": u.created_at.isoformat() if u.created_at else None,
            "reject_reason": m.get("reject_reason", ""),
            "resubmit_count": m.get("resubmit_count", 0),
            "disclaimer_version": m.get("disclaimer_version", ""),
        })
    return ApiResponse(data=out)


@router.get("/users/registrations/{user_id}/timeline", response_model=ApiResponse)
async def registration_timeline(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """单人注册时间线：签字→提交→(驳回/重提)×N→审批 的审计串联。
    审计 target_key 存的是当时用户名（软删后改名，故兼容 original）。"""
    u = db.query(User).filter(User.user_id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="用户不存在")
    names = {n for n in (u.username, u.original_username) if n}
    from app.models import AuditLog
    rows = (db.query(AuditLog).filter(AuditLog.target_type == "user",
             AuditLog.target_key.in_(names),
             AuditLog.action.in_(["disclaimer_accepted", "user_register_submit",
                                  "user_register", "user_approved", "user_rejected",
                                  "user_deleted"]))
            .order_by(AuditLog.id.asc()).all())
    return ApiResponse(data=[
        {"action": r.action, "at": r.created_at.isoformat() if r.created_at else None,
         "actor": (r.details or ""), "by_user_id": r.user_id, "ip": r.ip_address or ""}
        for r in rows])


@router.post("/users/{user_id}/approve-registration", response_model=ApiResponse)
async def approve_registration(
    user_id: int,
    body: UserApprove,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """审批注册：approve → 激活（approved + is_active）；
    reject → 驳回（reason 必填≥5字，用户登录时可见）"""
    import json as _json
    u = db.query(User).filter(User.user_id == user_id,
                              User.deleted_at.is_(None)).first()
    if not u:
        raise HTTPException(status_code=404, detail="用户不存在")
    if (u.reg_status or "approved") == "approved":
        raise HTTPException(status_code=400, detail="该账号已是激活态（非注册待审批）")
    meta = _json.loads(u.reg_meta or "{}")
    if body.action == "approve":
        u.reg_status = "approved"
        u.is_active = True
        meta["approved_by"] = current_user.user_id
        meta["approved_at"] = datetime.utcnow().isoformat() + "Z"
        log_audit(db, user_id=current_user.user_id, action="user_approved", target_type="user",
                  target_key=u.username, details=f"批准注册 {u.real_name}({u.department})",
                  request=request)
    else:
        if len(body.reason.strip()) < 5:
            raise HTTPException(status_code=400, detail="驳回原因必填且不少于 5 字")
        u.reg_status = "rejected"
        u.is_active = False
        meta["reject_reason"] = body.reason.strip()
        meta["rejected_by"] = current_user.user_id
        meta["rejected_at"] = datetime.utcnow().isoformat() + "Z"
        log_audit(db, user_id=current_user.user_id, action="user_rejected", target_type="user",
                  target_key=u.username, details=f"驳回注册: {body.reason.strip()}",
                  request=request)
    u.reg_meta = _json.dumps(meta, ensure_ascii=False)
    db.commit()
    return ApiResponse(message="已" + ("通过" if body.action == "approve" else "驳回"))


@router.delete("/users/registrations/{user_id}", response_model=ApiResponse)
async def delete_registration_record(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """注册记录真删除（12-02 拍板：物理删行，不进注销态）。
    边界（防误删在册用户）：
      · 只放行注册流产物（reg_meta 非空）——admin 预置锚点/手工建号碰不到
      · 已 approved 且名下有任务/工单/经验者拒删（409），请走"注销用户"
    留痕处理：audit_logs.user_id 置 NULL + details 追加墓碑（事件史保留，
    身份抹除——"账本不抹"红线不动）。username/email 唯一位随之释放。"""
    from app.models import AuditLog, CompileTask, Experience, Ticket
    u = db.query(User).filter(User.user_id == user_id).first()
    if not u:
        raise HTTPException(status_code=404, detail="记录不存在")
    if not (u.reg_meta or "").strip():
        raise HTTPException(status_code=400,
                            detail="非注册流账号（预置/手工建号），不在此删除范围——请用「注销用户」")
    if u.role == "admin" or u.user_id == current_user.user_id:
        raise HTTPException(status_code=400, detail="管理员账号不可删除")
    if u.reg_status == "approved" and u.deleted_at is None:
        # 12-03 事故收敛（误删 wuqiong 教训）：过审未注销=正式用户，
        # 注册申请已"转正"——本端点只管申请档案（pending/rejected/
        # 已软删的注册者），杀正式用户归「注销用户」。
        raise HTTPException(status_code=409,
                            detail=f"{u.username} 已通过审批成为正式用户，此处不可删——请用「注销用户」")
    name = u.original_username or u.username
    tomb = f" [注册记录已物理删除 uid={user_id} name={name}]"
    from sqlalchemy import text as _t
    # 事件史保留、身份抹除：user_id 脱钩 + details 挂墓碑；通知随人走
    db.execute(_t("UPDATE audit_logs SET user_id=NULL WHERE user_id=:u"), {"u": user_id})
    db.execute(_t("UPDATE audit_logs SET details=COALESCE(details,'')||:t "
                  "WHERE target_type='user' AND target_key=:n"), {"t": tomb, "n": name})
    db.execute(_t("DELETE FROM notifications WHERE user_id=:u"), {"u": user_id})
    db.delete(u)
    log_audit(db, user_id=current_user.user_id, action="registration_deleted",
              target_type="user", target_key=name,
              details=f"物理删除注册记录 {name}（状态={u.reg_status} 部门={u.department or '-'}）",
              request=request)
    db.commit()
    return ApiResponse(message=f"记录 {name} 已彻底删除（历史事件留档）")


@router.put("/users/{user_id}/password", response_model=ApiResponse)
async def reset_user_password(
    user_id: int,
    body: UserPasswordReset,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """管理员重置指定用户密码（bcrypt rounds=12，与注册/改密一致）"""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 预置 admin 保护（2026-10-28 口径修正）：仅系统预制 admin 账号口令只能本人
    # 重置（防任何其他人——含其他管理员——顶掉它接管）；其余用户（含 admin 角色）
    # 管理员皆可重置
    if target.username == "admin" and target.user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="预制 admin 账号只能本人重置密码")

    target.password_hash = bcrypt.hashpw(
        body.new_password.encode(),
        bcrypt.gensalt(rounds=12)
    ).decode()
    log_audit(db, user_id=current_user.user_id, action="admin_password_reset", target_type="user",
              target_id=user_id, target_key=target.username, request=request,
              details="result=success")   # 零密码痕迹（T10 假审计转正式行）
    db.commit()

    return ApiResponse(message=f"用户 {target.username} 密码已重置")


@router.post("/users", response_model=ApiResponse)
async def create_user(
    body: UserAdminCreate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """管理员新增用户"""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")

    if db.query(User).filter(
        User.username == body.username,
        User.deleted_at.is_(None),  # 已软删的 username=deleted_* 不算占用（同名可重建）
    ).first():
        raise HTTPException(status_code=400, detail="用户名已被占用")

    user = User(
        username=body.username,
        password_hash=bcrypt.hashpw(body.password.encode(), bcrypt.gensalt(rounds=12)).decode(),
        role=body.role,
    )
    db.add(user)
    db.flush()
    log_audit(db, user_id=current_user.user_id, action="user_created", target_type="user",
              target_id=user.user_id, target_key=body.username, request=request,
              details=f"role={body.role}")
    db.commit()
    db.refresh(user)
    return ApiResponse(data={"user_id": user.user_id}, message=f"用户 {user.username} 已创建")


@router.put("/users/{user_id}", response_model=ApiResponse)
async def update_user(
    user_id: int,
    body: UserAdminUpdate,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """管理员编辑用户：改角色 / 启用禁用（也兼容前端原有的 is_active 开关）"""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    # 预置 admin 保护（2026-10-28 口径修正）：仅 admin 账号不可编辑（改角色=降权
    # 接管、禁用=全站锁死）；其他管理员角色行可编辑（delete 端点仍护所有 admin 角色）
    if target.username == "admin":
        raise HTTPException(status_code=403, detail="预制 admin 账号不允许编辑（保护策略）")

    if body.role is None and body.is_active is None:
        raise HTTPException(status_code=400, detail="没有需要修改的字段")

    # 最后一个 admin 不可被降级或禁用（防止平台失去管理员）
    admin_count = db.query(User).filter(User.role == "admin").count()
    losing_admin = (target.role == "admin") and (
        (body.role is not None and body.role != "admin") or (body.is_active is False)
    )
    if losing_admin and admin_count <= 1:
        raise HTTPException(status_code=400, detail="必须保留至少一个可用管理员，不能降级/禁用最后一个 admin")

    if body.role is not None:
        target.role = body.role
    if body.is_active is not None:
        target.is_active = body.is_active
    log_audit(db, user_id=current_user.user_id, action="user_updated", target_type="user",
              target_id=user_id, target_key=target.username, request=request,
              details=f"role={body.role} is_active={body.is_active}")
    db.commit()
    return ApiResponse(message=f"用户 {target.username} 已更新")


@router.delete("/users/{user_id}", response_model=ApiResponse)
async def delete_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """管理员软删用户：保留 user 行 + 所有 task/ticket/exp/audit 引用，统计/历史不丢。
    处理：deleted_at=now + is_active=False + 改名 deleted_<uid>_<ts>（释放 unique）+ 清 password_hash"""
    if user_id == current_user.user_id:
        raise HTTPException(status_code=400, detail="不能删除自己")

    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.deleted_at is not None:
        raise HTTPException(status_code=400, detail="用户已注销")
    if target.role == "admin":
        raise HTTPException(status_code=400, detail=f"用户 {target.username} 是管理员，不可删除")

    now = datetime.utcnow()
    original_name = target.username
    # 改名避开 unique（同一用户名注销后能重新注册）
    target.username = f"deleted_{user_id}_{int(now.timestamp())}"
    target.original_username = original_name
    target.is_active = False
    target.deleted_at = now
    target.deleted_by = current_user.user_id
    # 清 password_hash 防 hash 复用登录
    target.password_hash = ""
    log_audit(db, user_id=current_user.user_id, action="user_deleted", target_type="user",
              target_id=user_id, target_key=original_name, request=request,
              details="mode=soft_delete")
    db.commit()

    return ApiResponse(message=f"用户 {original_name} 已注销（软删，可恢复）")


@router.post("/users/{user_id}/restore", response_model=ApiResponse)
async def restore_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """恢复已软删用户：用户名复位（同名冲突时给出明确报错）"""
    target = db.query(User).filter(User.user_id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    if target.deleted_at is None:
        raise HTTPException(status_code=400, detail="用户未注销，无需恢复")

    restore_name = target.original_username or target.username
    # 冲突检查：同名的另一未删用户
    clash = db.query(User).filter(
        User.username == restore_name,
        User.deleted_at.is_(None),
        User.user_id != user_id,
    ).first()
    if clash:
        raise HTTPException(
            status_code=400,
            detail=f"用户名 {restore_name} 已被其他用户占用，无法恢复；请先改名"
        )

    target.username = restore_name
    target.original_username = None
    target.is_active = True
    target.deleted_at = None
    target.deleted_by = None
    # 密码留着空，让用户走"重置密码"流程
    log_audit(db, user_id=current_user.user_id, action="user_restored", target_type="user",
              target_id=user_id, target_key=restore_name, request=request,
              details="mode=soft_restore")
    db.commit()

    return ApiResponse(message=f"用户 {restore_name} 已恢复，请提醒其走'重置密码'流程")



# ============== 工单 Agent 多轮对话（admin 跟 agent 聊）=============
@router.post("/tickets/{ticket_id}/agent/accept")
async def accept_ticket_and_start_agent(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """接单（pending→processing） + 启动 agent session（建容器 + 拉源码 + DeepAgent）

    接单时一次 Skills 注入：session 创建时 skills 路径一次性加载到 agent。
    """
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if ticket.status == "closed":
        raise HTTPException(status_code=400, detail="工单已关闭")
    if ticket.status == "resolved":
        raise HTTPException(status_code=400, detail="工单已解决")
    if ticket.status != "pending":
        return ApiResponse(message=f"工单已在 {ticket.status} 状态")

    ticket.status = "processing"
    from app.models import AuditLog
    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_accept",
        target_type="ticket",
        target_id=ticket_id,
        details="pending→processing",
    ))
    db.commit()

    # 异步启动 agent（不阻塞 admin 立刻看到详情抽屉）
    import asyncio
    from app.services.ticket_agent import MANAGER
    from app.config import artifacts_dir as _artifacts_dir  # Q1b：公共权威，不再反向 import 引擎私有

    # 批2-①：同上；此现场旧版失败只 print 不落 _errors（admin 看不到错误），一并纠
    asyncio.create_task(MANAGER.start_agent_background(ticket_id))

    return ApiResponse(message="工单已接单，agent session 正在创建（容器 + 拉源码 + DeepAgent 启动）")


@router.get("/tickets/{ticket_id}/agent/status")
async def get_agent_status(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """查 agent session 状态（前端轮询）

    返回字段：
    - active: bool（session 是否建起）
    - container_id / created_at: session 起来时返
    - error: 启动失败的错误信息（admin 可见）
    - phase: 当前阶段（pending/build/ready/failed）
    """
    from app.services.ticket_agent import MANAGER
    from app.models import Ticket
    sess = MANAGER.get(ticket_id)
    err = MANAGER.get_error(ticket_id)
    if not sess:
        # 还没建起来或失败 — 区分 3 种情况给前端清晰提示
        if err:
            return ApiResponse(data={"active": False, "error": err, "phase": "failed"})
        # 看 ticket 当前状态判断 "session 丢失" 还是 "真的在建"
        from app.models import SessionLocal as _SL
        s = _SL()
        ticket = s.query(Ticket).filter(Ticket.ticket_id == ticket_id).first()
        s.close()
        if ticket and ticket.status == "processing":
            # 内存没有但工单在处理中 → DB 有现场（容器/checkpoint）→ 自动恢复，不再让用户手点"重新启动"
            # 幂等：get_or_create 内部有锁+双重检查；这里再挡并发触发（docker 慢，恢复一次要几十秒）
            import asyncio
            from app.services.ticket_agent import RESTORING
            if ticket_id not in RESTORING:
                RESTORING.add(ticket_id)
                async def _restore():
                    try:
                        ss = _SL()
                        t = ss.query(Ticket).filter(Ticket.ticket_id == ticket_id).first()
                        await MANAGER.get_or_create(t, ss)
                        ss.close()
                    except Exception as e:
                        import traceback; traceback.print_exc()
                        MANAGER._errors[ticket_id] = f"{type(e).__name__}: {e}"
                    finally:
                        RESTORING.discard(ticket_id)
                asyncio.create_task(_restore())
            return ApiResponse(data={
                "active": False,
                "phase": "restoring",
                "error": "正在自动恢复 agent 现场（复用容器 + 接回对话），请稍候…",
            })
        # 还没接单 / 正在建
        return ApiResponse(data={"active": False, "phase": "starting"})
    return ApiResponse(data={
        "active": True,
        "container_id": sess.container_id[:12],
        "created_at": sess.created_at,
        "phase": "ready",
    })


@router.get("/tickets/{ticket_id}/agent/history")
async def get_agent_history(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """拉工单对话历史（含 admin / agent / tool / user 角色）"""
    from app.models import TicketMessage
    msgs = db.query(TicketMessage).filter(
        TicketMessage.ticket_id == ticket_id
    ).order_by(TicketMessage.created_at.asc()).all()
    return ApiResponse(data=[
        {
            "id": m.id,
            "role": m.role,
            "content": m.content,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        }
        for m in msgs
    ])


@router.get("/tickets/{ticket_id}/agent/last-response")
async def get_agent_last_response(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """拉最近一次 stream 完成的 agent 响应（供前端 abort 后兜底轮询）

    返回字段：
    - running: bool（stream 还在跑 → 前端继续轮询）
    - response: str | null（agent 最后响应内容；stream 没跑过返 None）
    - tool_calls: list（最近一轮的工具调用记录）
    - agent_unavailable: bool（兼容前端 field）
    """
    from app.services.ticket_agent import MANAGER
    sess = MANAGER.get(ticket_id)
    if not sess:
        return ApiResponse(data={"running": False, "response": None, "tool_calls": [], "agent_unavailable": False})
    return ApiResponse(data={
        "running": bool(sess.agent_state.get("_stream_running", False)),
        "response": sess.agent_state.get("_last_response"),
        "tool_calls": sess.agent_state.get("_last_tool_calls", []),
        "agent_unavailable": False,
    })


# ============== 工单 Agent 多轮对话（admin 跟 agent 聊）=============
def _b3_stamp_ts(new_msgs: list, old_json: str | None) -> None:
    """T9-U 2026-10-23: B3 每条消息补 ts（ISO）。B3 每轮全量重建 state 消息，
    老消息必须继承上一版里同位置的 ts（首见时刻才可信）；新出现的打当前时刻。"""
    from datetime import datetime as _dt
    old_list = []
    try:
        import json as _j
        _parsed = _j.loads(old_json) if old_json else []
        # T9-U: 轮中 partial 快照形状 {"messages":[..], "_partial":..} → 解内层列表再继承
        if isinstance(_parsed, dict):
            _parsed = _parsed.get("messages") or []
        old_list = _parsed if isinstance(_parsed, list) else []
    except Exception:
        old_list = []
    # naive UTC 全链纪律（10-23 时区三踩教训）：曾用 _dt.now()（本地+08）打戳，
    # 与 TicketMessage.created_at(utcnow) 同屏差 8h——工单 87 时间线错乱实锤
    now_iso = _dt.utcnow().isoformat()
    for i, m in enumerate(new_msgs):
        if i < len(old_list) and old_list[i].get("type") == m.get("type") and old_list[i].get("ts"):
            m["ts"] = old_list[i]["ts"]        # 同位置同类型=同一条消息，继承首见时刻
        else:
            m["ts"] = now_iso                  # 新消息（或历史无 ts 的旧行）打当前时刻


@router.get("/tickets/{ticket_id}/agent/messages-history")
async def get_agent_messages_history(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """B3 2026-10-19：拉工单 agent 历史消息（从 ticket_agents.last_messages_json）

    返回字段：
    - messages: list[dict]（type/content/tool_calls/tool_call_id）—— agent/tool 消息
    - source: "db" | "empty"（db 没存历史返空）
    """
    from app.models import TicketAgent as _TAgent, TicketMessage
    import json as _json
    rec = db.query(_TAgent).filter(_TAgent.ticket_id == ticket_id).first()

    # T9-U 读时归一（10-23 时区修复）：存量 B3 ts 是 _b3_stamp_ts 用 datetime.now()
    # （本地 +08）打的，与 created_at(naive UTC) 混源显示差 8h。用 human↔TicketMessage
    # 配对偏移做系统性探测（6h<off<10h 判为本地戳）：命中则整批平移回 UTC，
    # human 本身以 created_at 为权威覆盖。不写回 DB——读时纯函数，幂等。
    # （比"整批同 ts"探测更通用：覆盖每轮增量保存的混合 ts，如工单 87）
    _partial_info = None
    msgs_raw = _json.loads(str(rec.last_messages_json)) if rec and rec.last_messages_json else []
    # T9-U 轮中快照形状 {"messages":[...], "_partial":{...}}：拆出进度标记，按列表走归一逻辑
    if isinstance(msgs_raw, dict):
        _partial_info = msgs_raw.get("_partial")
        msgs_raw = msgs_raw.get("messages") or []
    if not isinstance(msgs_raw, list):
        msgs_raw = []
    if msgs_raw:
        _adm = db.query(TicketMessage).filter(
            TicketMessage.ticket_id == ticket_id, TicketMessage.role == "admin",
            TicketMessage.kind == "agent_cmd").order_by(TicketMessage.id).all()
        _used, _pair = set(), []
        for _m in msgs_raw:
            if _m.get("type") != "human":
                continue
            _c = (_m.get("content") or "").strip()[:60]
            for _a in _adm:
                if _a.id in _used:
                    continue
                if (_a.content or "").strip()[:60] == _c:
                    _used.add(_a.id)
                    _pair.append((_m, _a))
                    break
        if _pair:
            from datetime import datetime as _dt2, timedelta as _td
            _offs = []
            for _m, _a in _pair:
                if _m.get("ts") and _a.created_at:
                    try:
                        _offs.append(_dt2.fromisoformat(_m["ts"]) - _a.created_at)
                    except ValueError:
                        pass
            _local = [o for o in _offs if _td(hours=6) < o < _td(hours=10)]
            if _local:
                _fix = sum(_local, _td()) / len(_local)
                for _m in msgs_raw:
                    if _m.get("ts"):
                        try:
                            _m["ts"] = (_dt2.fromisoformat(_m["ts"]) - _fix).isoformat()
                        except ValueError:
                            pass
            for _m, _a in _pair:
                if _a.created_at:
                    _m["ts"] = _a.created_at.isoformat()  # human 权威时刻
    if not rec or not rec.last_messages_json:
        return ApiResponse(data={"messages": [], "source": "empty"})
    try:
        return ApiResponse(data={"messages": msgs_raw, "source": "db", "partial": _partial_info})
    except Exception as e:
        return ApiResponse(data={"messages": [], "source": "parse_error", "error": str(e)})


@router.get("/tickets/{ticket_id}/agent/phase")
async def get_agent_phase(
    ticket_id: int,
    since_seq: int = 0,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """2026-10-19 方案 2：拉工单调试实时阶段（前端轮询用）

    返回字段：
    - events: list[{phase, detail, ts, seq}]（seq > since_seq 的新事件，按 seq 升序）
    - latest_seq: int（当前最大 seq）
    - done: bool（session 已建完，deep_agent_ready 之后）
    - error: str | None（启动失败信息）
    """
    from app.services.ticket_agent import MANAGER
    sess = MANAGER.get(ticket_id)
    err = MANAGER.get_error(ticket_id)
    if not sess:
        return ApiResponse(data={
            "events": [],
            "latest_seq": 0,
            # 无 session 且无 error = 没有可等的启动过程（pending 查看 / resolve·close 后 session 已移除），
            # done=True 让前端退出轮询；接单启动期 session 从 starting 起就存在于 _sessions，不受影响
            "done": err is None,
            "error": err,
        })
    events = [e for e in sess.phase_events if e.get("seq", 0) > since_seq]
    # done: 看到 deep_agent_ready + session active
    has_ready = any(e["phase"] == "deep_agent_ready" for e in sess.phase_events)
    return ApiResponse(data={
        "events": events,
        "latest_seq": sess._phase_seq,
        "done": has_ready,
        "error": err,
    })


@router.post("/tickets/{ticket_id}/agent/message")
async def post_agent_message(
    ticket_id: int,
    content: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """admin 发送一条消息给 agent → agent 内部 state 累积多轮（不入库）

    返回：本轮 agent 响应（前端 localChat 显示）
    """
    import time as _time
    _t0 = _time.time()
    _marker = f"[post_agent_message] ticket={ticket_id}"
    print(f"{_marker} === ENTER === admin_msg_len={len(content.strip())} content={content.strip()[:60]!r}", flush=True)

    from app.models import AuditLog
    if not content or not content.strip():
        raise HTTPException(status_code=400, detail="消息内容不能为空")

    from app.services.ticket_agent import MANAGER
    sess = MANAGER.get(ticket_id)
    if not sess:
        print(f"{_marker} !!! no session, abort 400", flush=True)
        # A 方案：顺手触发自动恢复（内存没 session 但 DB 有现场 → 后台重建），前端提示稍后再发
        ticket_now = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
        if ticket_now and str(getattr(ticket_now.status, "value", ticket_now.status)) == "processing":
            import asyncio
            async def _kick_restore():
                try:
                    from app.services.ticket_agent import RESTORING
                    if ticket_id in RESTORING:
                        return
                    RESTORING.add(ticket_id)
                    try:
                        await MANAGER.get_or_create(ticket_now, db)
                    finally:
                        RESTORING.discard(ticket_id)
                except Exception as e:
                    MANAGER._errors[ticket_id] = f"{type(e).__name__}: {e}"
            asyncio.create_task(_kick_restore())
            raise HTTPException(status_code=400, detail="agent 现场恢复中（后端重启过，自动重建约 30-90 秒），请稍候再发消息")
        raise HTTPException(status_code=400, detail="agent session 未启动，请先接单")

    # T9-U 停止功能·缺口 B 防御：上一轮仍标记 running（含"停止中"未收敛窗口）→ 拒绝并发开新轮
    if sess.agent_state.get("_stream_running"):
        raise HTTPException(status_code=409, detail="上一轮仍在进行或停止收敛中，请稍候再发（或点『停止』）")
    sess.stop_event.clear()  # 清上一轮停止旗标，防污染本轮
    # 存 admin 消息（用户/管理员互相对话需要持久化；agent 内部消息不存）
    from app.models import TicketMessage
    admin_msg = TicketMessage(
        ticket_id=ticket_id,
        user_id=current_user.user_id,
        role="admin",
        content=content.strip(),
        kind="agent_cmd",  # T8: 工作台指令线，用户端不可见
        is_read=True,
    )
    db.add(admin_msg)
    db.commit()
    db.refresh(admin_msg)

    # 调 agent：agent 内部用 langgraph state 保留多轮上下文，不入库
    from langchain_core.messages import HumanMessage, AIMessage
    sess.agent_state.setdefault("_messages", [])

    full_response = ""
    tool_calls_log = []
    agent_unavailable = False
    try:
        # 用 stream + values 模式（与 stage5 完全相同的调用方式 —— 用户编译任务的 agent 用的就是这个）
        # langgraph state 自动累积多轮对话（InMemorySaver + thread_id config）
        print(f"{_marker} >>> agent.stream START (elapsed={_time.time()-_t0:.2f}s)", flush=True)
        # 标记 stream 正在跑（前端 abort 后可轮询 last-response 兜底）
        sess.agent_state["_stream_running"] = True
        last_msgs = []
        _chunk_n = 0
        _stopped = [False]
        # A3 2026-10-19：把同步 stream 扔到默认 ThreadPoolExecutor，不阻塞 uvicorn event loop
        # 参考 stage5 在 lifespan 线程池里跑的方式，但工单路径直接用 default executor（独立于 stage5 的 8 worker）
        import asyncio as _asyncio
        loop = _asyncio.get_event_loop()

        def _run_stream():
            """同步跑 stream，收集所有 chunk + last_msgs。返回 (_chunk_n, last_msgs)"""
            nonlocal _chunk_n, last_msgs
            try:
                for chunk in sess.agent.stream(
                    {"messages": [{"role": "user", "content": content.strip()}]},
                    config=sess.config,  # 用 session 的 thread_id config（多轮累积）
                    stream_mode="values",
                ):
                    if sess.stop_event.is_set():
                        _stopped[0] = True
                        break
                    _chunk_n += 1
                    msgs = chunk.get("messages", []) if isinstance(chunk, dict) else []
                    if msgs:
                        last_msgs = msgs
            except Exception as e:
                # 把异常 re-raise 到 async 端 catch
                raise
            return _chunk_n, last_msgs

        try:
            _chunk_n, last_msgs = await loop.run_in_executor(None, _run_stream)
        except AssertionError:
            raise  # 让外层 except AssertionError 抓
        except Exception:
            raise
        print(f"{_marker} <<< agent.stream END chunks={_chunk_n} last_msgs_count={len(last_msgs)} (elapsed={_time.time()-_t0:.2f}s) stopped={_stopped[0]}", flush=True)
        # 标记 stream 跑完（_last_response 等取完 last_msgs 再写）
        sess.agent_state["_stream_running"] = False
        if _stopped[0]:
            # 缺口 A 收口：停止轮直接转正（纯 list，dict-partial 灰条不会假"进行中"）
            try:
                _persist_round(ticket_id, content, "（本轮已被管理员停止；现场与已完成步骤保留）", [], current_user.user_id, stopped=True)
            except Exception as _pe:
                print(f"{_marker} persist-after-stop fail: {_pe}", flush=True)
        # 取最后一条 AIMessage 当 agent 响应（不要取 HumanMessage / ToolMessage）
        for m in last_msgs:
            # AIMessage 在 langchain 是 langchain_core.messages.AIMessage
            from langchain_core.messages import AIMessage as _AIMsg
            if isinstance(m, _AIMsg):
                if isinstance(m.content, str):
                    full_response = m.content
                if m.tool_calls:
                    for tc in m.tool_calls:
                        tool_calls_log.append({
                            "tool": tc.get("name", "?"),
                            "input": tc.get("args", {}),
                        })
        # 取完再写（给前端 abort 兜底轮询用）
        sess.agent_state["_last_response"] = full_response
        sess.agent_state["_last_tool_calls"] = tool_calls_log
        print(f"{_marker} agent_response_len={len(full_response)} tool_calls={len(tool_calls_log)} unavailable={agent_unavailable}", flush=True)
        print(f"{_marker} agent_response_preview={full_response[:120]!r}", flush=True)
    except AssertionError as e:
        # deepagents 0.x + langchain 1.0+ 兼容 bug（_intercept_large_tool_result）
        agent_unavailable = True
        sess.agent_state["_stream_running"] = False
        sess.agent_state["_last_response"] = full_response = (
            f"⚠️ Agent 工具调用暂时不可用（deepagents 0.x 与 langchain 1.0+ 兼容问题）\n\n"
            f"错误：{e}\n\n"
            f"你可以先以 LLM 答疑方式继续对话（admin 提问，agent 凭 SKILL.md 文字答），"
            f"但 agent 不能在容器内真实跑命令 / 改源码。\n\n"
            f"解决方案：等 deepagents 升级 / 切换到 langchain 兼容版本。"
        )
    except Exception as e:
        import traceback
        traceback.print_exc()
        full_response = f"[agent 执行出错: {type(e).__name__}: {e}]"
        sess.agent_state["_stream_running"] = False
        sess.agent_state["_last_response"] = full_response

    # agent 消息 / tool_call 消息不写 DB（按产品决策：agent 自己保留上下文，不入库）
    # 仅写 audit_log 留痕
    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_agent_message",
        target_type="ticket",
        target_id=ticket_id,
        details=f"admin→agent: {content.strip()[:100]} | agent→{len(tool_calls_log)}tools | response_len={len(full_response)}",
    ))
    db.commit()

    # 持久化 checkpoint 到 DB（跨进程/重启恢复多轮对话）
    MANAGER.save_checkpoint(ticket_id, db)

    # B3 2026-10-19：把 last_msgs 序列化成 JSON 存 ticket_agents.last_messages_json
    # 让 admin 关闭再打开抽屉时能看到 agent 历史（解决"退出再进 agent 消息丢"问题）
    # 遵循 §62 决策：agent/tool 消息不入库 ticket_messages（user_id NOT NULL 约束），
    # 而是用 ticket_agents 表单独存 JSON blob（不污染 DB ticket_messages）
    try:
        from app.models import TicketAgent as _TAgent
        import json as _json
        from langchain_core.messages import (
            AIMessage as _AIM, HumanMessage as _HM, ToolMessage as _TM
        )
        # 序列化 last_msgs → JSON-friendly
        msgs_for_db = []
        for m in last_msgs:
            entry = {"type": getattr(m, "type", None) or "unknown"}
            content = getattr(m, "content", None)
            entry["content"] = content if isinstance(content, str) else str(content or "")
            tool_calls = getattr(m, "tool_calls", None)
            if tool_calls:
                entry["tool_calls"] = [
                    {"name": tc.get("name", "?"), "args": tc.get("args", {})}
                    for tc in tool_calls
                ]
            tool_call_id = getattr(m, "tool_call_id", None)
            if tool_call_id:
                entry["tool_call_id"] = tool_call_id
            msgs_for_db.append(entry)
        _oldj = None
        _rec0 = db.query(_TAgent).filter(_TAgent.ticket_id == ticket_id).first()
        if _rec0 and _rec0.last_messages_json:
            _oldj = str(_rec0.last_messages_json)
        _b3_stamp_ts(msgs_for_db, _oldj)  # T9-U: 交错时间线需要每条带 ts
        agent_rec = _rec0
        if agent_rec:
            agent_rec.last_messages_json = _json.dumps(msgs_for_db, ensure_ascii=False)
            db.commit()
            print(f"{_marker} B3: saved {len(msgs_for_db)} messages to last_messages_json", flush=True)
    except Exception as e:
        # B3 存失败不阻塞主流程
        print(f"{_marker} B3 save warning: {type(e).__name__}: {e}", flush=True)
        try: db.rollback()
        except: pass

    print(f"{_marker} === EXIT === returning ApiResponse (total_elapsed={_time.time()-_t0:.2f}s)", flush=True)
    return ApiResponse(
        data={
            "admin_msg_id": admin_msg.id,
            "agent_response": full_response,
            "tool_calls": tool_calls_log,
            "agent_active": True,
            "agent_unavailable": agent_unavailable,  # True → 前端显示"agent 不可用"提示
        },
        message="agent 工具不可用（仅 LLM 答疑）" if agent_unavailable else "agent 已回复",
    )


def _b3_serialize_msgs(state_msgs: list) -> list:
    """langgraph 消息对象 → B3 存储条目（轮末与轮中 partial 快照共用，序列化形状单一权威）"""
    out = []
    for m in state_msgs:
        entry = {"type": getattr(m, "type", None) or "unknown"}
        c = getattr(m, "content", None)
        entry["content"] = (c if isinstance(c, str) else str(c or ""))[:4000]
        tcs = getattr(m, "tool_calls", None)
        if tcs:
            entry["tool_calls"] = [
                {"name": tc.get("name", "?"),
                 "id": tc.get("id"),
                 "args": {k: str(v)[:600] for k, v in (tc.get("args") or {}).items()}}
                for tc in tcs
            ]
        tcid = getattr(m, "tool_call_id", None)
        if tcid:
            entry["tool_call_id"] = tcid
        mname = getattr(m, "name", None)
        if mname:
            entry["name"] = mname
        out.append(entry)
    return out


def _b3_partial_snapshot(ticket_id: int, snapshot: dict) -> None:
    """T9-U 2026-10-23 轮中增量快照：一轮 agent 对话跑到一半时（工具调用/结果每有新增，
    且距上次 ≥20s）把进度写 last_messages_json——形状 {"messages":[...], "_partial":{...}}，
    前端识别 _partial 渲染"⏳ 本回合进行中"。轮末 _persist_round 用纯 list 全量覆盖=转正，
    单字段单权威账。旧读取方遇 dict 形状按空史处理（fail-soft，绝不崩）。
    动机（用户报）：中途退出重进，这轮在 DB 里完全隐身——B3 只有轮末两个写点，
    轮中历史只在内存；后端重启则这轮彻底蒸发。"""
    from app.models import SessionLocal as _SL, TicketAgent as _TA
    s = _SL()
    try:
        rec = s.query(_TA).filter(_TA.ticket_id == ticket_id).first()
        if rec:
            rec.last_messages_json = json.dumps(snapshot, ensure_ascii=False)
            s.commit()
    except Exception as se:
        try:
            s.rollback()
        except Exception:
            pass
        _log.debug("[ticket=%s] partial 快照失败(不影响主流程): %s", ticket_id, se)
    finally:
        s.close()


def _persist_round(ticket_id: int, content: str, full_response: str,
                   tool_calls_log: list, user_id: int, stopped: bool = False) -> None:
    """SSE stream 收尾持久化：checkpoint + agent 历史 + 审计（在 worker 线程调用，
    与 HTTP 连接生死无关 —— 客户端断开也不丢本轮）。失败仅记日志不抛。"""
    from app.models import SessionLocal, TicketAgent as _TAgent, AuditLog as _AL
    from app.services.ticket_agent import MANAGER
    _log = logging.getLogger("ticket_agent_stream")
    s = SessionLocal()
    try:
        MANAGER.save_checkpoint(ticket_id, s)
        # B3：agent 完整消息序列（含 ToolMessage 结果 → 重开抽屉时穿插显示）存 JSON blob
        sess = MANAGER.get(ticket_id)
        if sess and sess.config:
            state_msgs = []
            try:
                st = sess.agent.get_state(sess.config)
                state_msgs = (st.values or {}).get("messages", []) if st else []
            except Exception as ge:
                _log.warning(f"[ticket={ticket_id}] get_state for B3 失败: {ge}")
            if state_msgs:
                msgs_for_db = _b3_serialize_msgs(state_msgs)
                rec = s.query(_TAgent).filter(_TAgent.ticket_id == ticket_id).first()
                if rec:
                    _b3_stamp_ts(msgs_for_db, str(rec.last_messages_json) if rec.last_messages_json else None)
                    rec.last_messages_json = json.dumps(msgs_for_db, ensure_ascii=False)
                    _log.info(f"[ticket={ticket_id}] B3: saved {len(msgs_for_db)} msgs to last_messages_json")
        s.add(_AL(
            user_id=user_id,
            action="ticket_agent_message_stream",
            target_type="ticket",
            target_id=ticket_id,
            details=f"stream: {content.strip()[:100]} | tools={len(tool_calls_log)} | len={len(full_response)}" + (" | STOPPED-by-admin" if stopped else ""),
        ))
        s.commit()
        _log.info(f"[ticket={ticket_id}] [persist] round saved (checkpoint+B3)")
    except Exception as e:
        _log.warning(f"[ticket={ticket_id}] persist 失败: {type(e).__name__}: {e}")
        try: s.rollback()
        except Exception: pass
    finally:
        s.close()


@router.post("/tickets/{ticket_id}/agent/stream")
async def stream_agent_message(
    ticket_id: int,
    content: str,
    db: Session = Depends(get_db),  # 用于鉴权，不在 generator 内用
    current_user: User = Depends(get_current_user),
):
    """流式端点：admin 跟 agent 多轮对话 —— SSE 边想边打字

    SSE 事件类型（data: {"type": "...", ...}）：
    - "delta"：AI 输出 token 增量（content 字段是文字片段）
    - "tool"：agent 调工具（tool + input 字段）
    - "done"：流结束（response 字段是完整 agent_response）
    - "error"：出错（message 字段）
    """
    from fastapi.responses import StreamingResponse
    from app.models import TicketMessage, AuditLog
    from app.services.ticket_agent import MANAGER
    from langchain_core.messages import AIMessage as _AIMsg
    # 2026-10-19：静 httpx 噪音（每个 LLM HTTP 请求 1 行 INFO 太啰嗦）
    for _h in ("httpx", "httpx2", "httpcore", "httpcore2", "openai", "openai2"):
        logging.getLogger(_h).setLevel(logging.WARNING)
    _log = logging.getLogger("ticket_agent_stream")  # 命名 logger 方便 grep
    _log.setLevel(logging.INFO)

    sess = MANAGER.get(ticket_id)
    if not sess:
        raise HTTPException(status_code=400, detail="agent session 未启动")

    # 2026-10-19：结构化 log（"记录每次发了什么，收了什么"）
    _log.info(f"[ticket={ticket_id}] [admin→agent] user_msg: {content.strip()[:200]!r}")
    # T9-U 停止功能·缺口 B 防御（SSE 入口同构）
    if sess.agent_state.get("_stream_running"):
        raise HTTPException(status_code=409, detail="上一轮仍在进行或停止收敛中，请稍候再发（或点『停止』）")
    sess.stop_event.clear()

    async def event_gen():
        # 1) 存 admin 消息
        from app.models import SessionLocal
        s = SessionLocal()
        try:
            admin_msg = TicketMessage(
                ticket_id=ticket_id,
                user_id=current_user.user_id,
                role="admin",
                content=content.strip(),
                kind="agent_cmd",  # T8: 工作台指令线，用户端不可见
                is_read=True,
            )
            s.add(admin_msg)
            s.add(AuditLog(
                user_id=current_user.user_id,
                action="ticket_agent_message_stream_start",
                target_type="ticket",
                target_id=ticket_id,
                details=content.strip()[:100],
            ))
            s.commit()
            admin_msg_id = admin_msg.id
        finally:
            s.close()

        yield f"data: {json.dumps({'type': 'admin_msg_id', 'id': admin_msg_id})}\n\n"

        # 2) 流式跑 agent —— 2026-10-19 方案 B：worker 线程 + asyncio.Queue
        # 关键：agent.stream() 是同步 generator，**在 async def 里直接调会阻塞 event loop**。
        # 修法：run_in_executor 扔到 ThreadPoolExecutor，worker 把每个 chunk 推 asyncio.Queue。
        # event_gen 协程 await queue.get() 拿 chunk，不阻塞 event loop。
        # 参考 stage5 编译任务 BROADCASTER 模式（ws_broadcaster.py）。
        import asyncio as _asyncio
        from starlette.requests import Request as _Req
        _q: _asyncio.Queue = _asyncio.Queue(maxsize=256)  # 临时 queue 跨 thread
        full_response = ""
        tool_calls_log = []
        agent_unavailable = False
        _t0 = time.time()
        _n_llm_chunks = 0

        def _stream_worker():
            """worker thread：同步跑 agent.stream()，每 chunk 推 _q
            2026-10-19 修 tool 碎片刷屏：langchain stream_mode="messages" 把一次 tool_call
            按 token 拆成几十个 chunk（name 先出、args 后出）。之前把每个 chunk 都当一次
            调用推 → UI 刷屏 [execute] {} [] {}，看着像死循环（实际 14 次调用被推成几百条）。
            现在：按 tool_call_chunks 的 index 累积 args 分块，args JSON 完整才推 1 次。
            finish_reason 时兜底 flush（id 缺失/JSON 不完整的也不丢）。
            """
            nonlocal full_response, tool_calls_log, agent_unavailable, _n_llm_chunks
            # T9-U：SSE 路径此前从不置 _stream_running —— 409 并发防御/停止收敛/abort 轮询
            # 都以此字段为唯一"在跑"判据，补齐与 /agent/message 路径同构
            sess.agent_state["_stream_running"] = True
            _tool_count: dict[str, int] = {}  # 限速统计（现在按"真实调用次数"计）
            _n_dropped = 0  # 修 QueueFull：丢的 chunk 数（debug 用）
            _tc_acc: dict = {}        # index → {id, name, args_str}（分块累积）
            _tc_emitted: set = set()  # 已推过的 tool_call id（去重）

            # T9-U 轮中快照：每有 tool 进展且距上次 ≥20s，把 langgraph state 已成形消息
            # 以 {"messages":[...], "_partial":{...}} 形状写 B3（轮末 _persist_round 覆盖=转正）。
            # get_state 只读内存 checkpointer，毫秒级；失败静默（下轮再来）。
            _snap_ts = [0.0]
            def _maybe_snapshot():
                _now = time.time()
                if _now - _snap_ts[0] < 20:
                    return
                _snap_ts[0] = _now
                try:
                    st = sess.agent.get_state(sess.config)
                    _msgs = _b3_serialize_msgs((st.values or {}).get("messages", []) if st else [])
                    if _msgs:
                        _b3_partial_snapshot(ticket_id, {
                            "messages": _msgs,
                            "_partial": {"round_started_at": datetime.utcnow().isoformat(),
                                         "admin_content": content.strip()[:500]},
                        })
                except Exception as _se:
                    _log.debug("[ticket=%s] partial 快照异常(跳过): %s", ticket_id, _se)

            def _safe_put(item):
                """put_nowait 满则吞掉 + 计数（不抛 QueueFull 把 worker 弄崩）"""
                nonlocal _n_dropped
                try:
                    _q.put_nowait(item)
                except Exception:
                    _n_dropped += 1
                    if _n_dropped in (1, 10, 100, 1000):
                        _log.warning(f"[ticket={ticket_id}] queue 满，丢 {_n_dropped} chunk（客户端慢/断）")

            def _emit_tool(_name, _args, _tc_id=None):
                """一次真实 tool_call → 1 个 friendly 事件 + 1 条 log（带 id 供前端关联 result）"""
                _cmd = _args.get("command", "") if isinstance(_args, dict) else str(_args)[:80]
                if not _cmd and isinstance(_args, dict):
                    _cmd = ", ".join(f"{k}={str(v)[:40]}" for k, v in list(_args.items())[:3])
                _tool_count[_name or "?"] = _tool_count.get(_name or "?", 0) + 1
                _cnt = _tool_count[_name or "?"]
                if _cnt == 1:
                    _log.info(f"[ticket={ticket_id}] [TOOL] {_name} ({str(_cmd)[:100]})")
                elif _cnt == 5:
                    _log.warning(f"[ticket={ticket_id}] [TOOL] {_name} 重复调用 ≥5 次（可能 agent 绕圈）")
                tool_calls_log.append({"tool": _name, "input": _args})
                _safe_put({
                    "type": "tool",
                    "id": _tc_id,
                    "tool": _name,
                    "input": _args,
                    "content": f"[{_name or '?'}] {_cmd[:120]}" if _cmd else f"[{_name or '?'}] (无参数)",
                })
                _maybe_snapshot()
            _stopped = [False]  # T9-U 停止功能：admin 点停 → chunk 边界 break
            try:
                for chunk in sess.agent.stream(
                    {"messages": [{"role": "user", "content": content.strip()}]},
                    config=sess.config,
                    stream_mode="messages",
                ):
                    if sess.stop_event.is_set():
                        _stopped[0] = True
                        _log.info(f"[ticket={ticket_id}] [STOP] 收到停止信号，break on chunk 边界 (chunks={_n_llm_chunks})")
                        break
                    _n_llm_chunks += 1
                    if isinstance(chunk, tuple) and len(chunk) >= 1:
                        msg = chunk[0]
                    elif isinstance(chunk, dict):
                        msg = chunk.get("messages", [None])[-1] if chunk.get("messages") else None
                    else:
                        continue
                    if msg is None:
                        continue
                    # AI 输出 token
                    if isinstance(msg, _AIMsg):
                        if isinstance(msg.content, str) and msg.content:
                            full_response += msg.content
                            _safe_put({"type": "delta", "content": msg.content})
                        # —— tool_call 按 id 去重累积，完整才推 1 次 ——
                        tccs = getattr(msg, "tool_call_chunks", None) or []
                        for tcc in tccs:
                            idx = tcc.get("index") if tcc.get("index") is not None else 0
                            slot = _tc_acc.setdefault(idx, {"id": None, "name": "", "args_str": ""})
                            if tcc.get("id"):
                                slot["id"] = tcc["id"]
                            if tcc.get("name"):
                                slot["name"] = tcc["name"]  # name 只在首块出现，直接赋值
                            if tcc.get("args"):
                                slot["args_str"] += tcc["args"]
                            # id 已知、args_str 非空、且能解析成完整 JSON → 推 1 次
                            # （关键：args_str 为空时不能当 "{}" 提前推——那才是碎片来源）
                            if slot["id"] and slot["args_str"] and slot["id"] not in _tc_emitted:
                                try:
                                    parsed = json.loads(slot["args_str"])
                                except json.JSONDecodeError:
                                    continue
                                _tc_emitted.add(slot["id"])
                                _emit_tool(slot["name"], parsed, slot["id"])
                        # finish_reason 兜底：flush 未推的 slot（id 缺失或 args 不完整的）
                        rm = getattr(msg, "response_metadata", None) or {}
                        finish = rm.get("finish_reason") if isinstance(rm, dict) else None
                        if finish in ("tool_calls", "stop"):
                            for slot in _tc_acc.values():
                                key = slot["id"] or f"noflag:{slot['name']}:{slot['args_str'][:80]}"
                                if key in _tc_emitted:
                                    continue
                                _tc_emitted.add(key)
                                try:
                                    parsed = json.loads(slot["args_str"] or "{}")
                                except json.JSONDecodeError:
                                    parsed = {"command": slot["args_str"][:200]}
                                _emit_tool(slot["name"], parsed, slot["id"])
                            _tc_acc.clear()
                        # 注：不加 "if not tccs and msg.tool_calls" 兜底——实测
                        # langchain 每个含 tcc 的 AIMessage 都附带"合并至今"的 msg.tool_calls
                        # （args 不完整时为 {}），且流结束后会重发一个**完整**消息；
                        # finish_reason flush 已保证不丢，重复通道只会造成碎片二次推。
                    elif getattr(msg, "type", None) == "tool":
                        # 2026-10-19：ToolMessage 工具结果推给前端（穿插在 tool 气泡后）
                        # 之前"不发避免噪音"导致 UI 只见调用不见输出
                        _tout = msg.content if isinstance(msg.content, str) else str(msg.content or "")
                        _safe_put({
                            "type": "tool_result",
                            "name": getattr(msg, "name", "") or "",
                            "tool_call_id": getattr(msg, "tool_call_id", "") or "",
                            "content": _tout[:1200],
                        })
                        _maybe_snapshot()
            except AssertionError as e:
                agent_unavailable = True
                err = f"⚠️ Agent 工具调用暂时不可用：{e}"
                full_response = err
                _log.warning(f"[ticket={ticket_id}] [agent] AssertionError: {e}")
                _safe_put({"type": "error", "message": err})
            except Exception as e:
                import traceback as _tb
                _tb.print_exc()
                err = f"[agent 执行出错: {type(e).__name__}: {e}]"
                full_response = err
                _log.error(f"[ticket={ticket_id}] [agent] Exception: {type(e).__name__}: {e}")
                _safe_put({"type": "error", "message": err})
            finally:
                # sentinel：标记流结束
                # tool 调用统计（哪些调了 N 次）—— 现在是真实次数（之前是碎片次数）
                _tool_summary = ", ".join(f"{k}×{v}" for k, v in sorted(_tool_count.items(), key=lambda x: -x[1])[:5])
                sess.agent_state["_stream_running"] = False
                if _stopped[0]:
                    _safe_put({"type": "stopped", "message": "已停止（本轮部分内容已保留）"})
                    if not full_response:
                        full_response = "（本轮已被管理员停止；已完成的步骤保留在会话现场，收到新指令后从上一完整状态继续）"
                _safe_put(None)
                _log.info(f"[ticket={ticket_id}] [stream done] elapsed={time.time()-_t0:.2f}s chunks={_n_llm_chunks} tools={len(tool_calls_log)} [{_tool_summary}] resp_len={len(full_response)} agent_unavailable={agent_unavailable} dropped={_n_dropped}")
                # 2026-10-20：持久化挪进 worker 线程收尾（原先在 event_gen 协程里，
                # 客户端断连 → 协程被 cancel → checkpoint/历史不落库，"agent 跑完了但
                # 回来看不见这轮回复"）。sentinel 先发不卡 UI，DB 写慢无所谓。
                try:
                    _persist_round(ticket_id, content, full_response, tool_calls_log,
                                   current_user.user_id, stopped=_stopped[0])
                except Exception as pe:
                    _log.error(f"[ticket={ticket_id}] persist-round 失败: {type(pe).__name__}: {pe}")

        # 在默认 ThreadPoolExecutor 跑 worker（不阻塞 event loop）
        loop = _asyncio.get_event_loop()
        worker_task = loop.run_in_executor(None, _stream_worker)

        # event_gen 协程：从 _q 拿 → yield；客户端断（task cancelled）就退出
        try:
            while True:
                # 让 event loop 喘气 + 处理 client disconnect
                if _asyncio.current_task() and _asyncio.current_task().cancelled():
                    break
                try:
                    item = await _asyncio.wait_for(_q.get(), timeout=1.0)
                except _asyncio.TimeoutError:
                    # 每 1s 检查一次客户端断连 + 让出 loop
                    continue
                if item is None:  # sentinel
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"
        except (_asyncio.CancelledError, GeneratorExit):
            # 客户端断连 — StreamingResponse 会 cancel 这个协程
            _log.info(f"[ticket={ticket_id}] [SSE] client disconnected, aborting worker")
            # worker 还在 thread 跑，无法 cancel（run_in_executor 没 Future handle 暴露）
            # 但 worker 跑完会把 _q 填满 → 自然 GC；下次新 stream 会创新 _q
            raise

        # 3) 持久化已在 worker 线程收尾完成（_persist_round，2026-10-20 挪出协程避免断连丢历史）

        # 4) 收尾
        yield f"data: {json.dumps({'type': 'done', 'response': full_response, 'tool_calls': tool_calls_log, 'agent_unavailable': agent_unavailable}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream")


@router.post("/tickets/{ticket_id}/cleanup-container")
async def cleanup_ticket_container(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """admin 手动清理 agent 容器（stop 不删，重新接单可复用；保留磁盘 artifacts/）"""
    from app.services.ticket_agent import MANAGER
    from app.models import AuditLog

    ok = await MANAGER.destroy(ticket_id, stop_only=True)
    if not ok:
        return ApiResponse(message="无活跃 agent session")

    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_container_cleanup",
        target_type="ticket",
        target_id=ticket_id,
        details="manual",
    ))
    db.commit()
    return ApiResponse(message="容器已清理，磁盘产物保留")


@router.post("/tickets/{ticket_id}/agent/stop", response_model=ApiResponse)
async def stop_agent_round(ticket_id: int, db: Session = Depends(get_db),
                           current_user: User = Depends(get_current_user)):
    """T9-U 工单 Agent「停止当前轮」（docs/ticket-agent-stop-design.md 修订版）

    语义：停本轮执行（杀活跃命令+chunk 边界 break），容器/现场/上下文全保留，
    下条指令从上一完整状态续跑。与 cleanup-container/force-cleanup 三级语义不混。
    异步收敛：stopping=true 表示信号已发；轮在下一命令返回/下一 chunk 边界停。
    击杀实现（本日实验两次纠偏）：exec_inspect().Pid 恒 0 宿主击杀不可信 →
    _exec 注入 HBEXEC_TAG 环境标记，容器内按标记杀进程组（docker_backend.kill_active_execs）。
    """
    import threading as _th
    from app.services.ticket_agent import MANAGER
    sess = MANAGER.get(ticket_id)
    if not sess:
        raise HTTPException(status_code=400, detail="agent session 未启动")
    if not sess.agent_state.get("_stream_running"):
        return ApiResponse(message="当前无进行中的轮次", data={"stopping": False})
    sess.stop_event.set()
    # 评审精确化2：全量击杀活跃 exec（含"同一命令并发跑两次"的所有分身）
    try:
        killed = sess.backend.kill_active_execs(15)  # SIGTERM 进程组
    except Exception:
        killed = 0
    # 60s 升级 SIGKILL：只打仍挂在登记簿上的（已自然返回的 finally 已清账=不碰）
    def _escalate():
        try:
            if getattr(sess.backend, "exec_registry", None):
                n2 = sess.backend.kill_active_execs(9)
                if n2:
                    import logging
                    logging.getLogger("ticket_agent_stream").info(
                        f"[ticket={ticket_id}] [STOP] SIGKILL 升级击杀 {n2} 组")
        except Exception:
            pass
    _th.Timer(60, _escalate).start()
    db.add(AuditLog(user_id=current_user.user_id, action="ticket_agent_stop",
                    target_type="ticket", target_id=ticket_id,
                    details=f"stop round; groups_sigterm={killed}"))
    db.commit()
    return ApiResponse(data={"stopping": True, "groups_sigterm": killed})


@router.post("/tickets/{ticket_id}/agent/force-cleanup", response_model=ApiResponse)
async def force_cleanup_ticket_agent(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """admin 强制清理 agent（删 work_dir + DB 记录）

    与 cleanup-container 区别：
    - cleanup: 只停容器，work_dir + checkpoint 保留（下次接单复用）
    - force-cleanup: 删 work_dir + DB 记录（下次接单要重新 git clone + docker run）
    """
    from app.services.ticket_agent import MANAGER
    from app.models import AuditLog, TicketAgent
    import shutil
    from pathlib import Path as _Path  # 别名避免与 SQLAlchemy Path 冲突

    # 1) 停容器（保留内存 session 清理）
    await MANAGER.destroy(ticket_id)

    # 2) 删 work_dir（含 .agent_state.json、.patches/、src/）
    rec = db.query(TicketAgent).filter(TicketAgent.ticket_id == ticket_id).first()
    if rec and rec.work_dir:
        try:
            work_path = _Path(rec.work_dir)
            if work_path.exists():
                import asyncio as _aio
                await _aio.to_thread(shutil.rmtree, str(work_path), True)
        except Exception as e:
            print(f"[force-cleanup] 删 work_dir 异常: {e}")
        rec.work_dir = None
        rec.checkpoint_path = None

    # 3) 删 DB 行
    if rec:
        db.delete(rec)

    db.add(AuditLog(
        user_id=current_user.user_id,
        action="ticket_agent_force_cleanup",
        target_type="ticket",
        target_id=ticket_id,
        details="manual force cleanup",
    ))
    db.commit()
    return ApiResponse(message="已强制清理：容器停 + work_dir 删 + DB 记录删。下次接单要重新 git clone。")


@router.post("/tickets/{ticket_id}/agent/retry", response_model=ApiResponse)
async def retry_ticket_agent(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """重试 agent 启动（启动失败时 admin 手动触发）

    流程：
    1. 校验工单存在 + status=processing
    2. 清掉旧 error
    3. 异步重启 _create_session
    """
    from app.services.ticket_agent import MANAGER
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if ticket.status != "processing":
        raise HTTPException(status_code=400, detail="工单非处理中，无需重新启动")

    # 清掉旧 error + 已有的 session（如果有但坏了）
    MANAGER._errors.pop(ticket_id, None)
    if MANAGER.get(ticket_id):
        # 已有 session — 保留；让 admin 先清理容器
        return ApiResponse(message="agent session 已存在，如需重建请先清理容器")

    # 异步重试
    import asyncio
    # 批2-①：同上，请求级 ticket/db 不进后台闭包
    asyncio.create_task(MANAGER.start_agent_background(ticket_id))

    return ApiResponse(message="agent 重新启动已触发，请稍候查看状态")


# ============== 生成 SKILL.md（手动 / 自动）=============
@router.post("/tickets/{ticket_id}/generate-skill")
async def generate_skill_endpoint(
    request: Request,
    ticket_id: int,
    skill_name: Optional[str] = None,
    skill_type: str = "layer2-lessons",
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """工单经验提交审核（预览确认后走 experience 审批流）

    body（可选）：{"skill_content": "...", "skill_name": "..."}
    - 带 skill_content：admin 在预览弹窗编辑过的草稿，用它提交
    - 不带：后端按模板现生成（resolve+勾选时的快捷路径）
    """
    from app.services.skill_draft import generate_skill_from_ticket
    payload = {}
    try:
        payload = await request.json()
    except Exception:
        pass
    edited_content = payload.get("skill_content")
    edited_name = payload.get("skill_name") or skill_name
    try:
        exp_id = generate_skill_from_ticket(
            db=db, ticket_id=ticket_id, current_user=current_user,
            skill_name=edited_name, skill_type=skill_type,
            skill_content_override=edited_content,
        )
        db.commit()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"生成失败: {e}")
    return ApiResponse(
        data={"experience_id": exp_id},
        message=f"经验草稿已提交审核（#{exp_id}），请到「审批」页预览确认",
    )


@router.get("/tickets/{ticket_id}/generate-skill/preview")
async def preview_skill_draft(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """预览工单经验草稿（不写 DB）—— 同步版：LLM 要 1-4 分钟，前端一般走 /preview-job 异步轮询"""
    from app.services.skill_draft import build_skill_draft_preview
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if not ticket.resolution:
        raise HTTPException(status_code=400, detail="工单还没有解决说明，请先标记已解决再生成经验")
    try:
        draft = build_skill_draft_preview(db, ticket)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"草稿生成失败: {e}")
    return ApiResponse(data=draft)


@router.post("/tickets/{ticket_id}/generate-skill/preview-job")
async def start_preview_job(
    ticket_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """异步起 LLM 草稿生成任务（秒回，前端轮询 /preview-job/status）。

    LLM 思考模型生成 60-240s+，同步等待会撞 HTTP 超时；改后台线程 + 轮询。
    """
    from app.services.skill_draft import start_preview_job
    from app.models import SessionLocal
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id, Ticket.deleted_at.is_(None)).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="工单不存在")
    if not ticket.resolution:
        raise HTTPException(status_code=400, detail="工单还没有解决说明，请先标记已解决再生成经验")
    job = start_preview_job(SessionLocal, ticket_id)
    return ApiResponse(data={"status": job["status"]}, message="草稿生成中" if job["status"] == "running" else "任务已存在")


@router.get("/tickets/{ticket_id}/generate-skill/preview-job/status")
async def preview_job_status(
    ticket_id: int,
    current_user: User = Depends(get_current_user),
):
    """轮询草稿生成任务：running / done(result) / error(message) / none(未启动)"""
    from app.services.skill_draft import get_preview_job
    job = get_preview_job(ticket_id)
    if not job:
        return ApiResponse(data={"status": "none"})
    return ApiResponse(data={
        "status": job["status"],
        "result": job.get("result"),
        "error": job.get("error"),
        "elapsed": round(__import__("time").time() - job["started_at"], 1),
    })


# ============== 工单详情：join task 返完整信息（admin 复现需要）=============
# 已有 admin_get_ticket，扩展返回 git_url / source_path / system_name


# ==================== T10 操作日志审计（读层） ====================

@router.get("/audit-logs", response_model=ApiResponse)
async def list_audit_logs(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user_id: Optional[int] = None,
    action: Optional[str] = None,
    target_type: Optional[str] = None,
    q: Optional[str] = None,               # 模糊：target_key / details
    date_from: Optional[str] = None,       # naive UTC ISO（前端传本地日 0 点换算，或直带 Z）
    date_to: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """审计日志分页查询（倒序）。只读端点——无删除/更新路径，append-only 语义保持。
    details 列表回显截 200 字符（列表瘦身教训同款），全文点开看。"""
    from app.models import AuditLog as AL
    from sqlalchemy import or_
    query = db.query(AL, User.username).outerjoin(User, AL.user_id == User.user_id)
    if user_id is not None:
        query = query.filter(AL.user_id == user_id)
    if action:
        query = query.filter(AL.action == action)
    if target_type:
        query = query.filter(AL.target_type == target_type)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(AL.target_key.ilike(like), AL.details.ilike(like)))
    for bound, op in ((date_from, "__ge__"), (date_to, "__le__")):
        if bound:
            try:
                dtv = datetime.fromisoformat(bound.replace("Z", "").replace("+00:00", ""))
                query = query.filter(getattr(AL.created_at, op)(dtv))
            except ValueError:
                raise HTTPException(status_code=422, detail="date_from/date_to 需 ISO 格式（如 2026-10-27T00:00）")
    total = query.count()
    rows = (query.order_by(AL.created_at.desc())
            .offset((page - 1) * page_size).limit(page_size).all())
    items = [{
        "id": a.id,
        "created_at": a.created_at.isoformat() if a.created_at else None,
        "user_id": a.user_id,
        "username": uname or (a.target_key if a.user_id is None else "?"),
        "action": a.action,
        "target_type": a.target_type,
        "target_id": a.target_id,
        "target_key": a.target_key,
        "details": (a.details or "")[:200],
        "ip_address": a.ip_address,
    } for a, uname in rows]
    return ApiResponse(data={"total": total, "items": items})


# ============== 删除（软删+可选 purge，预置 admin 专属；2026-10-30）==============

@router.delete("/tasks/{task_db_id}", response_model=ApiResponse)
async def delete_compile_task(
    task_db_id: int,
    request: Request,
    purge: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_preset_admin),
):
    """软删编译任务（连带 R 系合成记录）；purge=再清磁盘产物与编译容器。
    DB 行恒保留（外键零破坏+历史统计）；submitted/compiling 拒绝（在途闸门）。"""
    from app.services.softdelete import task_guard, soft_delete_task
    from app.models import CompileTask
    task = db.query(CompileTask).filter(CompileTask.id == task_db_id).first()
    deny = task_guard(task)
    if deny:
        raise HTTPException(status_code=404 if task is None or task.deleted_at else 400, detail=deny)
    linked = soft_delete_task(db, task)          # 恒为 CompileTask（R 系）
    purged = []
    if purge:
        import asyncio as _aio
        purged = await _aio.to_thread(_purge_task_artifacts, [task] + linked)
    log_audit(db, user_id=current_user.user_id, action="task_deleted", target_type="compile_task",
              target_id=task.id, target_key=task.task_id, request=request,
              details=f"purge={purge}, cascade_R={len(linked)}, purged={purged}")
    db.commit()
    return ApiResponse(data={"task_id": task.task_id, "cascade_r": [t.task_id for t in linked],
                             "purged": purged})


@router.delete("/tickets/{ticket_id}", response_model=ApiResponse)
async def delete_ticket(
    ticket_id: int,
    request: Request,
    purge: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_preset_admin),
):
    """软删工单；级联软删其任务+R 系（工单离开任务无意义，反向不成立）。
    processing 拒绝（agent 正在干活）。purge=清产物目录+工单 agent 容器。"""
    from app.services.softdelete import ticket_guard, soft_delete_ticket
    from app.models import Ticket
    ticket = db.query(Ticket).filter(Ticket.ticket_id == ticket_id).first()
    deny = ticket_guard(ticket)
    if deny:
        raise HTTPException(status_code=404 if ticket is None or ticket.deleted_at else 400, detail=deny)
    linked_tasks = soft_delete_ticket(db, ticket)
    purged = []
    if purge:
        # 11-02 工单删除 purge 500 教训（symmetric 级联曾把 Ticket 混进此清单）：
        # isinstance 过滤=调用侧保险，helper 内 assert=类型不变式，双道防再犯
        main_task = db.query(CompileTask).filter(CompileTask.id == ticket.task_id).first()
        purge_set = ([main_task] if main_task is not None else []) + \
            [t for t in linked_tasks if isinstance(t, CompileTask)]
        import asyncio as _aio
        purged = await _aio.to_thread(_purge_task_artifacts, purge_set, ticket_id=ticket_id)
    log_audit(db, user_id=current_user.user_id, action="ticket_deleted", target_type="ticket",
              target_id=ticket.ticket_id, target_key=f"#{ticket_id}", request=request,
              details=f"purge={purge}, cascade_tasks={len(linked_tasks) + 1}, purged={purged}")
    db.commit()
    return ApiResponse(data={"ticket_id": ticket_id, "cascade_tasks": len(linked_tasks) + 1,
                             "purged": purged})


def _purge_task_artifacts(tasks, ticket_id: int = None) -> list:
    """磁盘产物目录 + 容器清理（只碰 Exited/构建期 label；DB 行恒留）。
    task_id 已过 ^T- 形态（库内生成），rmtree 路径恒在 artifacts_root 下。"""
    import shutil, subprocess
    from app.config import artifacts_dir
    from app.models import CompileTask as _CT
    assert all(isinstance(t, _CT) for t in tasks), "purge 清单必须全为 CompileTask"
    root = artifacts_dir()
    purged = []
    for t in tasks:
        d = root / t.task_id
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
            purged.append(f"dir:{t.task_id}")
        # 上传源码包随任务一起走（11-04 补：sources/<task_id>.* 此前是清理漏网物）
        if t.source_path:
            try:
                sp = Path(t.source_path)
                if sp.is_file() and sp.parent.name == "sources":
                    sp.unlink()
                    purged.append(f"source-pkg:{sp.name}")
            except Exception as _pe:
                logger.warning("[purge] 源码包清理跳过 %s: %s", t.task_id, _pe)
        # 编译容器（label=task_id）
        try:
            ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=task_id={t.task_id}"],
                                 capture_output=True, text=True, timeout=20).stdout.split()
            if ids:
                subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=30)
                purged.append(f"containers:{t.task_id}×{len(ids)}")
        except Exception as e:
            logger.warning("[purge] docker 清理跳过 %s: %s", t.task_id, e)
    if ticket_id is not None:
        try:
            ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=compile.ticket={ticket_id}"],
                                 capture_output=True, text=True, timeout=20).stdout.split()
            if ids:
                subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=30)
                purged.append(f"ticket_containers:#{ticket_id}×{len(ids)}")
        except Exception as e:
            logger.warning("[purge] 工单容器清理跳过 #%s: %s", ticket_id, e)
    return purged


# ============== 产物复用库（P1，11-03 总设计；账本 API，AI 不接触）==============

@router.get("/artifacts", response_model=ApiResponse)
async def list_artifacts(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str = "",
    system_id: int | None = None,
    applicable_system: int | None = None,
    kind: str = "",
    status: str = "",
    shelf: str = "",
    idle_days: int = 0,
    sort_by: str = "",
    order: str = "",
    source: str = "",
    include_deleted: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),        # 拍板6：全体登录用户可查
):
    """货架账本查询：pending/approved/存量/上传全在一页筛；软删行默认隐藏。
    source=任务号 精确筛该来源上架件；source=upload 筛全部上传件（11-06 来源聚合）。
    shelf（11-25 v3 状态筛选，语义与列表徽标一一对应）：
      in=在架·已入选 / out=在架·未入选 / ledger=仅账本（approved 无池路径）。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import shelf_sort_order
    from sqlalchemy import or_, and_
    q = db.query(ArtifactIndex)
    if not include_deleted:
        q = q.filter(ArtifactIndex.deleted_at.is_(None))
    if shelf == "in":
        q = q.filter(ArtifactIndex.status == "approved", ArtifactIndex.cache_path != "",
                     ArtifactIndex.audience == "both")
    elif shelf == "out":
        q = q.filter(ArtifactIndex.status == "approved", ArtifactIndex.cache_path != "",
                     or_(ArtifactIndex.audience != "both", ArtifactIndex.audience.is_(None)))
    elif shelf == "ledger":
        q = q.filter(ArtifactIndex.status == "approved", ArtifactIndex.cache_path == "")
    if idle_days:
        # 沉寂筛选（11-25）：上架龄 > N 天 且 三账全零（hits/views/dl 从未
        # 发生）= 候选——正是"30/60/90 天无复用无浏览无下载"。只列不删，
        # 生死归管理员（数据治理铁律）。有账但时间戳老的行也算活跃（宁漏勿错杀：
        # 机器账历史时间戳不可靠，凡被碰过一次就不催删）。
        cutoff = datetime.utcnow() - timedelta(days=idle_days)
        from sqlalchemy import func as _fc
        q = q.filter(
            ArtifactIndex.created_at < cutoff,
            _fc.coalesce(ArtifactIndex.hits, 0) == 0,
            _fc.coalesce(ArtifactIndex.views, 0) == 0,
            _fc.coalesce(ArtifactIndex.dl_count, 0) == 0,
        )
    if source == "upload":
        q = q.filter(ArtifactIndex.origin == "upload")
    elif source:
        q = q.filter(ArtifactIndex.source_task_key == source)
    if search:
        like = f"%{search.strip()}%"
        q = q.filter(or_(ArtifactIndex.name.ilike(like), ArtifactIndex.name_norm.ilike(like),
                         ArtifactIndex.source_task_key.ilike(like)))
    if system_id is not None:
        q = q.filter(ArtifactIndex.system_id == system_id)   # 编译系统（归属）筛选；修 0 falsy 漏公共池
    if applicable_system is not None:
        # 适用系统（可见性）筛选：与 build_shelf_view 同口径——
        # 本池件(无覆盖或覆盖含本系统) ∪ 公共池件(覆盖含本系统/无覆盖且glibc过) ∪ 跨池借入(覆盖含本系统)
        from app.services.artifact_lib import _visible_override, _common_passes, system_baseline
        _bl = system_baseline(db, applicable_system)
        _all = q.all()
        _keep_ids = []
        for r in _all:
            ov = _visible_override(r, applicable_system)
            if r.system_id == applicable_system:
                if ov is not False: _keep_ids.append(r.id)
            elif r.system_id == 0:
                if ov is True or (ov is None and _common_passes(r, _bl)): _keep_ids.append(r.id)
            else:
                if ov is True: _keep_ids.append(r.id)   # 跨池借入
        q = q.filter(ArtifactIndex.id.in_(_keep_ids or [-1]))
    if kind:
        q = q.filter(ArtifactIndex.kind == kind)
    if status is not None and status != "":
        q = q.filter(ArtifactIndex.status == status)
    total = q.count()
    _idle_stat = None
    if idle_days:
        # 候选体量回显（删前看省多少）：同筛选条件的 件数+体积 聚合
        from sqlalchemy import func as _fs
        _idle_stat = q.with_entities(
            _fs.count(ArtifactIndex.id),
            _fs.coalesce(_fs.sum(ArtifactIndex.size_bytes), 0)).one()
    rows = q.order_by(*shelf_sort_order(sort_by, order, ArtifactIndex,
                                        default=ArtifactIndex.id.desc())
    ).offset((page - 1) * page_size).limit(page_size).all()
    # 11-25：批量带源码仓库信息（详情"git 地址+分支"行）——仅 git 型任务；
    # 本页一次 IN 查询，不逐行 JOIN
    from app.models import CompileTask
    _tids = sorted({r.source_task_id for r in rows if r.source_task_id})
    _src = {}
    if _tids:
        for t in db.query(CompileTask).filter(CompileTask.id.in_(_tids)).all():
            if (t.source_type or "") == "git" and t.git_url:
                _src[t.id] = {"url": t.git_url, "branch": t.git_branch or ""}
    from app.services.artifact_lib import shelf_sources
    _sources = shelf_sources(db)   # 在架来源全集（不受分页影响）
    return ApiResponse(data={"total": total, "sources": _sources,
        "idle_stat": ({"count": _idle_stat[0], "bytes": int(_idle_stat[1] or 0)}
                      if _idle_stat else None),
        "items": [{
        "id": r.id, "name": r.name, "name_norm": r.name_norm, "version": r.version,
        "system_id": r.system_id, "kind": r.kind, "origin": r.origin, "status": r.status,
        "audience": r.audience or "both",   # 货架v2：管理页用途下拉用
        "visible_systems": r.visible_systems or "",   # 12-16 适用系统覆盖层（JSON 数组串，空=原行为）
        "git_src": _src.get(r.source_task_id),   # None=非git来源（upload/archive/存量）
        "source_task_key": r.source_task_key, "uploader": r.uploader, "build_env": r.build_env,
        "image": r.image, "cache_path": r.cache_path, "size_bytes": r.size_bytes,
        "hits": r.hits, "views": r.views, "dl_count": r.dl_count or 0,
        "dl_last_at": r.dl_last_at,
        "source_commit": r.source_commit,
        "glibc_requires": r.glibc_requires, "sha256": r.sha256,
        "runtime_env": r.runtime_env,
        "last_used_at": r.last_used_at, "note": r.note,
        "created_at": r.created_at, "deleted_at": r.deleted_at,
    } for r in rows]})


@router.get("/artifacts/disk", response_model=ApiResponse)
async def artifacts_disk(db: Session = Depends(get_db),
                         current_user: User = Depends(get_current_user)):
    """磁盘简报（P3：只报不删，11-03 拍板；c 方案：statvfs+账本 SUM 零遍历）。"""
    from app.services.artifact_lib import disk_report
    return ApiResponse(data=disk_report(db))


@router.post("/artifacts/upload", response_model=ApiResponse)
async def upload_artifact(
    request: Request,
    file: UploadFile,
    system_id: int = Form(0),                    # 11-05 拍板：0/不填=公共池（所有系统可用）
    name: str = Form(...),                      # 软件名（货架目录键；通用名会被规则改名）
    version: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """管理员上传（第二入库通道：人放的免 kind 白名单免人审，直接上架）。
    命名规则（总档§5）：货架靠文件名认货——原名太通用按 <名>-<版本>.<ext> 改名入库。"""
    from app.services.artifact_lib import (system_cache_dir, name_norm_of, kind_of,
                                           safe_shelf_name, regenerate_index)
    from app.config import get_cfg
    max_mb = int(get_cfg("artifact_cache.upload_max_mb", 2048))
    fn = (file.filename or "").split("/")[-1].split("\\")[-1]
    if not fn or fn in (".", "..") or ".." in fn:
        raise HTTPException(status_code=400, detail="非法文件名")
    from app.models import ArtifactIndex, TargetSystem
    norm = name_norm_of(name) or name.strip().lower()
    shelf, renamed = safe_shelf_name(name, norm, version, fn)
    knd = kind_of(shelf)
    # ── 三层闸·第一层（11-05 用户指出"SP2 产物老 Loongnix 跑不了"）：
    #    链接产物类绑构建环境（glibc 版本+新旧 ABI），**不得进公共池**——
    #    公共池只收 工具母包/源码包/mirror 类（whl/.so/.a/.node/rpm/binary 拒 422）
    if system_id == 0 and knd in ("whl", "so", "a", "node_binding", "rpm", "binary"):
        raise HTTPException(
            status_code=422,
            detail=f"{knd} 类是链接产物，绑定构建系统的 glibc/ABI，不允许进公共池——"
                   "请选目标系统按池上架；跨系统需求请上传工具母包/源码包（node/rust/cmake/上游包）")
    if system_id != 0 and not db.query(TargetSystem).filter(
            TargetSystem.system_id == system_id,
            TargetSystem.is_active == True).first():
        raise HTTPException(status_code=404, detail="目标系统不存在或已禁用")
    size = 0
    dst_dir = system_cache_dir(system_id) / norm
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / shelf
    tmp = dst.with_name(dst.name + ".uploading")
    try:
        with open(tmp, "wb") as out:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > max_mb * 1024 * 1024:
                    raise HTTPException(status_code=413,
                                        detail=f"超过上传上限 {max_mb}MB（已读 {size // 2**20}MB）")
                out.write(chunk)
        tmp.replace(dst)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    from datetime import datetime as _dt
    # ── 去重 D1·上传路（11-25）：管理员上传是有意动作，同 sha 不静默并——409 人话
    from app.services.artifact_lib import sha256_of as _sha
    from app.models import ArtifactIndex as _AI
    up_sha = _sha(dst)
    twin = db.query(_AI).filter(
        _AI.system_id == system_id, _AI.sha256 == up_sha, _AI.sha256 != "",
        _AI.deleted_at.is_(None), _AI.status.in_(("approved", "")),
        _AI.cache_path != "").first()
    if twin is not None:
        dst.unlink(missing_ok=True)
        dst.with_name(dst.name + ".meta.json").unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail=(
            f"与货架件 #{twin.id} {twin.name} 内容完全相同（指纹一致）已拦截——"
            "确需以新名字另上架？先删旧件或用「重复检测」合并后重传"))
    # ── 三层闸·第二层：运行需求机提（objdump/tar 展开实测，不信自报；判不了=空=未知放行+标注）
    from app.services.artifact_lib import extract_glibc_requires
    glibc_req = extract_glibc_requires(dst)
    scope_txt = "公共池(全系统)" if system_id == 0 else f"系统{system_id}"
    meta = {"name": norm, "version": version, "kind": knd, "origin": "upload",
            "uploader": current_user.username, "system_id": system_id,
            "glibc_requires": glibc_req,
            "uploaded_at": _dt.utcnow().isoformat(), "toolchain": {"note": note or "管理员上传"}}
    dst.with_name(dst.name + ".meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    row = ArtifactIndex(name=shelf, name_norm=norm, version=version, system_id=system_id,
                        kind=knd, origin="upload", status="approved", audience="both",
                        uploader=current_user.username,
                        build_env=json.dumps({"note": note[:200]}, ensure_ascii=False),
                        glibc_requires=glibc_req, sha256=up_sha,
                        cache_path=f"{system_id}/{norm}/{shelf}", size_bytes=size, note=note[:290])
    db.add(row)
    # 公共池变更 → 刷新所有系统 INDEX/视图缓存入口（视图每任务重建，这里刷各池 INDEX 无意义；
    # 公共池自身生成一份备查）
    regenerate_index(db, system_id)
    log_audit(db, user_id=current_user.user_id, action="artifact_uploaded",
              target_type="artifact", target_id=None, target_key=shelf, request=request,
              details=f"system={system_id},scope={scope_txt},size={size},renamed={renamed},glibc_req={glibc_req or '未知'}")
    db.commit()
    return ApiResponse(data={"id": row.id, "name": shelf, "renamed": renamed,
                             "glibc_requires": glibc_req, "scope": scope_txt,
                             "cache_path": row.cache_path},
                       message=f"已上架到{'公共池——所有系统货架可见' if system_id == 0 else '本系统货架'}（上传件免审直入）"
                               + ("；原名过通用，已按规则改名" if renamed else "")
                               + (f"；机提运行需求 glibc≥{glibc_req}" if glibc_req else ""))


@router.post("/artifacts/{artifact_db_id}/approve", response_model=ApiResponse)
async def approve_artifact(
    artifact_db_id: int, request: Request,
    audience: str = Form("both"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """晋升审批（拍板5；货架v2 三去向）：pending 件 move 进货架 + INDEX 重生成。
    audience：both=人+AI / ai=仅供复用 / human=仅供下载（默认 both=旧行为逐字不变）。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import approve_row
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id,
                                         ArtifactIndex.deleted_at.is_(None)).first()
    if not row:
        raise HTTPException(status_code=404, detail="账本行不存在")
    try:
        rel = approve_row(db, row, current_user.user_id, audience=audience)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    log_audit(db, user_id=current_user.user_id, action="artifact_promoted",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details=f"from_task={row.source_task_key},path={rel},audience={audience}")
    db.commit()
    return ApiResponse(data={"cache_path": rel, "audience": audience}, message="已晋升上架")


@router.get("/artifacts/dupes", response_model=ApiResponse)
async def artifact_dupes(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """重复检测（货架卫生 D2，11-25）：同系统 ∧ 同 sha256 ∧ 未删 分组。
    只报告不动手——合并归管理员（数据治理铁律）。sha 空/仅指纹历史行不参与。
    keeper 建议规则（确定性）：文件在盘 > hits 高 > created 早。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import cache_root
    from sqlalchemy import func
    dup_keys = db.query(ArtifactIndex.system_id, ArtifactIndex.sha256).filter(
        ArtifactIndex.deleted_at.is_(None), ArtifactIndex.sha256 != "",
        ArtifactIndex.sha256.isnot(None)
    ).group_by(ArtifactIndex.system_id, ArtifactIndex.sha256
     ).having(func.count(ArtifactIndex.id) > 1).all()
    groups = []
    root = cache_root()
    for sid, sha in dup_keys:
        rows = db.query(ArtifactIndex).filter(
            ArtifactIndex.system_id == sid, ArtifactIndex.sha256 == sha,
            ArtifactIndex.deleted_at.is_(None)
        ).order_by(ArtifactIndex.created_at.asc()).all()
        def _ondisk(r):
            return bool(r.cache_path) and (root / r.cache_path).is_file()
        keeper = sorted(rows, key=lambda r: (not _ondisk(r), -(r.hits or 0), r.created_at))[0]
        groups.append({
            "system_id": sid, "sha256": sha[:16],
            "keep_suggest": keeper.id,
            "items": [{"id": r.id, "name": r.name, "name_norm": r.name_norm,
                       "status": r.status, "origin": r.origin, "hits": r.hits,
                       "dl_count": r.dl_count or 0, "size_bytes": r.size_bytes,
                       "on_disk": _ondisk(r), "source_task_key": r.source_task_key,
                       "created_at": r.created_at} for r in rows],
        })
    return ApiResponse(data={"groups": groups})


@router.post("/artifacts/dedupe", response_model=ApiResponse)
async def artifact_dedupe(
    body: ArtifactDedupeRequest, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """重复合并（D2）：keep 保留，其余行账并入 + 文件物删 + 软删墓碑。
    幂等（重复跑只剩 keep）；账（hits/views/dl）一条不丢随槽迁移。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import cache_root, _rm_pair
    from app.services.audit import log_audit
    keep = db.query(ArtifactIndex).filter(ArtifactIndex.id == body.keep_id,
                                          ArtifactIndex.deleted_at.is_(None)).first()
    if keep is None:
        raise HTTPException(status_code=404, detail="保留件不存在")
    merged, freed = [], 0
    others = db.query(ArtifactIndex).filter(
        ArtifactIndex.system_id == keep.system_id,
        ArtifactIndex.sha256 == keep.sha256,
        ArtifactIndex.sha256 != "",
        ArtifactIndex.deleted_at.is_(None),
        ArtifactIndex.id != keep.id,
    ).all()
    root = cache_root()
    for r in others:
        if r.cache_path:
            f = root / r.cache_path
            gone = _rm_pair(f)
            freed += r.size_bytes or 0
            if not f.exists():
                r.cache_path = ""
            r.note = ((r.note or "") + f" [dedup-merged→#{keep.id};文件已删:{','.join(gone) or '无'}]").strip()[:300]
        else:
            r.note = ((r.note or "") + f" [dedup-merged→#{keep.id}]").strip()[:300]
        keep.hits = (keep.hits or 0) + (r.hits or 0)
        keep.views = (keep.views or 0) + (r.views or 0)
        keep.dl_count = (keep.dl_count or 0) + (r.dl_count or 0)
        r.deleted_at = datetime.utcnow()
        merged.append(r.id)
    if not merged:
        return ApiResponse(data={"merged": []}, message="该组无重复（可能已合并过）")
    from app.services.artifact_lib import regenerate_index
    regenerate_index(db, keep.system_id)
    log_audit(db, user_id=current_user.user_id, action="artifact_deduped",
              target_type="artifact", target_id=keep.id, target_key=keep.name, request=request,
              details=f"keep=#{keep.id},merged={merged},freed={freed}")
    db.commit()
    return ApiResponse(data={"merged": merged, "freed_bytes": freed},
                       message=f"已合并 {len(merged)} 件到 #{keep.id}")


@router.post("/artifacts/{artifact_db_id}/audience", response_model=ApiResponse)
async def set_artifact_audience(
    artifact_db_id: int, request: Request,
    audience: str = Form(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """货架 v3 核心开关：在架件进/出 AI 复用库，即时生效（INDEX 重建+
    硬链接视图每任务重建天然跟上），审计留痕。
    v3 语义：both=在货架+在AI库 / human=只在货架（默认，编译自动上架即此态）；
    旧值 ai（仅供复用）自 v3 起不再由 UI 产生，传入时按 both 处理（兼容）。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import regenerate_index
    if audience == "ai":
        audience = "both"   # v3 兼容：旧"仅供复用"并入"在AI库"
    if audience not in ("both", "human"):
        raise HTTPException(status_code=400, detail="用途仅 both(进AI库)/human(移出) 二选一")
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id,
                                         ArtifactIndex.deleted_at.is_(None)).first()
    if not row:
        raise HTTPException(status_code=404, detail="账本行不存在")
    old = row.audience or "both"
    row.audience = audience
    regenerate_index(db, row.system_id)   # 池 INDEX 即时重生成（AI 侧立竿见影）
    log_audit(db, user_id=current_user.user_id, action="artifact_audience_changed",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details=f"{old}→{audience}")
    db.commit()
    return ApiResponse(message="用途已更新")


@router.post("/artifacts/{artifact_db_id}/visible-systems", response_model=ApiResponse)
async def set_artifact_visible_systems(
    artifact_db_id: int, request: Request,
    visible_systems: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """12-16 适用系统覆盖层：在架件显式勾选可见系统（跨池借用），即时生效。
    空串/空数组=清除覆盖恢复原分池/配给行为；显式列表=最高优先（压过 glibc/格式闸）。
    视图每任务重建天然跟上；池 INDEX 即时重生成。审计留痕（改前→改后）。"""
    from app.models import ArtifactIndex, TargetSystem
    from app.services.artifact_lib import regenerate_index
    raw = (visible_systems or "").strip()
    ids: list = []
    if raw:
        try:
            ids = json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="visible_systems 须为 JSON 数组")
        if not isinstance(ids, list) or not all(isinstance(x, int) for x in ids):
            raise HTTPException(status_code=400, detail="visible_systems 须为整数系统 ID 数组")
        valid = {s.system_id for s in db.query(TargetSystem.system_id).all()}
        bad = [x for x in ids if x not in valid]
        if bad:
            raise HTTPException(status_code=400, detail=f"系统 ID 不存在: {bad}")
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id,
                                         ArtifactIndex.deleted_at.is_(None)).first()
    if not row:
        raise HTTPException(status_code=404, detail="账本行不存在")
    old = row.visible_systems or ""
    row.visible_systems = json.dumps(sorted(set(ids))) if ids else ""
    # 刷新所有受影响池 INDEX：归属池 + 旧覆盖池 + 新覆盖池（借入目标池即时反映）
    _pools = {row.system_id}
    for _raw in (old, row.visible_systems):
        try:
            _pools.update(x for x in json.loads(_raw) if isinstance(x, int))
        except (ValueError, TypeError):
            pass
    for _p in _pools:
        regenerate_index(db, _p)
    log_audit(db, user_id=current_user.user_id, action="artifact_visible_systems_changed",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details=f"{old or '(原行为)'}→{row.visible_systems or '(原行为)'}")
    db.commit()
    return ApiResponse(message="适用系统已更新")


@router.post("/artifacts/{artifact_db_id}/reject", response_model=ApiResponse)
async def reject_artifact(
    artifact_db_id: int, request: Request, reason: str = Form("驳回"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """晋升驳回：理由留痕（同经验审批口径）；文件随 promote_pending 生命周期走。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import reject_row
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id,
                                         ArtifactIndex.deleted_at.is_(None)).first()
    if not row:
        raise HTTPException(status_code=404, detail="账本行不存在")
    try:
        removed = reject_row(db, row, reason)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    log_audit(db, user_id=current_user.user_id, action="artifact_rejected",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details=f"reason={reason[:120]},from_task={row.source_task_key},removed={removed}")
    db.commit()
    return ApiResponse(data={"removed": removed}, message="已驳回（待晋升文件已清理，不可恢复）")


@router.delete("/artifacts/{artifact_db_id}", response_model=ApiResponse)
async def delete_artifact(
    artifact_db_id: int, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),          # 11-06 简化拍板①：管理员即可
):
    """下架（简化语义=终局）：删货架文件+meta，账本打 withdrawn 墓碑（不可恢复，
    反悔走重新上传/重编；restore/ledger 为应急后门不在 UI 挂）。pending 件请走驳回。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import withdraw_row
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id,
                                         ArtifactIndex.deleted_at.is_(None)).first()
    if not row:
        raise HTTPException(status_code=404, detail="账本行不存在")
    if row.status == "pending":
        raise HTTPException(status_code=400, detail="待晋升件请用『驳回』")
    try:
        removed = withdraw_row(db, row)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    log_audit(db, user_id=current_user.user_id, action="artifact_deleted",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details=f"withdrawn,removed={removed},sha={(row.sha256 or '')[:12]}")
    db.commit()
    return ApiResponse(data={"removed": removed},
                       message="已下架（货架文件已删除，不可恢复）")


@router.post("/artifacts/batch-approve", response_model=ApiResponse)
async def batch_approve_artifacts(
    body: ArtifactBatchRequest, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """批量审批上架。**逐件独立事务**：一件脏（文件不在盘/指纹不符/非 pending）
    只失败自己、已成功不回滚——历史回填行常夹账实差，大事务会逼管理员退回逐件点。
    审计双落：逐件 artifact_promoted（口径同单件）+ 一条 artifact_batch 总账。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import approve_row
    _aud = body.audience if body.audience in ("both", "ai", "human") else "both"
    ok, failed = [], []
    for i in body.ids[:100]:
        row = db.query(ArtifactIndex).filter(ArtifactIndex.id == i,
                                             ArtifactIndex.deleted_at.is_(None)).first()
        if not row:
            failed.append({"id": i, "name": "", "why": "账本行不存在或已删除"})
            continue
        try:
            rel = approve_row(db, row, current_user.user_id, audience=_aud)
            log_audit(db, user_id=current_user.user_id, action="artifact_promoted",
                      target_type="artifact", target_id=row.id, target_key=row.name,
                      request=request, details=f"batch,from_task={row.source_task_key},path={rel},audience={_aud}")
            db.commit()
            ok.append({"id": row.id, "name": row.name})
        except (FileNotFoundError, ValueError) as e:
            db.rollback()
            failed.append({"id": row.id, "name": row.name, "why": str(e)[:120]})
    log_audit(db, user_id=current_user.user_id, action="artifact_batch",
              target_type="artifact", target_id=None, target_key=f"approve x{len(body.ids)}",
              request=request, details=f"ok={len(ok)},failed={[f['id'] for f in failed]}")
    db.commit()
    return ApiResponse(data={"ok": ok, "failed": failed},
                       message=f"通过 {len(ok)} 件" + (f"；失败 {len(failed)} 件" if failed else ""))


@router.post("/artifacts/batch-reject", response_model=ApiResponse)
async def batch_reject_artifacts(
    body: ArtifactBatchRequest, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """批量驳回：统一理由逐件留痕（reject_row 自带非 pending 拒——转 failed 不炸批）。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import reject_row
    ok, failed = [], []
    for i in body.ids[:100]:
        row = db.query(ArtifactIndex).filter(ArtifactIndex.id == i,
                                             ArtifactIndex.deleted_at.is_(None)).first()
        if not row:
            failed.append({"id": i, "name": "", "why": "账本行不存在或已删除"})
            continue
        try:
            removed = reject_row(db, row, body.reason)
            log_audit(db, user_id=current_user.user_id, action="artifact_rejected",
                      target_type="artifact", target_id=row.id, target_key=row.name,
                      request=request, details=f"batch,reason={body.reason[:120]},from_task={row.source_task_key},removed={removed}")
            db.commit()
            ok.append({"id": row.id, "name": row.name})
        except ValueError as e:
            db.rollback()
            failed.append({"id": row.id, "name": row.name, "why": str(e)[:120]})
    log_audit(db, user_id=current_user.user_id, action="artifact_batch",
              target_type="artifact", target_id=None, target_key=f"reject x{len(body.ids)}",
              request=request, details=f"ok={len(ok)},failed={[f['id'] for f in failed]}")
    db.commit()
    return ApiResponse(data={"ok": ok, "failed": failed},
                       message=f"驳回 {len(ok)} 件" + (f"；失败 {len(failed)} 件" if failed else ""))


@router.post("/artifacts/batch-delete", response_model=ApiResponse)
async def batch_delete_artifacts(
    body: ArtifactBatchRequest, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),          # 与单件同闸（简化拍板①）
):
    """批量下架（简化=终局语义逐件化）：删货+withdrawn 墓碑；pending 混入=该件 failed
    提示走驳回，不拖全批。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import withdraw_row
    ok, failed = [], []
    for i in body.ids[:100]:
        row = db.query(ArtifactIndex).filter(ArtifactIndex.id == i,
                                             ArtifactIndex.deleted_at.is_(None)).first()
        if not row:
            failed.append({"id": i, "name": "", "why": "账本行不存在或已删除"})
            continue
        if row.status == "pending":
            db.rollback()
            failed.append({"id": i, "name": row.name, "why": "待晋升件请用批量驳回"})
            continue
        try:
            removed = withdraw_row(db, row)
            log_audit(db, user_id=current_user.user_id, action="artifact_deleted",
                      target_type="artifact", target_id=row.id, target_key=row.name,
                      request=request, details=f"batch,withdrawn,removed={removed}")
            db.commit()
            ok.append({"id": row.id, "name": row.name, "removed": len(removed)})
        except ValueError as e:
            db.rollback()
            failed.append({"id": row.id, "name": row.name, "why": str(e)[:120]})
    log_audit(db, user_id=current_user.user_id, action="artifact_batch",
              target_type="artifact", target_id=None, target_key=f"delete x{len(body.ids)}",
              request=request, details=f"ok={len(ok)},failed={[f['id'] for f in failed]}")
    db.commit()
    return ApiResponse(data={"ok": ok, "failed": failed},
                       message=f"下架 {len(ok)} 件（文件已删）" + (f"；失败 {len(failed)} 件" if failed else ""))


def _purge_row_gate(db, row):
    """销账资格判定（单条/批量共用）。合格返回 None，不合格返回人话原因。
    拍板链（11-06 完整版）：账本行的物理删除=管理员最后一层橡皮擦——
    ① 必须已下架（软删）② 货架文件必须已不在盘（有货先走下架purge）
    ③ 销账前整行快照进审计 details（账可考不可复活）。自动机制永不触达本函数。"""
    from app.services.artifact_lib import cache_root
    if row.deleted_at is None:
        return "未下架的行不可销账（先下架或驳回）"
    if row.cache_path and (cache_root() / row.cache_path).is_file():
        return "货架文件仍在盘——请先『下架+连货清除』再销账"
    return None


def _purge_snapshot(row) -> str:
    """整行关键字段快照（审计里留底，行删后对账可考）。"""
    keys = ("id", "name", "name_norm", "version", "system_id", "kind", "origin", "status",
            "source_task_key", "uploader", "cache_path", "size_bytes", "hits", "views",
            "source_commit", "glibc_requires", "sha256", "note")
    return json.dumps({k: str(getattr(row, k, "")) for k in keys}, ensure_ascii=False)


@router.delete("/artifacts/{artifact_db_id}/ledger", response_model=ApiResponse)
async def purge_artifact_ledger(
    artifact_db_id: int, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_preset_admin),
):
    """销账（完整版第三层，11-06 拍板）：物理删除 artifact_index 行本身。
    资格=已下架∧货不在盘；整行快照入审计后行即蒸发——账可考不可复活。
    层级语义：下架(可逆) → 下架+清货(货不可逆/账在) → 销账(账不可逆/快照在)。"""
    from app.models import ArtifactIndex
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="账本行不存在")
    why = _purge_row_gate(db, row)
    if why:
        raise HTTPException(status_code=400, detail=why)
    log_audit(db, user_id=current_user.user_id, action="artifact_ledger_purged",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details="销账快照:" + _purge_snapshot(row))
    db.delete(row)
    db.commit()
    return ApiResponse(message=f"已销账：{row.name}（快照见审计）")


@router.post("/artifacts/{artifact_db_id}/restore", response_model=ApiResponse)
async def restore_artifact(
    artifact_db_id: int, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_preset_admin),   # 与下架同闸（生死对偶）
):
    """恢复上架（11-06：下架=软删，文件仍在盘——清戳即满血，hits/views 历史账随行走）。
    仅对软删行；货架件须文件仍在盘（purge 过的行没有可恢复的货，拒——重传/重编正路）。"""
    from app.models import ArtifactIndex
    from app.services.artifact_lib import cache_root, regenerate_index
    row = db.query(ArtifactIndex).filter(ArtifactIndex.id == artifact_db_id,
                                         ArtifactIndex.deleted_at.is_not(None)).first()
    if not row:
        raise HTTPException(status_code=404, detail="无此行或该行未下架")
    if row.cache_path and not (cache_root() / row.cache_path).is_file():
        raise HTTPException(status_code=400, detail="货架文件不在盘（已 purge），无法恢复；请重新上传或重编")
    row.deleted_at = None
    if row.cache_path:
        regenerate_index(db, row.system_id)   # 在架投影即时回归（含同名 norm 路径）
    log_audit(db, user_id=current_user.user_id, action="artifact_restored",
              target_type="artifact", target_id=row.id, target_key=row.name, request=request,
              details=f"sys={row.system_id},status={row.status or '存量'},cache_path={row.cache_path or '-'}")
    db.commit()
    return ApiResponse(message=f"已恢复：{row.name}")


@router.post("/artifacts/batch-purge-ledger", response_model=ApiResponse)
async def batch_purge_ledger(
    body: ArtifactBatchRequest, request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_preset_admin),
):
    """批量销账：逐件资格判定（未下架/货在盘=failed 不拖批），快照审计×N + 一条总账。"""
    from app.models import ArtifactIndex
    ok, failed = [], []
    for i in body.ids[:100]:
        row = db.query(ArtifactIndex).filter(ArtifactIndex.id == i).first()
        if not row:
            failed.append({"id": i, "name": "", "why": "行不存在（或已销）"})
            continue
        why = _purge_row_gate(db, row)
        if why:
            db.rollback()
            failed.append({"id": i, "name": row.name, "why": why})
            continue
        log_audit(db, user_id=current_user.user_id, action="artifact_ledger_purged",
                  target_type="artifact", target_id=row.id, target_key=row.name,
                  request=request, details="销账快照:" + _purge_snapshot(row))
        db.delete(row)
        db.commit()
        ok.append({"id": i, "name": row.name})
    log_audit(db, user_id=current_user.user_id, action="artifact_batch",
              target_type="artifact", target_id=None, target_key=f"purge-ledger x{len(body.ids)}",
              request=request, details=f"ok={len(ok)},failed={[f['id'] for f in failed]}")
    db.commit()
    return ApiResponse(data={"ok": ok, "failed": failed},
                       message=f"销账 {len(ok)} 行" + (f"；不合格 {len(failed)} 行" if failed else ""))


@router.post("/artifacts/reindex", response_model=ApiResponse)
async def reindex_artifacts(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    """存量回填+漂移对账（幂等；missing 只标注不动手——拍板4精神）。"""
    from app.services.artifact_lib import reindex
    stats = reindex(db)
    log_audit(db, user_id=current_user.user_id, action="artifact_reindexed",
              target_type="artifact", target_id=None, target_key="all", request=request,
              details=str(stats))
    db.commit()
    return ApiResponse(data=stats)
