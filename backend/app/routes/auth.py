"""
认证路由：注册、登录、获取当前用户、修改密码
"""
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from datetime import datetime, timedelta
import os
import jwt
import bcrypt

from app.models import get_db, User
from app.schemas import UserCreate, ApiResponse, TokenResponse, UserOut, PasswordChange, RegisterRequest
from app.config import get_settings
from app.dependencies import get_current_user
from app.services.audit import log_audit

router = APIRouter(prefix="/auth", tags=["认证"])

settings = get_settings()


def _disclaimer_version() -> str:
    """免责声明版本 = 正文文件内容 sha256 前 8 位（改版即变版本，
    签字与条款严格对应）。正文沿用现部署文件 frontend/public/disclaimer.txt。"""
    import hashlib
    from pathlib import Path
    from app.config import BASE_DIR
    p = Path(BASE_DIR).parent / "frontend" / "public" / "disclaimer.txt"
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()[:8]
    except OSError:
        return "unknown"


@router.get("/register-config", response_model=ApiResponse)
async def register_config():
    """注册页前置数据（免鉴权）：是否开放 + 免责正文 + 版本号"""
    from app.config import get_cfg as _gcfg
    from pathlib import Path
    _allow = bool(_gcfg("auth.allow_self_register", False, env_alias="ALLOW_SELF_REGISTER"))
    text = ""
    if _allow:
        from app.config import BASE_DIR
        p = Path(BASE_DIR).parent / "frontend" / "public" / "disclaimer.txt"
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            text = "（免责声明正文缺失，请联系管理员）"
    return ApiResponse(data={"open": _allow, "disclaimer_version": _disclaimer_version(),
                             "disclaimer_text": text})


@router.post("/register", response_model=ApiResponse)
async def register(user_data: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    """自助注册（12-01 审批流）：免责声明签字 → pending 账号（不可登录）→
    admin 审批通过才激活。默认关闭（ALLOW_SELF_REGISTER=1 才开放）。"""
    from app.config import get_cfg as _gcfg
    import json as _json
    _allow = _gcfg("auth.allow_self_register", False, env_alias="ALLOW_SELF_REGISTER")
    if not _allow:  # env=1/true 或 yaml true 才开放
        raise HTTPException(status_code=403, detail="暂不开放自助注册，请联系管理员创建账号")
    cur_ver = _disclaimer_version()
    if user_data.disclaimer_version != cur_ver:
        # 展示与提交之间条款被改版：拒收旧签字，前端重新展示
        raise HTTPException(status_code=428, detail="免责声明已更新，请重新阅读并确认")
    if db.query(User).filter(User.username == user_data.username,
                             User.reg_status != "rejected",
                             User.deleted_at.is_(None)).first():
        raise HTTPException(status_code=400, detail="用户名已被注册")
    if db.query(User).filter(User.email == user_data.email,
                             User.deleted_at.is_(None),
                             User.reg_status != "rejected").first():
        raise HTTPException(status_code=400, detail="该邮箱已注册")

    password_hash = bcrypt.hashpw(
        user_data.password.encode(),
        bcrypt.gensalt(rounds=12)
    ).decode()
    ip = (request.client.host if request.client else "")
    old_rejected = db.query(User).filter(User.username == user_data.username,
                                         User.reg_status == "rejected",
                                         User.deleted_at.is_(None)).first()
    if old_rejected:
        # 防接管（12-03 收口）：复用旧行=覆写密码/资料，须证明"还是同一个人"
        # ——同邮箱 或 同注册 IP 任一满足；否则拒（陌生人猜中用户名不能接管档案）
        try:
            _om = _json.loads(old_rejected.reg_meta or "{}")
        except ValueError:
            _om = {}
        if old_rejected.email != user_data.email and _om.get("ip") != ip:
            raise HTTPException(status_code=400,
                                detail="该用户名为被驳回的申请，请使用原注册邮箱重新提交")
        # 驳回后自助改资料重新提交（拍板点B）：行复用，pending 重排队
        old_rejected.password_hash = password_hash
        old_rejected.email = user_data.email
        old_rejected.real_name = user_data.real_name
        old_rejected.department = user_data.department
        old_rejected.reg_status = "pending"
        old_rejected.is_active = False
        try:
            _m = _json.loads(old_rejected.reg_meta or "{}")
        except ValueError:
            _m = {}
        _m.pop("reject_reason", None)
        _m.update({"disclaimer_version": cur_ver,
                   "accepted_at": datetime.utcnow().isoformat() + "Z", "ip": ip,
                   "resubmit_count": int(_m.get("resubmit_count", 0)) + 1})
        old_rejected.reg_meta = _json.dumps(_m, ensure_ascii=False)
        log_audit(db, user_id=old_rejected.user_id, action="disclaimer_accepted",
                  target_type="user", target_key=user_data.username,
                  details=f"version={cur_ver} ip={ip} resubmit=1", request=request)
        log_audit(db, user_id=old_rejected.user_id, action="user_register_submit",
                  target_type="user", target_key=user_data.username,
                  details=f"email={user_data.email} dept={user_data.department} "
                          f"name={user_data.real_name} resubmit_count={_m['resubmit_count']}",
                  request=request)
        db.commit()
        return ApiResponse(message="申请已重新提交，等待管理员审批",
                           data={"reg_status": "pending"})
    user = User(
        username=user_data.username,
        password_hash=password_hash,
        role="user",
        is_active=False,                    # 审批通过才激活（login 双重闸门）
        email=user_data.email,
        real_name=user_data.real_name,
        department=user_data.department,
        reg_status="pending",
        reg_meta=_json.dumps({"disclaimer_version": cur_ver,
                              "accepted_at": datetime.utcnow().isoformat() + "Z",
                              "ip": ip}, ensure_ascii=False),
    )
    db.add(user)
    try:
        db.flush()   # 拿 user_id
    except IntegrityError:
        # 兜底（12-03 收口）：预检与索引间竞态/漏网冲突 → 人话 400；
        # 不冒 500（traceback 会把 bcrypt 哈希打进 backend.log）
        db.rollback()
        raise HTTPException(status_code=400, detail="注册信息冲突（邮箱或用户名已被占用），请修改后重试")
    log_audit(db, user_id=user.user_id, action="disclaimer_accepted", target_type="user",
              target_key=user_data.username,
              details=f"version={cur_ver} ip={ip}", request=request)
    log_audit(db, user_id=user.user_id, action="user_register_submit", target_type="user",
              target_key=user_data.username,
              details=f"email={user_data.email} dept={user_data.department} "
                      f"name={user_data.real_name}", request=request)
    db.commit()
    return ApiResponse(message="注册申请已提交，等待管理员审批",
                       data={"reg_status": "pending"})


@router.post("/login", response_model=dict)
async def login(form_data: OAuth2PasswordRequestForm = Depends(), request: Request = None, db: Session = Depends(get_db)):
    """用户登录，返回JWT token"""
    user = db.query(User).filter(User.username == form_data.username).first()
    if not user:
        # T10：登录失败特录，user_id=NULL（账号可能不存在）；尝试名入 details
        log_audit(db, action="login_failed", target_type="auth",
                  target_key=form_data.username, details="reason=user_not_found", request=request)
        db.commit()
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    if user.deleted_at is not None or not user.password_hash:
        # 软删用户或被恢复但未重置密码的占位账号
        log_audit(db, user_id=user.user_id, action="login_failed", target_type="auth",
                  target_key=user.username, details="reason=deleted_or_unactivated", request=request)
        db.commit()
        raise HTTPException(status_code=403, detail="账号已注销或未激活，请联系管理员")

    # 注册审批闸门（12-01）：pending/rejected 进不了系统（存量恒 approved 零扰动）
    _rs = getattr(user, "reg_status", None) or "approved"
    if _rs != "approved":
        _reason = "reason=reg_pending" if _rs == "pending" else "reason=reg_rejected"
        log_audit(db, user_id=user.user_id, action="login_failed", target_type="auth",
                  target_key=user.username, details=_reason, request=request)
        db.commit()
        if _rs == "pending":
            raise HTTPException(status_code=403, detail="注册申请正在管理员审批中")
        _rr = ""
        try:
            import json as _json
            _rr = (_json.loads(user.reg_meta or "{}") or {}).get("reject_reason", "")
        except ValueError:
            pass
        raise HTTPException(status_code=403,
                            detail=("申请已被驳回" + (f"：{_rr}" if _rr else "")
                                    + "，可修改资料重新提交"))

    if not bcrypt.checkpw(form_data.password.encode(), user.password_hash.encode()):
        log_audit(db, user_id=user.user_id, action="login_failed", target_type="auth",
                  target_key=user.username, details="reason=wrong_password", request=request)
        db.commit()
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    
    if not user.is_active:
        log_audit(db, user_id=user.user_id, action="login_failed", target_type="auth",
                  target_key=user.username, details="reason=disabled", request=request)
        db.commit()
        raise HTTPException(status_code=403, detail="账号已被禁用")
    
    user.last_active = datetime.utcnow()
    log_audit(db, user_id=user.user_id, action="login_success", target_type="auth",
              target_key=user.username, request=request)
    db.commit()
    
    expire = datetime.utcnow() + timedelta(minutes=settings.access_token_expire_minutes)
    payload = {
        "sub": str(user.user_id),
        "username": user.username,
        "role": user.role,
        "exp": expire
    }
    token = jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)
    
    return {
        "code": 200,
        "message": "success",
        "data": {
            "access_token": token,
            "token_type": "bearer",
            "expires_in": settings.access_token_expire_minutes * 60
        },
        "user": UserOut.model_validate(user).model_dump()
    }


@router.get("/me", response_model=ApiResponse)
async def get_me(current_user: User = Depends(get_current_user)):
    """获取当前用户信息"""
    return ApiResponse(data=UserOut.model_validate(current_user).model_dump())


@router.post("/change-password", response_model=ApiResponse)
async def change_password(
    body: PasswordChange,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """修改密码（C-1：口令走 JSON body，不再进 URL query——query 会被
    access log/代理日志/浏览器历史留痕）"""
    if not bcrypt.checkpw(body.old_password.encode(), current_user.password_hash.encode()):
        log_audit(db, user_id=current_user.user_id, action="password_changed", target_type="user",
                  target_key=current_user.username, details="result=wrong_old_password", request=request)
        db.commit()
        raise HTTPException(status_code=400, detail="原密码错误")
    
    current_user.password_hash = bcrypt.hashpw(
        body.new_password.encode(),
        bcrypt.gensalt(rounds=12)
    ).decode()
    log_audit(db, user_id=current_user.user_id, action="password_changed", target_type="user",
              target_key=current_user.username, details="result=success", request=request)
    db.commit()
    
    return ApiResponse(message="密码修改成功")
