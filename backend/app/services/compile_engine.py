"""编译引擎 - 实现 6 阶段流水线（阶段 1-4/6 硬编码，阶段 5 DeepAgent）

入口：run_task(task_id: str, on_log: Callable | None = None)

数据流：
  worker dequeue task_id
    → run_task 读 CompileTask (status=submitted → compiling)
    → stage1-6 跑完整流程
    → 每步写 log_output / status 到 DB（通过回调）
    → final status success / failed

依赖：
  app.services.docker_backend   容器协议实现
  app.services.skill_loader     skill 自动发现
  app.models.CompileTask        ORM
"""
from __future__ import annotations

import os
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from typing_extensions import TypedDict

from sqlalchemy.orm import Session

from app.config import get_cfg, get_settings
from app.models import CompileTask, TaskStatus, SessionLocal
from app.services.docker_backend import DockerBackend, get_docker_client
from app.services.skill_loader import get_skills_paths, SKILLS_DIR_HOST, SKILLS_DIR_CONTAINER, ensure_skill_view


# ==================== AI / Engine 配置 ====================
# C-3（2026-10-26）：三件套单源归 config.py（此前本文件与 experience_generator 各
# 一份拷贝、带同一个 agnes 死默认，已删）；消费点函数名保持本地别名零改动
from app.config import ai_model as _ai_model, ai_api_key as _ai_api_key, ai_base_url as _ai_base_url
from app.services.llm_client import LlmThrottledError

def _max_retries() -> int:
    return int(get_cfg("compile.max_retries", 4, env_alias="MAX_RETRIES"))

# Q2 步3：解析逻辑归一 config.artifacts_dir()（本函数保留为别名，39 处引用零改动）
from app.config import artifacts_dir as _artifacts_dir


# ==================== 状态定义 ====================
class TaskState(TypedDict, total=False):
    task_id: str
    task_db_id: int      # 11-23 用量账外键（compile_tasks.id）
    _chunk_count_live: int   # 11-24 W2：stage5 每 chunk 刷新，看门狗 stall 基线
    _chunk_seen_ts: float    # 11-24 W2：最后一个 chunk 到达时刻
    status: str
    software_name: str
    executor_id: int     # 11-26 多执行机：派单归属（stage3 选机写入）
    docker_host: str     # ""=本机 socket（存量单执行机行为逐字不变）
    source_type: str
    git_url: str
    git_branch: str
    commit_hash: str
    system_id: str
    system_name: str
    pkg_format: str  # 11-17 交付矩阵：stage2 从 TargetSystem.pkg_format 读入（rpm/deb/空）
    # stage2 从 DB TargetSystem.base_image 读取的完整镜像名（含 tag）
    docker_image: str
    container_id: str
    work_dir: str
    container_work_dir: str
    host_log_path: str  # 宿主机 build.log 路径（兜底双写用）
    _matched_skills: list  # Skill 命中收口：agent 实际读取过的 SKILL.md 名（有序去重）
    _ssh_retried: bool     # 12-16 半开隧道：stage3 ssh 通道异常重建重试过一次（防递归）
    build_logs: list
    current_attempt: int
    last_error: str
    artifacts: list
    output_dir: str
    log_output: str


# ==================== 日志回调 ====================
LogCallback = Callable[[str, str], None]  # (level, message)

# 周期性持久化阈值：每写入 N 行日志就 commit 一次到 DB
# 教训 9/30：run_task 全程不 commit，外部"标 failed"worker 感知不到
_PERIODIC_COMMIT_EVERY = 20


def _log(state: TaskState, level: str, msg: str, on_log: Optional[LogCallback] = None):
    # 源头净化 NUL(\x00)：PG text 字段禁止 0x00。教训（T-20261021163147-223BFD）：
    # agent 跑"看日志尾部"类命令把二进制零带进流 → persist 整块失败 → 成功任务被看门狗误标"worker 崩溃"。
    # 唯一日志入口在此拦，log_output/文件/WS 三路同时干净，日志可读性无损。
    msg = str(msg).replace("\x00", "")
    ts = datetime.now().strftime("%m-%d %H:%M:%S")
    line = f"[{ts}] [{level.upper()}] {msg}"
    # 11-25 格式统一 L2/U2：仅 stdout(backend.log) 通道，字段序对齐三通道定版
    #   "ts 级别 compile : [T-业务号] 消息"（时间第一列；logging 通道由 formatter
    #   自带 ts/级别/来源，这里手工拼同款）。build.log 文件/DB/WS 三路维持
    #   line 原格式——任务日志弹窗与前端解析零波及
    _tid = state.get("task_id") or "-"
    print(f"{ts} {level.upper():5s} compile: [{_tid}] {msg}")
    # 1) 内存累积（周期 commit 到 DB）
    state.setdefault("log_output", "")
    state["log_output"] += line + "\n"
    # 2) 双写到文件（兜底，不依赖 DB；前端的 onMounted 恢复也将从这里读）
    host_log = state.get("host_log_path")
    if host_log:
        try:
            with open(host_log, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            # 文件写失败不影响主流程（DB 还在）
            pass
    # 3) 周期 commit：每 N 行把当前 state 写到 DB（如果有 task 引用）
    state["_log_count"] = state.get("_log_count", 0) + 1
    if state["_log_count"] % _PERIODIC_COMMIT_EVERY == 0 and "_task" in state:
        _periodic_persist(state)
    # 4) 实时推 WS
    if on_log:
        try:
            on_log(level, msg)
        except Exception:
            pass


def stall_watch_tick(chunk_live, chunk_seen_ts, prev_chunk, last_warn_ts, now,
                    stall_warn=600.0, warn_every=1800.0):
    """W2(11-24)：看门狗 chunk 停滞早警的纯判定（可单测）。
    输入为采样值，返回 (是否应报警, 更新后的 prev_chunk, 更新后的 last_warn_ts)。
    只观测不判死：合法长静默与真挂起无法凭 stall 秒区分，报警仅供排障。"""
    if chunk_live is None:
        return False, prev_chunk, last_warn_ts
    if chunk_live == prev_chunk and (now - chunk_seen_ts) > stall_warn \
       and (now - last_warn_ts) > warn_every:
        return True, prev_chunk, now
    return False, chunk_live, last_warn_ts


def watchdog_force_terminal(state: dict, reason: str, log_fn=None) -> bool:
    """W1(11-24)：看门狗自落终态，不再赌"下一个 chunk 会来救场"。
    教训 T-…63450F：卡点在 LLM HTTP 层（keep-alive 假滴字永不断流）时，
    docker stop 惊不醒挂在网关上的线程——chunk 永不到达，
    _external_terminal 无人读，任务成 compiling 僵尸直到人工。
    本函数直接写 failed（仅当仍是 submitted/compiling，幂等）+ 通知；
    agent 线程日后醒来看到旗自然退出。返回是否真的改了库。"""
    try:
        from app.models import SessionLocal
        s = SessionLocal()
        try:
            t = s.query(CompileTask).filter(
                CompileTask.task_id == state.get("task_id")).first()
            if t and t.status in ("submitted", "compiling"):
                t.status = TaskStatus.FAILED.value
                t.error_message = reason[:2000]
                from app.services.notify import notify_task_terminal
                notify_task_terminal(s, t, "failed", reason)
                s.commit()
                return True
            return False
        finally:
            s.close()
    except Exception as we:
        _log(state, "warn", f"[阶段5] 看门狗补写终态失败: {we}", log_fn)
        return False


def _periodic_persist(state: TaskState):
    """周期性把 state 写到 DB；顺便检查任务是否已被外部标 failed（如果标了就在 state 里设旗，stage5 会退出）"""
    task = state.get("_task")
    if task is None:
        return
    try:
        # 重查 DB 当前 status（开新 session 避免和 stage 共用）
        from app.models import SessionLocal
        fresh = SessionLocal()
        try:
            cur = fresh.query(CompileTask).filter(CompileTask.task_id == state.get("task_id")).first()
            # 任何终态（包括 cancelled）都让 stage5 自然退出
            terminal_statuses = (
                TaskStatus.FAILED.value,
                TaskStatus.SUCCESS.value,
                "cancelled",  # 用户主动取消
            )
            if cur and cur.status in terminal_statuses:
                # 外部已标终态：让 stage5 自然退出
                state["_external_terminal"] = cur.status
                state["_external_error"] = cur.error_message or ""
        finally:
            fresh.close()
        # 写 log（统一入口：净化+失败静默不连坐，2026-10-21 Step 0）
        from app.models import SessionLocal as _SL
        s = _SL()
        try:
            t = s.query(CompileTask).filter(CompileTask.task_id == state.get("task_id")).first()
            if t:
                from app.services.task_writer import write_log_cache
                write_log_cache(s, t, state.get("log_output", ""))
        finally:
            s.close()
    except Exception:
        # 周期 commit 失败不能影响主流程
        pass


# ==================== 阶段 1 ====================
def stage1_init(task: CompileTask, state: TaskState, on_log: Optional[LogCallback]) -> TaskState:
    state.update({
        "task_id": task.task_id,
        "task_db_id": task.id,   # 11-23 用量账外键（stage5 make_llm 绑定 + flush 落库）
        "software_name": task.software_name,
        "source_type": task.source_type or "git",
        "git_url": task.git_url or "",
        # upload 模式：source_path 存宿主机源码包路径，stage4a 读这个解压
        # git 模式：source_path 没用
        "source_path": task.source_path or "",
        # git_branch 留空时由 stage4a 走"不传 --branch"路径，让 git 拉远端默认分支
        "git_branch": task.git_branch or "",
        "commit_hash": "",
        "system_id": task.system_id,
        "container_work_dir": "/work",
        "output_dir": "/work/output",
        "build_logs": [],
        "current_attempt": 0,
        "last_error": "",
        "artifacts": [],
        "log_output": "",
        "status": TaskStatus.COMPILING.value,
        "container_id": "",
    })
    # DEBUG: 排查 source_path 何时为空
    print(f"[DEBUG stage1] task_id={task.task_id} source_type={state['source_type']!r} "
          f"task.source_path={task.source_path!r} state.source_path={state['source_path']!r} "
          f"task.id={task.id}", flush=True)
    # 文件兜底日志：目录 + build.log 从阶段1就建立，保证阶段1/2 的行也进文件
    # （历史 bug：host_log_path 到阶段3才赋值，build.log 缺阶段1/2）
    base_dir = _artifacts_dir() / task.task_id
    base_dir.mkdir(parents=True, exist_ok=True)
    state["work_dir"] = str(base_dir)
    state["host_log_path"] = str(base_dir / "build.log")
    _log(state, "info", f"[阶段1] 任务初始化: {task.task_id} / {task.software_name}", on_log)
    return state


# ==================== 阶段 2 ====================
# 之前是 ENV_BY_NAME 硬编码字典映射 system.name → env_id。
# 2026-10-13 改造：从 DB 读 TargetSystem.base_image 直接用，不再硬编码。
# base_image 字段已含完整 image:tag 字符串（admin 端可改），worker 拿啥用啥。
# env_id 字段保留但含义改为"构建系统标识"，用于 docker exec 时的环境变量注入。
# 系统为空时 stage2 显式报错，admin 知道要去 /admin/systems 配。
DEFAULT_BASE_IMAGE = "loongnix-build:23.2"  # DB 字段为空时的兜底（实际不会走这里）


def stage2_match_env(state: TaskState, on_log: Optional[LogCallback]) -> TaskState:
    """从 DB 读 TargetSystem，按 name 匹配 base_image + 给 env_id 兜底值"""
    from app.models import SessionLocal, TargetSystem
    db = SessionLocal()
    try:
        sys_rec = db.query(TargetSystem).filter(
            TargetSystem.system_id == state.get("system_id")
        ).first()
        if not sys_rec:
            state["status"] = TaskStatus.FAILED.value
            state["last_error"] = (
                f"目标系统 ID {state.get('system_id')} 不存在。"
                f"管理员需在 /admin/systems 添加。"
            )
            _log(state, "error", state["last_error"], on_log)
            return state
        state["system_name"] = sys_rec.name
        state["pkg_format"] = (getattr(sys_rec, "pkg_format", "") or "").strip()  # 11-17 交付矩阵
        # 11-26 多执行机：目标架构随环境一起读出（选机第④硬过滤依据）
        state["sys_arch"] = (getattr(sys_rec, "arch", "") or "loongarch64").strip().lower()
        # base_image 是 admin 配置的完整镜像名（含 tag）
        state["docker_image"] = (sys_rec.base_image or DEFAULT_BASE_IMAGE).strip()
        _log(state, "info", f"[阶段2] 环境匹配: {sys_rec.name} (image={state['docker_image']})", on_log)
    finally:
        db.close()
    return state


# ==================== 阶段 3 ====================
def ensure_image(cli, image: str, state: TaskState, on_log) -> bool:
    """镜像就位保障（11-04 拍板"配了系统就能用"）：本地无此镜像→自动 docker pull。
    返回 True=可用。失败不静默——last_error 给人话（含仓库网络提示），不再让
    invalid reference format 这类底层报错直接糊到用户脸上。
    长轮询进度按 30s 心跳摘要（GB 级镜像拉取在静默期是正常形态，心跳防误杀）。"""
    import time as _t
    try:
        cli.images.get(image)
        return True
    except Exception:
        pass
    _log(state, "info", f"[阶段3] 本地无镜像 {image}，开始自动拉取（GB 级可能需数分钟）…", on_log)
    t0 = _t.time()
    last_hb = t0
    try:
        # 低层 api.pull 才返回进度生成器（高层 images.pull 吞掉 stream 直返 Image——
        # 11-04 auto-pull 首秀实测：对 Image 迭代 TypeError；官方 docstring 明言
        # "want raw pull output → low-level API"）
        repo, _, tag = image.rpartition(":")
        if not tag:
            repo, tag = image, "latest"
        for ev in cli.api.pull(repo, tag=tag, stream=True, decode=True):
            st = ev.get("status") or ""
            if "complete" in st.lower() or "Downloaded" in st:
                _log(state, "info", f"[阶段3]   {st}", on_log)
            if _t.time() - last_hb >= 30:
                prog = ev.get("progress") or ""
                _log(state, "info", f"[阶段3]   拉取中 {int(_t.time()-t0)}s: {st[:60]} {prog[:40]}", on_log)
                last_hb = _t.time()
        _log(state, "success", f"[阶段3] 镜像拉取完成: {image} (耗时 {int(_t.time()-t0)}s)", on_log)
        return True
    except Exception as e:
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = (f"镜像拉取失败: {image}（{type(e).__name__}: {str(e)[:160]}）"
                               "——请确认目标系统的镜像名与本机到镜像仓库的网络")
        _log(state, "error", f"[阶段3] {state['last_error']}", on_log)
        return False


def stage3_create_container(state: TaskState, on_log: Optional[LogCallback] = None,
                             existing_container_id: Optional[str] = None) -> TaskState:
    """阶段 3：建容器 / 复用现有容器

    - existing_container_id 传了 + 容器还活着 → 复用（docker start 重新启动）
    - 否则：全新创建
    """
    cli = get_docker_client()
    if cli is None:
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = "Docker 客户端未连接"
        _log(state, "error", state["last_error"], on_log)
        return state

    # ── 多执行机选机（11-26 设计档 §三）：stage3 前最后一刻定机 ──
    # 无在线候选（arch 无匹配机/全冷却）→ 人话失败，绝不把 x86 任务扔龙芯
    try:
        from app.services.executor_pool import pick_executor
        from app.models import SessionLocal as _PSL
        _pdb = _PSL()
        try:
            _eid, _ehost = pick_executor(_pdb, state.get("sys_arch", "loongarch64"),
                                         exclude_id=int(state.get("_exclude_executor") or 0))
        finally:
            _pdb.close()
        if not _eid:
            state["status"] = TaskStatus.FAILED.value
            state["last_error"] = (f"无可执行该架构({state.get('sys_arch','?')})的执行机"
                                   "（在线池内无 arch 匹配或全部冷却中——执行机管理页核查，或给本机登记该架构）")
            _log(state, "error", state["last_error"], on_log)
            return state
        state["executor_id"] = _eid
        state["docker_host"] = _ehost
        if _ehost:
            from app.services.executor_pool import client_for
            _rcli = client_for(_ehost)
            # 12-04 真单首验定罪：原 happy path 没把远程客户端交给 cli——
            # 容器静默建到 201 本机（stage5 拿 ssh 客户端找 → 404）。
            # 单测只测选机没测"容器落哪台"，E2E 才咬出来。
            if _rcli is not None:
                cli = _rcli
            if _rcli is None:
                # 远程机失联：冷却它，换下一台（一次）；再无候选才失败
                try:
                    from app.services.executor_pool import mark_failure
                    _md = SessionLocal()
                    try:
                        mark_failure(_md, _eid, "起容器前连接失败")
                    finally:
                        _md.close()
                except Exception:
                    pass
                _pdb = SessionLocal()
                try:
                    _eid, _ehost = pick_executor(_pdb, state.get("sys_arch", "loongarch64"),
                                                 exclude_id=state.get("executor_id") or 0)
                finally:
                    _pdb.close()
                if not _eid:
                    state["status"] = TaskStatus.FAILED.value
                    state["last_error"] = "选中的执行机连接失败且池内无其它候选（已记冷却，稍后自动回池）"
                    _log(state, "error", state["last_error"], on_log)
                    return state
                state["executor_id"] = _eid
                state["docker_host"] = _ehost
                if _ehost:
                    _rcli = client_for(_ehost)
                    if _rcli is None:
                        state["status"] = TaskStatus.FAILED.value
                        state["last_error"] = f"执行机连接失败（{_ehost}）"
                        _log(state, "error", state["last_error"], on_log)
                        return state
                else:
                    _rcli = get_docker_client()
                cli = _rcli
                _log(state, "warn", "[阶段3] 首选执行机失联，已换台继续", on_log)
        # 归属落库（观测/重试排除依据）
        _task = state.get("_task")
        if _task is not None:
            _task.executor_id = _eid
            try:
                from app.models import SessionLocal as _SL2, CompileTask as _CT2
                _s2 = _SL2()
                _t2 = _s2.query(_CT2).filter(_CT2.task_id == state["task_id"]).first()
                if _t2:
                    _t2.executor_id = _eid
                    _s2.commit()
                _s2.close()
            except Exception:
                pass
        try:
            from app.models import Executor as _EX
            _s3 = SessionLocal()
            _en = _s3.query(_EX).filter(_EX.id == _eid).first()
            _log(state, "info", f"[阶段3] 执行机: {_en.name if _en else _eid}"
                 + (f" ({_ehost})" if _ehost else "（本机）"), on_log)
            _s3.close()
        except Exception:
            pass
    except Exception as _pe:
        # 选机模块自身异常绝不拦任务：落本机继续（多执行机是增益不是依赖）
        state["executor_id"] = 0
        state["docker_host"] = ""
        cli = get_docker_client()
        if cli is None:
            state["status"] = TaskStatus.FAILED.value
            state["last_error"] = "Docker 客户端未连接"
            _log(state, "error", state["last_error"], on_log)
            return state
        _log(state, "warn", f"[阶段3] 选机异常回落本机: {str(_pe)[:120]}", on_log)

    base_dir = _artifacts_dir() / state["task_id"]
    base_dir.mkdir(parents=True, exist_ok=True)
    container_work = base_dir / "container_work"
    container_work.mkdir(parents=True, exist_ok=True)
    state["work_dir"] = str(base_dir)
    # 文件兜底日志：每个 task 一份 build.log，_log() 双写（DB 仍写）
    state["host_log_path"] = str(base_dir / "build.log")

    # 复用现有容器：避免 5-10s 的 docker run
    if existing_container_id:
        try:
            existing = cli.containers.get(existing_container_id)
            if existing.status == "running":
                state["container_id"] = existing.id
                _log(state, "info", f"[阶段3] 复用现有容器 {existing.id[:12]}（状态 running）", on_log)
                return state
            # 容器存在但停了，start 它
            existing.start()
            # 重新绑定 volume（容器 stop 时还在）
            state["container_id"] = existing.id
            _log(state, "info", f"[阶段3] 重启容器 {existing.id[:12]}（状态 {existing.status}）", on_log)
            return state
        except Exception as e:
            # 容器不存在/不可用，fallback 全新创建
            _log(state, "warn", f"[阶段3] 复用容器失败 ({e})，将创建新容器", on_log)

    try:
        # 镜像名从 stage2 读 DB 拿（admin 在 /admin/systems 配的）
        # state["docker_image"] 一定有值（DB 字段非空 + DEFAULT 兜底）
        image = (state.get("docker_image") or "loongnix-build:23.2").strip()
        _log(state, "info", f"[阶段3] 使用镜像: {image}", on_log)
        if not ensure_image(cli, image, state, on_log):
            return state
        volumes = {
            str(container_work): {"bind": state["container_work_dir"], "mode": "rw"},
        }
        if SKILLS_DIR_HOST.exists():
            # 12-04 甲案：按系统裁物理视图（不可见篇容器内根本不存在，
            # shell/grep 旁路一并封死）；懒建+指纹版本，变更零扰动
            _sk_src = ensure_skill_view(state.get("system_id"))
            volumes[str(_sk_src)] = {"bind": SKILLS_DIR_CONTAINER, "mode": "ro"}
        # 产物复用库挂载（期二 11-04）：/work/cache(ro 系统池)+/work/cache_out(rw 晋升口)
        # 失败只 warn 降级——复用是增益不是依赖（总设计公理）
        from app.services.artifact_lib import cache_volumes
        cache_volumes(state, container_work, volumes, _log)

        container = cli.containers.run(
            image,
            command="sleep infinity",
            detach=True,
            working_dir=state["container_work_dir"],
            volumes=volumes,
            labels={**state.get("extra_labels", {}), "task_id": state["task_id"], "phase": "infrastructure"},
            # 2026-10-19 改：改用 host 网络模式
            # 原因：bridge 容器在 firewalld + Docker daemon iptables 规则异常下外网不通
            # host 模式共享 host 网络栈，无 NAT，localhost = host localhost
            # 副作用：容器能看 host 所有端口（安全权衡）
            network_mode="host",
        )
        state["container_id"] = container.id
        # 落库：cancel API 用 container_id 调 docker stop
        # 立即 commit（不依赖周期 commit 兜底）
        task = state.get("_task")
        if task is not None:
            task.container_id = container.id
            try:
                from app.models import SessionLocal as _SL
                s = _SL()
                t = s.query(CompileTask).filter(CompileTask.task_id == state["task_id"]).first()
                if t:
                    t.container_id = container.id
                    s.commit()
                s.close()
            except Exception:
                pass  # 落库失败不影响主流程（cancel 时无 container_id，仅不能杀容器）
        _log(state, "info", f"[阶段3] 容器创建: {container.id[:12]}", on_log)

        hc = container.exec_run(["echo", "hello"])
        if hc.exit_code != 0:
            raise RuntimeError("容器健康检查失败")
        _log(state, "info", "[阶段3] 容器健康检查通过", on_log)
    except Exception as e:
        # 12-16 半开隧道案：ssh 通道异常先弹缓存重建重试一次再判死
        # （_ssh_retried 防递归：重试路径再炸直接判死，不无限套娃）
        _ehost = state.get("docker_host", "")
        if _ehost and not state.get("_ssh_retried") and (
                "ChannelException" in type(e).__name__ or "SSHException" in type(e).__name__
                or "Connect failed" in str(e)):
            try:
                from app.services.executor_pool import invalidate, client_for
                invalidate(_ehost)
                if client_for(_ehost) is not None:
                    state["_ssh_retried"] = True
                    _log(state, "warn", f"[阶段3] ssh 通道异常，已重建连接重试: {str(e)[:100]}", on_log)
                    return stage3_create_container(state, on_log)
            except Exception:
                pass
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = f"环境创建失败: {e}"
        _log(state, "error", state["last_error"], on_log)
    return state


# ==================== 阶段 4a ====================
def stage4a_fetch_source_on_host(state: TaskState, on_log: Optional[LogCallback]) -> TaskState:
    """宿主机侧：把源码下载/解压到 container_work/src/

    为什么要宿主机做：
      1. 容器内网络可能受限（防火墙/DNS/代理），宿主机通常可达公网
      2. 下载用 subprocess + timeout，失败可立即报错退出，不会出现容器内 git
         zombie 后容器 exec 永远不返回的卡死现象
      3. 流式输出逐行进 _log，前端 WS 能实时看到 clone 进度

    两条路径：
      - source_type='git'    → git clone（不变）
      - source_type='upload' → 解压 state['git_url'... 不，是 state['source_path'] 的 tar.gz/zip
    """
    work_dir = Path(state["work_dir"])
    src_dir = work_dir / "container_work" / "src"

    if state["source_type"] == "git" and state.get("git_url"):
        # 3f 纵深（2026-10-23）：库内存量脏行/retry 复制路径不过 schema，执行前再拦一道
        import re as _re
        if not _re.match(r"^(https?|git)://", state["git_url"] or ""):
            raise RuntimeError(f"git_url 协议不允许（仅 http(s)/git）：{state['git_url']!r}")
        # git clone（原有逻辑，原样保留）
        # 复用已有 clone（节省时间）
        if src_dir.exists() and (src_dir / ".git").exists():
            _log(state, "info", f"[阶段4a] 源码已存在，复用: {src_dir}", on_log)
        else:
            if src_dir.exists():
                shutil.rmtree(src_dir, ignore_errors=True)
            src_dir.parent.mkdir(parents=True, exist_ok=True)

            branch = state.get("git_branch", "").strip()
            url = state["git_url"]
            # clone 加固三合一（2026-10-27，用户报外网断流 EOF 频发）：
            # ①瞬时故障自动重试（幂等：失败清目录重来）——仅匹配断流特征才重试，
            #   仓库不存在/认证失败等永久错快速失败（不烧 retry 预算，测试语义保持）
            # ②git 原生低速率熔断：连续 low_speed_time 秒低于 low_speed_limit 字节/秒
            #   即主动掐断——"烂而不死"的慢传输 60s 即败入下一次重试
            # ③硬上限进 config（clone_timeout 默认 1800s=30min；旧 600s 实测拦不住
            #   981s 慢死——wait 计时在 stdout 读完后才开始，此处保持同款口径但预算可配）
            _att = max(1, int(get_cfg("compile.clone_attempts", 3)))
            _to = int(get_cfg("compile.clone_timeout", 1800))
            _lsl = int(get_cfg("compile.clone_low_speed_limit", 1024))
            _lst = int(get_cfg("compile.clone_low_speed_time", 60))
            _TRANSIENT = ("early eof", "文件结束符", "invalid index-pack", "index-pack",
                          "rpc failed", "curl", "transferred", "empty reply",
                          "timed out", "connection reset", "connection refused",
                          "the remote end hung up", "could not resolve", "临时失败",
                          "无法连接", "网络", "encountered end of file")
            import os as _os2
            _git_env = {**_os2.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}  # 3f 隔离不变
            last_err = "未知失败"
            for _try in range(1, _att + 1):
                if src_dir.exists():
                    shutil.rmtree(src_dir, ignore_errors=True)  # clone 失败自带清，双保险防半截 .git 骗过复用逻辑
                # 留空时不传 --branch → git clone 拉远端默认分支（main / master 等）
                cmd = ["git", "-c", f"http.lowSpeedLimit={_lsl}", "-c", f"http.lowSpeedTime={_lst}",
                       "clone", "--depth", "1"]
                if branch:
                    cmd += ["--branch", branch]
                cmd += [url, str(src_dir)]
                _log(state, "info", f"[阶段4a] 宿主机 git clone (第{_try}/{_att}次): {url} (branch={branch or 'default'})", on_log)
                tail_lines = []
                try:
                    proc = subprocess.Popen(cmd, env=_git_env, stdout=subprocess.PIPE,
                                            stderr=subprocess.STDOUT, text=True, bufsize=1)
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        line = line.rstrip()
                        if line:
                            tail_lines.append(line)
                            _log(state, "info", f"[阶段4a]   {line}", on_log)
                    ret = proc.wait(timeout=_to)
                except subprocess.TimeoutExpired:
                    try: proc.kill()
                    except Exception: pass
                    tail_lines.append(f"git clone 超时（>{_to}s）")
                    ret = 124
                except FileNotFoundError:
                    raise RuntimeError("宿主机未安装 git")
                if ret == 0:
                    last_err = ""
                    break
                last_err = " | ".join(tail_lines[-3:])
                if _try < _att and any(t in last_err.lower() for t in _TRANSIENT):
                    _sleep = 10 * _try
                    _log(state, "warn", f"[阶段4a] clone 疑似瞬时断流(exit={ret})，{_sleep}s 后重试…", on_log)
                    time.sleep(_sleep)
                    continue
                break  # 永久错误或已是最后一次
            if last_err:
                raise RuntimeError(f"git clone exit_code 非零（{_try} 次尝试）: {last_err[:300]}")

        # 读 commit hash
        try:
            out = subprocess.check_output(
                ["git", "-C", str(src_dir), "rev-parse", "HEAD"],
                text=True, timeout=10,
            ).strip()
            state["commit_hash"] = out
            _log(state, "info", f"[阶段4a] 完成: commit={out[:8]}", on_log)
        except Exception as e:
            _log(state, "warn", f"[阶段4a] 读 commit hash 失败: {e}", on_log)

        state["host_src_dir"] = str(src_dir)
        return state

    if state["source_type"] == "upload":
        # 解压用户上传的 .tar.gz / .zip
        archive = state.get("source_path") or state.get("git_url")  # 兼容：有些路由可能写到 git_url
        if not archive:
            raise RuntimeError("source_type=upload 但 source_path 为空")
        archive_path = Path(archive)
        if not archive_path.exists():
            raise RuntimeError(f"上传的源码包不存在：{archive_path}")
        # 3a 纵深：包体必须落在 artifacts 区内（同 retry 脏数据兜底）
        import os as _os
        _root = str(_artifacts_dir().resolve())
        _rp = _os.path.realpath(str(archive_path))
        try:
            _inside = _os.path.commonpath([_root, _rp]) == _root
        except ValueError:
            _inside = False
        if not _inside:
            raise RuntimeError(f"source_path 越界（仅允许 artifacts 区内）：{_rp}")

        # 复用已有解压（节省时间）
        if src_dir.exists() and any(src_dir.iterdir()):
            _log(state, "info", f"[阶段4a] 源码已存在，复用: {src_dir}", on_log)
        else:
            if src_dir.exists():
                shutil.rmtree(src_dir, ignore_errors=True)
            src_dir.parent.mkdir(parents=True, exist_ok=True)
            _extract_archive_safely(archive_path, src_dir, on_log, state)

        state["host_src_dir"] = str(src_dir)
        _log(state, "info", f"[阶段4a] 解压完成: {src_dir}", on_log)
        return state

    # 未知 source_type
    raise RuntimeError(f"不支持的 source_type: {state['source_type']}")


def _extract_archive_safely(
    archive_path: Path,
    dst_dir: Path,
    on_log: Optional[LogCallback],
    state: TaskState,
) -> None:
    """解压 .tar.gz / .tar.xz / .zip / .tgz / .txz 到 dst_dir —— 委托 services/safe_extract（批3 3b：
    commonpath 边界 + 拒 symlink/hardlink/设备成员 + 数量/体积双上限）"""
    from app.services import safe_extract
    name = archive_path.name.lower()
    prog = (lambda n: _log(state, "info", f"[阶段4a] 解压中... {n} 文件", on_log)) if on_log else None
    # xz 三形态：.tar.xz / .txz 原样；上传存储归一只留末缀 .xz（T-xxx.xz）——
    # tarfile.open 内容嗅探自动选 xz 解码器，safe_extract 护栏格式无关
    if name.endswith((".tar.gz", ".tgz", ".tar.xz", ".txz", ".xz")):
        safe_extract.safe_extract_tar(archive_path, dst_dir, on_progress=prog)
    elif name.endswith(".zip"):
        safe_extract.safe_extract_zip(archive_path, dst_dir, on_progress=prog)
    else:
        raise RuntimeError(f"不支持的源码包格式：{name}（仅 .tar.gz / .zip / .tgz / .tar.xz / .txz）")


# ==================== 阶段 4 ====================
def stage4_import_source(state: TaskState, on_log: Optional[LogCallback]) -> TaskState:
    """容器内：校验 stage4a 在宿主机下载好的源码已挂载进容器"""
    from app.services.executor_pool import client_for as _cf
    cli = _cf(state.get("docker_host", "")) or get_docker_client()
    container = cli.containers.get(state["container_id"])
    src_dir = f"{state['container_work_dir']}/src"

    try:
        if state["source_type"] == "git" and state["git_url"]:
            chk = container.exec_run(["ls", "-la", src_dir])
            if chk.exit_code != 0:
                raise RuntimeError(f"源码目录不存在: {src_dir} (stage4a 失败?)")
            raw = chk.output
            listing = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
            if ".git" not in listing:
                raise RuntimeError("源码目录缺少 .git，stage4a 未正确下载")
            _log(state, "info", f"[阶段4] 容器内源码已就绪 (commit={state.get('commit_hash', '?')[:8]})", on_log)
        elif state["source_type"] == "upload":
            chk = container.exec_run(["ls", "-la", src_dir])
            if chk.exit_code != 0:
                raise RuntimeError(f"源码目录不存在: {src_dir} (stage4a 解压失败?)")
            _log(state, "info", f"[阶段4] 容器内 upload 源码已就绪: {src_dir}", on_log)
        else:
            raise RuntimeError(f"未知 source_type: {state['source_type']}")
    except Exception as e:
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = f"源码导入失败: {e}"
        _log(state, "error", state["last_error"], on_log)
    return state


# ==================== 阶段 5 (DeepAgent) ====================
def stage5_run_agent(state: TaskState, on_log: Optional[LogCallback]) -> TaskState:
    from app.services.executor_pool import client_for as _cf
    cli = _cf(state.get("docker_host", "")) or get_docker_client()
    container = cli.containers.get(state["container_id"])
    src_dir = f"{state['container_work_dir']}/src"
    output_dir = state["output_dir"]

    container.exec_run(["mkdir", "-p", output_dir])
    from app.services.skill_loader import skill_exclusion_paths
    backend = DockerBackend(state["container_id"], src_dir,
                              docker_host=state.get("docker_host", ""),
                              skill_excl=skill_exclusion_paths(state.get("system_id")))

    # ===== system_prompt（精简 meta，不含地址/命令/流程）=====
    # CPU 限速：服务器 32 物理核 → MAX_WORKERS 个 worker 每个限 32/MAX_WORKERS 核
    # 避免 N 个 worker 同时 make -j32 互相抢
    try:
        _max_workers = int(get_cfg("worker.max_workers", 8, env_alias="MAX_WORKERS"))
    except ValueError:
        _max_workers = 8
    _jobs_per_worker = max(2, 32 // max(1, _max_workers))

    system_prompt = f"""你是一个 LoongArch 编译工程师，工作在龙芯容器环境里。

## 任务
- 软件: {state['software_name']}
- 源码: {src_dir}
- 输出: {output_dir}
- 系统: {state.get('system_id', '')}（包格式: {state.get('pkg_format', '') or '未登记'}）

## 你能调用的工具
- ls/read_file/write_file/edit_file/grep/glob — 文件操作
- execute — 在容器里跑命令
- task — 拆子任务

## 知识来源（重要）
**不要凭记忆猜工具链地址、编译命令、错误模式**。
所有具体知识从 Skill 读：系统提示下方的 Skill 清单列出了当前可用 Skill，每条含触发场景描述。
命中后用 read_file 读对应路径的 SKILL.md 全文执行。
**编译命令（-j 参数、并行度、工具链版本等）以 Skill 攻略为准，不要在本提示词里找。**

## 作业流程
1. 看 Skills 清单，找最匹配的（专用 Skill → generic 工具链 → generic 错误经验）
2. 命中后 read_file 读全文，按攻略执行
3. 编译失败再读通用错误类 Skill
4. 长任务中对自己"干到哪了"有任何不确定（产物名/版本/已做步骤/验证状态），
   调 get_task_ledger() 取平台机器台账的精确账——它是引擎代笔的事实源，
   比回忆对话可靠；凭记忆猜进度是返工的最大来源

## 产物输出（强制 — 系统约定）
**所有编译产物必须最终放到 `/work/output/`，这是 worker 收集产物的唯一路径**。
不论 Skill 攻略怎么写，编译完成后**必须**把产物复制过去，否则任务会被判定无产物。
- cmake: `cmake --install build --prefix /work/output` 或 `cp -a build/bin/* /work/output/`
- go build: `go build -o /work/output/<binary> .`
- cargo: `cargo install --path . --root /work/output` 或 `cp -a target/release/* /work/output/`
- make: `make install DESTDIR=/work/output` 或 `cp -a <产物> /work/output/`
- nodejs: `cp -a dist/* /work/output/` 或 `cp -a build/* /work/output/`
- 其他: 找到产物目录后 `mkdir -p /work/output && cp -a <产物>/* /work/output/`
## 边界
- ✅ /work 目录内任意改、装编译依赖
- ❌ /work 外操作、Docker 命令、重启容器
- ❌ 超过最大 {_max_retries()} 次重试
"""

    api_key = _ai_api_key()
    if not api_key:
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = "AI_API_KEY 未配置"
        _log(state, "error", state["last_error"], on_log)
        return state

    # LLM 统一入口（2026-11-03）：共享节流闸 + 429 阶梯退避 + 模型池兜底
    # （设计档 references/llm-multimodel-throttle-design-20261103.md）
    from app.services.llm_client import make_llm
    llm = make_llm(temperature=0.1, call_site="compile.stage5",
                   task_id=state.get("task_db_id"),   # 11-23 用量账：实例=任务
                   task_label=state.get("task_id", ""))  # 11-25 L1：业务号进归因日志

    def _flush_llm_stats(_llm=llm, _state=state):
        """任务 LLM 账落库（upsert task_llm_stats 按 model 分桶行）。
        快照是实例累计全量 → 覆盖式写入，天然幂等无双计。
        旁路性质：任何失败只 debug 一行——记账永不伤编译（设计档红线）。"""
        try:
            snap = _llm.task_stats_snapshot()
            if not snap or _state.get("task_db_id") is None:
                return
            from app.models import SessionLocal as _SL, TaskLlmStats
            s = _SL()
            try:
                for mid, row in snap.items():
                    p = s.query(TaskLlmStats).filter(
                        TaskLlmStats.task_id == _state["task_db_id"],
                        TaskLlmStats.model == mid).first()
                    if p is None:
                        p = TaskLlmStats(task_id=_state["task_db_id"], model=mid)
                        s.add(p)
                    p.calls = row["calls"]; p.input_tokens = row["inp"]
                    p.output_tokens = row["out"]; p.reasoning_tokens = row["rea"]
                    p.cache_read_tokens = row["cache"]
                    p.llm_seconds = round(row["sec"], 1)
                    p.llm_wait_s = round(row["wait_s"], 1)
                    p.usage_missing = row.get("zero_streak", 0) >= 5  # 连续零=网关不回账，黄标
                s.commit()
            finally:
                s.close()
        except Exception as _fe:
            _log(_state, "debug", f"[阶段5] LLM 用量 flush 失败(旁路): {_fe}", on_log)

    # 每次启动 stage5 都重扫磁盘（approve/update/delete 后热生效，无需重启后端）
    _skills_paths = get_skills_paths()   # 契约=层目录×2（闸在 DockerBackend.ls skill_excl，11-27 翻案后终态）
    from deepagents import create_deep_agent
    # T9-V 收尾闸门（docs/stage5-verify-discipline-v2.md §七 801346 校准）：检测首次验证
    # 全绿（RESULT pass=N fail=0）后计收尾预算，超限 execute 拒答引导收尾
    # （wrapup_enforce=false 观测模式只记不拦）。write_file/read 永不拦，NOTES 永远写得动。
    _gate_on      = bool(get_cfg("stage5.wrapup_enabled", True))
    _gate_enforce = bool(get_cfg("stage5.wrapup_enforce", False))
    _gate_seconds = int(get_cfg("stage5.post_green_max_seconds", 900))
    _gate_execs   = int(get_cfg("stage5.post_green_max_execs", 15))
    _green_gate = None
    if _gate_on:
        try:
            from app.services.green_gate import GreenGateMiddleware
            _green_gate = GreenGateMiddleware(state, enforce=_gate_enforce,
                                              max_seconds=_gate_seconds, max_execs=_gate_execs,
                                              on_log=on_log)
        except Exception as _ge:
            _log(state, "warn", f"[阶段5] GreenGate 初始化失败（闸门关闭，主流程不受影响）: {_ge}", on_log)
    _imm = None
    _agent_tools = []
    try:
        from app.services.immunity import ImmunityMiddleware, make_ledger_tool
        _imm = ImmunityMiddleware(
            state.get("task_id"), software=state.get("software_name", ""),
            system_name=state.get("system_name", ""),
            src_dir=f"{state.get('container_work_dir', '/work')}/src",
            output_dir=state.get("output_dir", "/work/output"))
        _agent_tools = [make_ledger_tool(state.get("task_id"))]   # additive，不顶内置
    except Exception as _ie:
        _log(state, "warn", f"[阶段5] 免疫通道初始化失败（主流程不受影响）: {_ie}", on_log)
    _mws = [m for m in (_green_gate, _imm) if m is not None]
    agent = create_deep_agent(
        model=llm,
        system_prompt=system_prompt,
        backend=backend,
        skills=_skills_paths,
        **({"tools": _agent_tools} if _agent_tools else {}),
        **({"middleware": _mws} if _mws else {}),
    )
    state["_immunity"] = _imm   # skill 命中钩子据此刷新路径钉

    _log(state, "info", f"[阶段5] DeepAgent 启动, skills={len(_skills_paths)}", on_log)

    state["current_attempt"] = 1
    task_prompt = f"""开始编译 {state['software_name']}。

源码已克隆到 {src_dir}。

请执行完整的编译流程：先用 read_file 读 Skills 清单中匹配的 SKILL.md，再按攻略执行。
完成后输出编译结果摘要（中文，包含"编译成功"或"编译失败"）。

【编译/验证分段声明】（平台按这两行判定阶段进度与产物保留，务必遵守）
① 产物全部编出、已放到 /work/output 之后，在回复正文里**单独写一行**：
   [产物就绪] <产物文件名，空格分隔，最多列 5 个>
   例如：[产物就绪] vllm-0.30.0-cp311-cp311-linux_loongarch64.whl
   只在确实编出来时写；没编出来绝不写（平台会核对文件是否真实存在，谎报会被核对回落）。
   产物完整清单写进 BUILD_NOTES.md 的产物清单节（平台从那里读，不依赖本行）。
② 三件套验证做完后，在回复正文里**单独写一行**：
   验证通过 → [验证通过] <一句结论>
   验证失败 → [验证失败] <失败原因，一句话>
   验证失败是正常结局，如实写即可——平台会保留已编出的产物供下载，不会丢弃。
③ 最终总结段仍按原要求写（含"编译成功"或"编译失败"字样），平台据此判任务终态。

【依赖取货优先级】装依赖按序逐级降级：① dnf 系统包 → ② 语言生态龙芯专源
（pip→lpypi.loongnix.cn、npm→registry.loongnix.cn:5873、go→goproxy.cn）→ ③ 复用货架
/work/cache/ → ④ 源码编译。前提：高层级拿到的版本必须满足本项目 pin 与底库 ABI，
满足不了就降级别硬装；同一依赖定层后只从这一层装（pip 装过别再 dnf 同名，防 import 抢路径）。
②出现网络故障（挂起/断流/0字节/反复超时，两次即判）→ **立刻转③查货架**，别继续耗网络。
公共源只可单次传参借道（npm --registry / pip --index-url），禁 config set 改全局。

【交付形态规范（11-17 交付矩阵）】按"系统:"行的包格式决定最终交付形态：
- 包格式=deb：C/C++ 类产物优先产 .deb（上游有 debian/ 规则用之；没有则装树后
  dpkg-deb --build，或留给平台兜底产——但 Depends 运行库你要在 meta.runtime_libs 记全）；
- 包格式=rpm：同理产 .rpm（spec 前缀听上游软件自己的默认，别自行挪 /usr/local）；
- Python 产物=wheel、Node=npm tgz、Go/Rust=单文件（ldd 实测无外部依赖才许叫单文件，
  有依赖按 ELF 对待、RUN.md 列明）——这三类**不要**画蛇添足包成 deb/rpm；
- 无论哪类，散装 install 树（bin/lib/share 平铺）不算完成交付：要么打成系统包，
  要么在 RUN.md 写清一键安装命令（cp -a 到哪个前缀、要不要 ldconfig/软链）。
【产物复用】（货架=③层；路径一律用绝对 /work/cache/… 书写）
/work/cache 是本目标系统已验证产物的货架（只读），全表 /work/cache/INDEX.md。
开工探测阶段先 cat 它备着（专源失败时可秒转）；命中即用 cp 直取，跳过编译与下载，并在
货架件也可当**行为基准**用（对照它的 --help/退出码/产物布局来
校准你的构建与验收，A95824 实测这招省掉了整轮功能试错），但基准≠交付：
任务要新编的产物必须新编。cache_out 里直接平铺放文件（可带子目录，
meta 与文件同目录即可），别只放一半；
BUILD_NOTES.md"复用"节写明用了哪个文件。货架行的『来源标识』列（git:commit 或
archive:包指纹）是出身硬证：复用前对一下来源与版本——git 源对上游 commit、上传包
对 archive 指纹（同包=同身份），对不上就重编，宁慢勿错；同名软件在架**多个版本**时，
拿本项目 requirements 的 pin 对照构建上下文列（底库/glibc/python 版本）选件，别抓第一条。
你新编出的可复用产物（binary/tgz/whl/rpm/so 等白名单成品；config.mk 类配置文件、
验证临时物、日志、脚本不放），收尾前 cp 进 /work/cache_out/。**每个放进来的文件
都要单独配一个同名 <产物文件名>.meta.json**——文件名带全扩展名：放
lsxdemo-1.0.lns23.rpm 就配 lsxdemo-1.0.lns23.rpm.meta.json（平台也兼容
剥扩展名的 lsxdemo-1.0.lns23.meta.json，但按前者写最稳）；
按软件名合写一份（如 lsx.meta.json）对不上文件号，会整批按"缺 meta"拒收。
meta 内容照抄这个完整例子改值
（python3 -c 或 write_file 都行；**toolchain 为空的 meta 必被平台拒收**）：
  {{"name": "软件名", "version": "1.1.0", "kind": "tgz",
   "toolchain": {{"node": "v24.22.1", "gcc": "12.3.1", "glibc": "2.38"}},
   "runtime_libs": ["libssl.so.3", "liblua5.4.so.0"]}}
kind 取 whl/tgz/rpm/binary/node_binding/so/a 之一；toolchain 至少填一项且必须是
**本机实测值**（node -v / python3 -V / gcc --version / ldd --version 一行抄）——
这是后续任务判断 ABI/兼容性的唯一依据，编造或留空等于白交。
**除"至少一项"外，按 kind 还有硬性必含键（缺了整件拒收，上面 tgz 例子不适用它们）**：
- kind=whl → toolchain 必须含 "python"（构建所用解释器版本，如 "3.14"——纯 py 轮填 "any"）；
- kind=node_binding → 必须含 "node"；kind=so/a → 必须含 "gcc" 或 "glibc"；
- kind=rpm/deb → 必须含 "glibc"。
whl 示例：{{"name": "foo", "version": "1.0", "kind": "whl",
 "toolchain": {{"python": "3.14", "gcc": "12.3.0", "glibc": "2.38"}}}}
产物链接了主版本敏感底库（numpy/protobuf/openssl 等）的，toolchain 里**必须加记构建
时所用底库版本**（如 "numpy": "1.26.5"）——漏记，下游就会撞 torch(编于 numpy1.x)×
numpy2.x 桥接瘫痪这类坑（2500D1 实证）。
runtime_libs 可选：ELF 类产物（binary/so/rpm/tgz 内裸 ELF）从产物机 ldd 实测抄录其
动态依赖的 .so 名（如 "liblua5.4.so.0"），供复用者判断目标机要不要补装运行库——
**必须是 ldd 真实输出、不许凭记忆填**；whl/node 类自带依赖声明可不填。只放成品，
验证临时物/日志/脚本不放。平台在任务成功后核对门禁并自动上货架（人人可见可下载）；是否进 AI 复用库由管理员在后台开关。

【验证口径】本平台是编译平台，验收只证明"装得上、导入得动、能最小调用"，三件套即可：
① 干净环境安装产物（pip install whl / npm i tgz / 二进制 ldd+file 检查，按产物类型）
② 导入/加载（python -c "import x" / node require / ./bin --version）
③ 一次最小真实调用出结果（一个 matmul / 一个函数 / 一次请求）
【禁止】跑上游全量测试套件（pytest 全量 / test_ops / gradcheck / JIT+compile 全家桶 / benchmark）——
那是 CI 的开发动作，动辄数小时且非验收所需。若攻略里出现"跑完整测试"，只挑上面三件套执行、
其余跳过并在 BUILD_NOTES 注明"全量测试非验收必需，已按轻量口径"。产物验证通过后立即归档收尾。
【验证方式铁律】所有验证命令必须非交互、能自然退出：
- 禁止前台直接运行等待输入的程序（交互式 shell / REPL / TUI / 前台服务器）
- 验证 PTY / 子进程 / 常驻服务类库：用 `timeout 30` 包裹，或"后台起进程 → 断言 → kill"两段式
- 单条验证命令预期 ≤5 分钟；超了就换非交互写法重试，不要干等（教训：node-pty 任务 pty.spawn bash 裸跑，永不退出挂 2.5h 拖到硬闸）
【验证要"薄"（规则⓪）】每项检查 = 一条自包含命令（timeout 包裹、预期 ≤10 秒），直接跑产物二进制。
凡需"搭环境才能测"的检查（chroot rootfs、服务树/监督生命周期、网络服务、特殊 pid1/权限路径）——
默认降级为 NOTES"建议深挖项"，不为其编写测试夹具。例外：服务管理器类产物允许在两三条命令内
起 svscan+svstat 冒烟监督链，禁止为此新建 chroot/设备节点/PATH 框架。
（教训 801346：三件套被做成 22 项检查+百行 chroot 夹具，光调夹具就烧 30 分钟。）

【验证产物隔离】（平台会把 /work/output 打包交付给用户）
- 验证过程的临时物（venv、pip/npm 缓存、测试输出、验证脚本）一律放 /work/verify/，不要放 /work/output；
【源码修改必须记述】（平台 stage6 会自动导出 source-changes.patch 进包，但补丁只说明
"改了什么"，为什么只有你能写）：凡改过 /work/src 里的源码/构建脚本（含 configure、
Makefile、spec、patch 文件），BUILD_NOTES 的"踩坑与修复"或"步骤"节必须逐个列出
**改了哪个文件、原报错是什么、为什么这样改**——这些改动别人要拿去用，缘由缺失等于废补丁。

- /work/output 只放**最终交付物**（包、库、可执行文件）+ BUILD_NOTES.md + RUN.md；
- 若已把临时物放进 /work/output，收尾前 mv 到 /work/verify/ 即可。

【运行说明书 RUN.md（交付物·面向使用者）】
产物落 /work/output 后写一份 RUN.md（与 BUILD_NOTES 并列进包，BUILD_NOTES 给编译者、
RUN.md 给拿到包要跑起来的人）。内容**全部来自实测命令，不许凭记忆编**：
① 安装/放置：解包后怎么用（是否需要 --prefix 安装、数据文件目录、环境变量如
   NMAPDIR）；有 .deb/.rpm 成品时首行就给 dpkg -i / rpm -ivh 命令；PACKAGE.json
   已自动写入包内，勿与它内容矛盾
② 运行期共享库：对主二进制跑 `ldd <bin> | grep "not found"` 与 `objdump -p <bin> | grep NEEDED`
   实测抄录；每个库给出目标机安装命令（dnf 系如 lua-libs，apt 系如 liblua5.4-0；
   不确定确切包名就只写库名 + "缺它则 ldd 报 not found"，宁缺勿错猜）
③ 版本/架构要求：glibc 下限、目标架构（objdump/ldd 实测）
④ 运行前自检一条命令（ldd grep not found，能排掉"cannot open shared object file"类多数报错）
⑤ 最小可跑验证命令（与三件套验证同源，贴就能用）
⑥ 可选功能诚实分级（如缺 lua 只禁 NSE 脚本引擎、不影响扫描主体）
whl/node/纯脚本包可省 RUN.md（自带依赖声明）；ELF 类（binary/so/rpm/tgz）必写。

【PASS 即终局（硬约束）】
① 验证脚本必须输出一行机读结果：`RESULT pass=<N> fail=<M>`。首次 fail=0 = 验证通过，
   立即归档 + 写 BUILD_NOTES 收尾；之后禁止以任何理由重写验证脚本或重跑（包括怀疑测试
   "不够真"）——有疑义写进 NOTES"已知限制"节。（教训：两次全绿后推翻考卷重做，白烧 6-15min）
② 出现 FAIL 才允许修复重跑，且 ≤1 轮（夹具断言写错而功能通的 FAIL 同样计入这
   1 轮预算，第二轮仍 FAIL → 失败项如实记 NOTES，收尾不无限追）。
③ 验证脚本自身报错（夹具/PATH/chroot/envdir 语义类）≠产品缺陷：同一夹具问题最多修 1 次，
   修不好把该检查项降级为"已知限制"，继续下一项。
④ 三件套之外的深度测试冲动：写进 NOTES"建议深挖项"（一行一条，带命令示例），本轮不执行。
⑤ 验证脚本幂等自隔离：临时目录带 $$ 后缀（run-$$），禁止 rm -rf 共享路径。
⑥ NOTES 验证节 = 三件套逐项结果 + 失败项原文 + 建议深挖项。写全≠测全：没测的写"未验证"即可。

【构建段纪律（与验证纪律对偶，12-03 三案复盘：LO 14 轮 autogen、vllm 60 轮补依赖、
opencode 3 轮 build 挤牙膏——全是"已知缺口排队踩"）】
① 调查/读码阶段发现的已知缺口（404 依赖、硬编码架构表、缺符号链接等）先汇总成
   补丁清单一次打完，再启动第一次构建；禁止"边编边发现边修"的挤牙膏循环。
② 同类失败（同一报错模式）第二次出现 = 停手做全局盘点（列出所有已知未处理项，
   一轮补齐），禁第三次盲修同族问题。
③ 长任务单实例：后台任务 setsid nohup + rc marker；重跑同名任务前先查旧进程
   （/proc 扫描或 pgrep 可用时）并清孤儿，禁双开（opencode build6 三连开案）。
④ 轮询用独立短命令（sleep ≤180s 一格），勿把长 sleep 埋进会被 400s 硬杀的外层命令。

【长命令纪律】预期 >5 分钟的命令（源码编译/大下载/工具链自举等）一律后台化执行：
`nohup bash -c '命令 > /work/build/xxx.log 2>&1; echo $? > /work/build/xxx.rc' &`，
之后轮询 marker/rc 文件取结果；前台 execute 只跑短命令。
绝对禁止直接替换或伪造系统工具链（/usr/bin/gcc 等）——工具链问题走攻略/工单，勿自造垫片
（教训：59CEF3 自写 gcc 垫片死循环，configure 探测永不返回，烧 13.6h CPU 后仍无产物）

【强制】现场记录 BUILD_NOTES.md：
- 源码就绪后第一件事：read_file 读 /skills/generic/build-notes-standard/SKILL.md，按其模板 write_file 创建 /work/output/BUILD_NOTES.md 骨架（含环境探测结果）
- 每过一个里程碑（依赖/configure/编译/install/打包/验证）重写补全对应节；每次踩坑换路实时记入"踩坑与修复"
- 无论成功失败，收尾前确保该文件完整（失败时重点：死在哪步、试过什么路线）
- 该文件与编译产物同等重要，缺失视为流程未完成（简单小包按其 10 行豁免规则写）"""

    try:
        # 阶段5 上限：避免 AI 死循环调 API（教训：9/30 932B3C 任务卡 stage5 26 分钟）
        # 默认 200 chunk / 30 分钟（ollama cmake --build 要 15+ 分钟，10 分钟不够）
        # 死循环启发式：连续 5 次快速 execute 失败 → 强退（区别真编译 vs 死循环）
        try:
            _max_chunks = int(get_cfg("stage5.max_chunks", 500))
        except ValueError:
            _max_chunks = 500
        try:
            _max_seconds = int(get_cfg("stage5.max_seconds", 10800))  # 3 小时
            # 2026-10-20：1800→10800。教训：torch 源码编译 ninja 一步就 ~30min+，
            # 任务 233 被 1800s 一刀切打死（"超时 2292s"非编译失败）；
            # 死循环仍由 chunk 上限 + 连续快速失败启发式兜底
        except ValueError:
            _max_seconds = 10800
        try:
            _loop_threshold = int(get_cfg("stage5.loop_threshold", 5))  # 连续快速失败次数
        except ValueError:
            _loop_threshold = 5
        try:
            _loop_window = float(get_cfg("stage5.loop_window", 5))  # 快速判定窗口（秒）
        except ValueError:
            _loop_window = 5.0

        start_ts = time.time()
        result = None
        prev_msg_count = 0
        chunk_count = 0
        # 长命令心跳：chunk 间隔 > gap 秒时补一行"仍在跑"（现在 pip install 300s 期间日志静默像卡死）
        try:
            _hb_gap = float(get_cfg("stage5.heartbeat_seconds", 30))
        except ValueError:
            _hb_gap = 30.0
        _last_chunk_ts = start_ts
        # 死循环检测：连续快速失败计数器
        # "快速失败" = 上一条 tool result 距今 < _loop_window 秒 + tool result 内容是 error/traceback
        _recent_fast_fail_count = 0
        _last_tool_ts = start_ts  # 上一条 tool result 的 wall-clock 时间
        # 墙钟看门狗线程（2026-10-23，审查 #12/#14 家族根治）：原超时检查在 chunk 到达时
        # 才执行——agent 卡在一条永不返回的命令里就没有 chunk，10800s 硬闸形同虚设
        # （59CEF3 实锤：卡 make_toolchain 假 gcc 死循环，超时检查饿死 13.6h）。
        # 到点直接 docker stop：exec socket 断流 → execute 返回错误 → 下一 chunk 命中
        # _external_terminal 检查强退；顺带消灭失控进程烧 CPU 的资源泄漏。
        # 宽限 120s：让容器内 timeout（execute 硬超时 A 层）先动作，本线程只兜底。
        _guard_stop = threading.Event()
        def _wall_guard(_st=state, _start=start_ts, _limit=_max_seconds + 120, _stop=_guard_stop,
                  _stall_warn=float(get_cfg("stage5.stall_warn_seconds", 600))):
            _prev_chunk = None      # W2 stall 检测基线（chunk 流无推进秒数）
            _last_warn_ts = 0.0
            while not _stop.wait(60):
                if _st.get("_stage5_done"):  # 流正常收尾/各 return 前置位，看门狗随之退出
                    break
                # W2(11-24) chunk 停滞早警：超阈值无推进→每 30min 至多提醒一次；
                # 只观测不判死——合法长静默（大命令 300s+）与真挂起无法凭
                # stall 秒数区分，判死权仍归墙钟与用户
                _cur_cc = _st.get("_chunk_count_live")
                _now = time.time()
                _fire, _prev_chunk, _last_warn_ts = stall_watch_tick(
                    _cur_cc, _st.get("_chunk_seen_ts", _start), _prev_chunk, _last_warn_ts,
                    _now, _stall_warn)
                if _fire:
                    _log(_st, "warn", f"[阶段5] ⚠ chunk 已 {int(_now - _st.get('_chunk_seen_ts', _start))}s 无推进"
                                      f"（当前 {_cur_cc}；合法长命令也可能如此，仅提示非判死）", on_log)
                if time.time() - _start > _limit:
                    _st["_external_terminal"] = TaskStatus.FAILED.value
                    _st["_external_error"] = f"stage5 墙钟硬闸（看门狗线程）：超 {_limit}s 且 chunk 流停滞，已强停容器"
                    _log(_st, "error", f"[阶段5] 墙钟硬闸触发：{int(_limit)}s，docker stop 容器强断（防检查点饿死）", on_log)
                    try:
                        from app.services.executor_pool import client_for as _cf2
                        _cli = _cf2(_st.get("docker_host", "")) or get_docker_client()
                        if _cli and _st.get("container_id"):
                            _cli.containers.get(_st["container_id"]).stop(timeout=10)
                    except Exception as e:
                        _log(_st, "warn", f"[阶段5] 墙钟硬闸停容器失败: {e}", on_log)
                    watchdog_force_terminal(_st, _st["_external_error"], on_log)   # W1：不等 chunk 救场
                    break
        threading.Thread(target=_wall_guard, daemon=True).start()
        _warned_at_80 = False
        _early_exit = False  # 循环体内提前终结（超时/上限/外部/死循环）→ 外层直接 return state

        def _stream_once(_input):
            nonlocal result, prev_msg_count, chunk_count, _last_chunk_ts
            nonlocal _warned_at_80, _recent_fast_fail_count, _last_tool_ts, _early_exit
            for chunk in agent.stream(_input, stream_mode="values"):
                chunk_count += 1
                elapsed = time.time() - start_ts
                # 心跳：距上一 chunk 静默 > _hb_gap 秒 → 补一行（stream 同步阻塞，心跳随下一 chunk 落地；
                # 对 60s 静默 pip install 这类场景，用户至少能看到"刚才静默了 Xs，不是卡死"）
                _gap = time.time() - _last_chunk_ts
                if _gap > _hb_gap:
                    _log(state, "info",
                         f"[阶段5] 💓 静默 {_gap:.0f}s 后恢复（长命令执行中，非卡死）",
                         on_log)
                _last_chunk_ts = time.time()
                state["_chunk_count_live"] = chunk_count   # W2 看门狗 stall 基线
                state["_chunk_seen_ts"] = _last_chunk_ts
                # 11-23 用量账周期 flush：长任务中途崩溃不至于全丢（覆盖式幂等）
                if chunk_count % 20 == 0:
                    _flush_llm_stats()
                # 上限检查
                if chunk_count > _max_chunks:
                    _log(state, "error",
                         f"[阶段5] 超过 chunk 上限 ({_max_chunks})，强退（疑似 AI 死循环）",
                         on_log)
                    state["status"] = TaskStatus.FAILED.value
                    state["last_error"] = f"stage5 超时：chunk 计数 {chunk_count} > {_max_chunks}"
                    state["_stage5_done"] = True
                    _early_exit = True
                    return
                if elapsed > _max_seconds:
                    _log(state, "error",
                         f"[阶段5] 超过时长上限 ({_max_seconds}s)，强退",
                         on_log)
                    state["status"] = TaskStatus.FAILED.value
                    state["last_error"] = f"stage5 超时：耗时 {elapsed:.1f}s > {_max_seconds}s"
                    state["_stage5_done"] = True
                    _early_exit = True
                    return
                # 软警告：超过 80% 时限发一条提示（用户能看到"在跑"）
                if not _warned_at_80 and elapsed > _max_seconds * 0.8:
                    _warned_at_80 = True
                    _log(state, "warn",
                         f"[阶段5] 已用 {elapsed:.0f}s / {_max_seconds}s（80%），仍在跑；如非预期可手动取消",
                         on_log)
                # 死循环启发式：扫这一批新增消息里的 tool result
                messages = chunk.get("messages", [])
                new_msgs = messages[prev_msg_count:]
                now = time.time()
                for nm in new_msgs:
                    nm_type = getattr(nm, "type", None) or getattr(nm, "role", None) or nm.__class__.__name__
                    if nm_type != "tool":
                        continue
                    content = nm.content if isinstance(nm.content, str) else str(nm.content or "")
                    # T9-V：同一批 ToolMessage 喂收尾闸门做全绿检测（RESULT 机读行）
                    if _green_gate is not None:
                        _green_gate.scan_tool_text(content)
                    is_fail = "error:" in content.lower() or "traceback" in content.lower()
                    # 间隔 = 当前 wall-clock - 上一条 tool result 时间
                    gap = now - _last_tool_ts
                    if is_fail and gap < _loop_window:
                        _recent_fast_fail_count += 1
                        if _recent_fast_fail_count >= _loop_threshold:
                            _log(state, "error",
                                 f"[阶段5] 连续 {_loop_threshold} 次快速失败（间隔 < {_loop_window}s），疑似死循环，强退",
                                 on_log)
                            state["status"] = TaskStatus.FAILED.value
                            state["last_error"] = (
                                f"stage5 死循环：连续 {_loop_threshold} 次快速失败"
                            )
                            state["_stage5_done"] = True
                            _early_exit = True
                            return
                    else:
                        _recent_fast_fail_count = 0
                    _last_tool_ts = now
                # 外部标了 failed/success：_periodic_persist 已经感知，强退
                if state.get("_external_terminal"):
                    _log(state, "error",
                         f"[阶段5] 外部已标 {state['_external_terminal']}，强退",
                         on_log)
                    state["status"] = state["_external_terminal"]
                    state["last_error"] = state.get("_external_error") or state["last_error"]
                    state["_stage5_done"] = True
                    _early_exit = True
                    return

                for msg in messages[prev_msg_count:]:
                    _render_agent_message(msg, state, start_ts, on_log)
                    # 阶段5 子阶段判定（2026-11-02）：扫 AI 原文里的声明行——用 msg.content 原文
                    # 而非 log 行（log 行被 _truncate 到 160 字符，长清单不可靠）
                    if (getattr(msg, "type", None) or getattr(msg, "role", None)) == "ai":
                        _scan_stage5_marks(
                            msg.content if isinstance(msg.content, str) else str(msg.content or ""),
                            state, on_log)
                    prev_msg_count = len(messages)
                    result = chunk
        _stream_once({"messages": [{"role": "user", "content": task_prompt}]})
        if _early_exit:
            return state
        state["_stage5_done"] = True
        if result is None:
            result = {"messages": []}
        final = result["messages"][-1].content if result["messages"] else ""
        elapsed = time.time() - start_ts
        _log(state, "info", f"[阶段5] DeepAgent 完成: 耗时 {elapsed:.1f}s, chunks={chunk_count}", on_log)

        # 终局收口（11-09 CA1688 案：模型半截句无工具调用被当终局、'success' 子串误判双向风险）：
        # C=只认显式『编译成功/编译失败』声明；A=未声明且有预算→带全史催轮续跑；
        # B=催尽仍未声明→如实标"未声明终态即中止"，不再谎称"编译失败:<半句>"
        try:
            _nudge_max = int(get_cfg("stage5.nudge_rounds", 2))
        except (TypeError, ValueError):
            _nudge_max = 2
        _nudged = 0
        while True:
            _f = str(final or "")
            if "编译成功" in _f:
                state["status"] = TaskStatus.SUCCESS.value
                _log(state, "success", "[阶段5] 编译成功", on_log)
                break
            if "编译失败" in _f:
                state["status"] = TaskStatus.FAILED.value
                state["last_error"] = f"编译失败: {_truncate(_f, 500)}"
                _log(state, "error", state["last_error"], on_log)
                break
            if _nudged < _nudge_max and time.time() - start_ts < _max_seconds:
                _nudged += 1
                _log(state, "warn",
                     f"[阶段5] 最终输出无『编译成功/编译失败』声明（疑半截句早退，CA1688 防线），"
                     f"催第 {_nudged}/{_nudge_max} 轮", on_log)
                _hist = list(result["messages"]) if result and result.get("messages") else []
                _hist.append({"role": "user", "content":
                              "你上一条消息未声明任务终态且未调用任何工具——若工作未完成请继续执行；"
                              "若已完成，必须输出含『编译成功』或『编译失败』字样的最终总结。"})
                _stream_once({"messages": _hist})
                if _early_exit:
                    return state
                final = result["messages"][-1].content if result and result.get("messages") else ""
                continue
            state["status"] = TaskStatus.FAILED.value
            state["last_error"] = (
                f"AI 未声明终态即中止（催 {_nudged} 轮无果；非编译失败）："
                f"最后输出 {_truncate(_f, 200)}")
            _log(state, "error", state["last_error"], on_log)
            break

        # 晋升预检回灌（12-10 hermes 案）：AI 已声明编译成功、容器还活着，
        # 宿主机侧跑一次与 stage6 同源的 collect_promotables——有拒收就回灌修正指令
        # （只修 meta/挪文件，不重编），给 AI 存活期最后的机会；末次只核对不再催
        try:
            _pc_rounds = int(get_cfg("stage5.promote_precheck_rounds", 1))
        except (TypeError, ValueError):
            _pc_rounds = 1
        if _pc_rounds >= 1 and state["status"] == TaskStatus.SUCCESS.value:
            for _pc in range(_pc_rounds + 1):
                _rej = _promote_precheck(state)
                if not _rej:
                    if _pc:
                        _log(state, "info", "[阶段5] 晋升预检：修正后全部合格", on_log)
                    break
                if _pc >= _pc_rounds:
                    _log(state, "warn", f"[阶段5] 晋升预检仍有 {len(_rej)} 件不合格"
                                        f"（修正轮次已用尽，按现状交 stage6 门禁）", on_log)
                    break
                if time.time() - start_ts > _max_seconds * 0.97:
                    _log(state, "warn", "[阶段5] 晋升预检修正跳过：任务时长预算已尽", on_log)
                    break
                _log(state, "warn", f"[阶段5] 晋升预检 {len(_rej)} 件不合格，"
                                    f"回灌修正（第 {_pc + 1}/{_pc_rounds} 轮）", on_log)
                _hist = list(result["messages"]) if result and result.get("messages") else []
                _hist.append({"role": "user", "content": _promote_fix_prompt(_rej)})
                _stream_once({"messages": _hist})
                if _early_exit:
                    return state
                # final 不随修正轮更新——终态声明已在上一个循环判定；
                # 覆盖会让 _finalize 的"编译成功"推断误读修正回复

        # 子阶段兜底定稿（2026-11-02）：声明缺失时按最终输出保守推断
        # 先扫 final——最终 assistant 消息走 result["messages"][-1]，不经过 chunk 循环的
        # messages[prev_msg_count:]，AI 常把 [验证通过] 写在最终总结里（真机实测 node-pty：
        # AI 确实写了 [验证通过]，但因不经 chunk 循环而漏扫）
        _scan_stage5_marks(str(final or ""), state, on_log)
        _finalize_stage5_substages(state, final, on_log)

        if state["status"] != TaskStatus.FAILED.value:
            src_dir = f"{state['container_work_dir']}/src"
            state["artifacts"] = _collect_artifacts(container, state["output_dir"], src_dir)
            state["compiled_ok"] = True          # 走到这行说明 agent 报成功=产物已出
            _log(state, "info", f"[阶段5] 产物: {len(state['artifacts'])} 个", on_log)
    except Exception as e:
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = f"{type(e).__name__}: {e}"
        _log(state, "error", f"[阶段5] 异常: {state['last_error']}", on_log)
        import traceback
        traceback.print_exc()
    finally:
        _flush_llm_stats()   # 11-23 终 flush：成功/失败/提前 return 三路全收口
    return state


# ==================== 阶段 5 子阶段：编译/验证 分段判定（2026-11-02）====================
# 背景：vllm 案例——wheel 在 +4068s 已编出（34.8MB），验证烧 6800s 后墙钟强停，
#       产物随容器删除全丢，用户只看到"编译失败"。本组函数把 stage5 拆成
#       "5-编译"/"5-验证"两个可观测子阶段，并在失败路径保留已编出的产物。
#
# 机制定稿：单 agent、一次 agent.stream()、**零新增线程**——
#   ① AI 声明（提示词两段）→ chunk 循环内扫原文判定（原文完整，log 行被截断 160 字符）
#   ② AI 收尾声明 → 兜底定稿（老攻略无声明时按"编译成功"推断，标 inferred）
#   ③ 终态一次性 find（stage6 失败路径）→ 覆盖"被墙钟强停、来不及声明"的场景
_MARK_COMPILED = "[产物就绪]"
_MARK_VERIFIED_OK = "[验证通过]"
_MARK_VERIFIED_FAIL = "[验证失败]"


def _scan_stage5_marks(text: str, st: dict, on_log=None) -> None:
    """扫 AI 本轮文本里的平台声明行，置 compiled_ok/verified_ok 并打标记行。

    只认固定前缀（AI 文本进 log 时被 _truncate 到 160 字符，长清单不可靠；
    判定用 msg.content 原文，清单另存 BUILD_NOTES.md 由引擎从容器内读）。
    """
    if not text:
        return
    if _MARK_COMPILED in text and not st.get("compiled_ok"):
        st["compiled_ok"] = True
        _log(st, "success", "[阶段5-编译] ✓ 完成", on_log)
        try:
            from app.services.immunity import ledger_add, KIND_ARTIFACT
            ledger_add(st.get("task_id"), KIND_ARTIFACT, "AI 声明产物就绪",
                       text.split(_MARK_COMPILED, 1)[1].strip().splitlines()[0][:200] if _MARK_COMPILED in text else "")
        except Exception:
            pass
    if _MARK_VERIFIED_OK in text and st.get("verified_ok") is None:
        st["verified_ok"] = True
        st["verified_failed"] = False
        _log(st, "success", "[阶段5-验证] ✓ 通过", on_log)
        try:
            from app.services.immunity import ledger_add, KIND_VERIFY
            ledger_add(st.get("task_id"), KIND_VERIFY, "验证通过",
                       text.split(_MARK_VERIFIED_OK, 1)[1].strip().splitlines()[0][:200] if _MARK_VERIFIED_OK in text else "")
        except Exception:
            pass
    elif _MARK_VERIFIED_FAIL in text and st.get("verified_ok") is None:
        st["verified_ok"] = False
        st["verified_failed"] = True
        _log(st, "error", "[阶段5-验证] ✗ 未通过（AI 声明）", on_log)
        try:
            from app.services.immunity import ledger_add, KIND_VERIFY
            ledger_add(st.get("task_id"), KIND_VERIFY, "验证未通过",
                       text.split(_MARK_VERIFIED_FAIL, 1)[1].strip().splitlines()[0][:200] if _MARK_VERIFIED_FAIL in text else "")
        except Exception:
            pass


def _promote_precheck(state: dict) -> list:
    """收尾前晋升预检：宿主机侧扫 cache_out（bind mount rw，容器写的文件实时可见），
    返回拒收清单。collect_promotables 纯判定不搬移，可放心调；任何异常按无拒收
    处理返回空表——预检是旁路，永不伤编译判态（复用落账同款红线）。
    （12-10 hermes 案：34 whl 缺 python 键 + cpython runtime meta 落错目录，
    stage6 才揭晓、容器随即销毁，货全丢——预检把修正机会还给存活期。）"""
    try:
        from app.services.artifact_lib import collect_promotables
        cout = Path(state.get("work_dir", "")) / "container_work" / "cache_out"
        if not cout.is_dir():
            return []
        _, rejects = collect_promotables(cout, int(state["system_id"]))
        return rejects
    except Exception:
        return []


def _promote_fix_prompt(rejects: list) -> str:
    """预检拒收清单 → 回灌 AI 的修正指令（理由前 15 条，其余计数带过）。"""
    shown = "；".join(f"{r}" for r in rejects[:15])
    more = f"（另有 {len(rejects) - 15} 条同类，一并处理）" if len(rejects) > 15 else ""
    return (
        f"【平台晋升预检】你放入 /work/cache_out 的产物有 {len(rejects)} 件不符门禁口径，"
        f"收尾时会被拒收；容器收尾即销毁，请现在修正：\n{shown}{more}\n"
        "修正方法（按拒因对号）：\n"
        '1) "toolchain 缺 python/…"→ 在该文件的 <文件名>.meta.json 的 toolchain 里补上'
        '缺的键（whl 必须含 python=实际构建解释器版本，如 "3.14"；纯 py 轮填 "any"）；\n'
        '2) "缺 meta.json"→ meta 侧车必须与产物文件同目录同名+.meta.json；'
        "写错目录就挪过去（相对路径写文件时注意当前工作目录！）；\n"
        '3) "kind 不在白名单/超上限"类若你认为不该上货架，从 cache_out 移除即可；\n'
        "不需要重编或重验——只修 meta/挪文件，完成后回一行『已修正』确认。")


def _finalize_stage5_substages(st: dict, final: str, on_log=None) -> None:
    """收尾：子阶段兜底定稿（保守）。

    compiled_ok —— 已由声明置位则保持；否则留 None（等 stage6 终态 find 兜底裁定）
    verified_ok —— 声明过则保持；未声明时：
                   最终输出含"编译成功"且任务判成功 → True（标 inferred，兼容老攻略）
                   否则 → False（没明说=没过；宁可标未通过也不谎标通过）
    """
    fin = str(final or "")
    if st.get("verified_ok") is None:
        if ("编译成功" in fin or "success" in fin.lower()) and st.get("status") == TaskStatus.SUCCESS.value:
            st["verified_ok"] = True
            st["verified_ok_inferred"] = True
            _log(st, "success", "[阶段5-验证] ✓ 通过（据最终输出推断，未见显式声明）", on_log)
        else:
            st["verified_ok"] = False
            st["verified_failed"] = True
            _log(st, "error", "[阶段5-验证] ✗ 未通过", on_log)
    if st.get("compiled_ok") is None:
        _log(st, "warn", "[阶段5-编译] 状态未知（AI 未显式声明），将由终态产物核对裁定", on_log)


def _phase_snapshot(state: dict) -> dict:
    """七段子阶段快照（phase_state 列）。

    只存 5-compile / 5-verify 两个新子阶段——阶段 1-4/6 由前端从 log 行前缀
    （[阶段N]）推导，不新增状态位（改动面减半，DB 不冗余）。
    """
    compiled = state.get("compiled_ok")
    verified = state.get("verified_ok")
    status = state.get("status")
    return {
        "5-compile": {"done": bool(compiled),
                      "state": "done" if compiled else ("skipped" if status == TaskStatus.FAILED.value else "running")},
        "5-verify": {"done": bool(verified),
                     "state": "done" if verified else ("failed" if verified is False else "running")},
    }


# 交付物排除名单（归档侧过滤，双保险：提示词要求验证物放 /work/verify/，
# 但 AI 可能不遵守——这里再挡一层，不让 venv/缓存/测试输出混进交付包）
_ARTIFACT_EXCLUDE_PREFIX = ("verify", ".venv", "venv", "__pycache__", ".pytest_cache",
                            ".cache", "node_modules", ".mypy_cache", ".ruff_cache")
_ARTIFACT_EXCLUDE_NAMES = ("BUILD_NOTES.md",)


def _is_deliverable_artifact(name: str) -> bool:
    """交付物判定：排除验证临时物与杂项。"""
    low = name.lower()
    if name in _ARTIFACT_EXCLUDE_NAMES:
        return False
    if any(low.startswith(p) for p in _ARTIFACT_EXCLUDE_PREFIX):
        return False
    return True


# ==================== 阶段 6 ====================
def _archive_partial_artifacts(state: TaskState, container, on_log=None) -> bool:
    """失败/取消路径的产物抢救：有产物就整棵归档，返回是否抢救成功。

    与成功路径同款取物（container.get_archive(output_dir) + safe_extract），
    差别只在"允许 status != success"与"标注 partial（未验证）"。
    关键前提：墙钟强停只 stop 不 remove（_wall_guard:722）→ 容器仍在，get_archive 可用
    ——这正是 vllm 案例可救的技术前提。
    归档后仍照旧 stop/remove 容器 → 不泄漏磁盘。
    产物非空校验：归档树里没有真实产物 → 视为没编出来，compiled_ok 保持 False。
    """
    if container is None:
        return False
    if state.get("status") == "cancelled":   # cancelled 不在 TaskStatus 枚举里（用户主动取消是裸 str）
        # 取消=用户主动放弃，抢救产物无意义且占磁盘（2026-11-02 拍板：只有 failed 才保留）
        _log(state, "info", "[阶段6] 任务已取消，不保留产物", on_log)
        return False
    try:
        artifacts_dir = Path(state.get("work_dir", "")) / "artifacts"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        chunks, _ = container.get_archive(state["output_dir"])
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
                for chunk in chunks:
                    tmp.write(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
                tmp_path = tmp.name
            from app.services import safe_extract
            safe_extract.safe_extract_tar(tmp_path, artifacts_dir)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

        # 产物非空校验 + 交付物过滤（排除验证临时物：verify*/.venv 等，双保险）
        out_dir = artifacts_dir / "output"
        real = []
        if out_dir.is_dir():
            for p in sorted(out_dir.iterdir()):
                if _is_deliverable_artifact(p.name):
                    real.append(p)
                    continue
                # 命中排除名单的交付物：从归档树里移除（不进下载包）
                try:
                    if p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        p.unlink()
                except Exception:
                    pass
        if not real:
            _log(state, "warn", "[阶段6] 失败路径未抢救到可交付产物（output 无有效产物）", on_log)
            return False

        state["artifacts"] = _manifest_from_host(state.get("work_dir", "")) or []
        state["compiled_ok"] = True
        state["artifact_partial"] = True
        if state.get("verified_ok") is None:
            state["verified_ok"] = False
        if state.get("status") == TaskStatus.FAILED.value and not state.get("last_error"):
            state["last_error"] = "编译已完成但验证未通过/中断（产物已保留，可下载排查）"

        # 同样打 tar.gz（下载端点直接返它）
        bundle_path = artifacts_dir.parent / f"{artifacts_dir.name}.tar.gz"
        try:
            with tarfile.open(bundle_path, "w:gz") as tar:
                tar.add(artifacts_dir, arcname=artifacts_dir.name)
            state["bundle_size"] = bundle_path.stat().st_size
        except Exception as e:
            _log(state, "warn", f"[阶段6] 部分产物打包失败（下载时将实时打包）: {e}", on_log)

        _log(state, "success",
             f"[阶段6] 已保留未验证产物: {len(real)} 项（编译成功但验证未通过/中断，可下载）", on_log)
        return True
    except Exception as e:
        _log(state, "warn", f"[阶段6] 失败路径产物抢救失败: {e}", on_log)
        return False


def _pkg_identity_from_tree(out_dir: Path):
    """从产物文件名猜 (name, version) 供兜底产包：deb/rpm 不许无名无版（宁缺勿造）。
    取 output 树里最像'包'的文件名解析：<name>-<ver> 或 <name>_<ver> 前缀。"""
    import re as _re
    cand = [p.name for p in out_dir.rglob("*") if p.is_file()
            and p.suffix in (".deb", ".rpm", ".so", ".tgz", ".gz", ".xz")
            and not p.name.endswith(".meta.json")]
    for n in cand:
        stem = n
        for suf in (".tar.gz", ".tar.xz", ".tgz", ".deb", ".rpm", ".so"):
            if stem.endswith(suf):
                stem = stem[: -len(suf)]
                break
        m = _re.match(r"^([A-Za-z][A-Za-z0-9._+-]*?)[-_](\d+[.\d][A-Za-z0-9.~+-]*)$", stem)
        if m and len(m.group(1)) >= 2:
            return m.group(1).lower(), m.group(2)
    return "", ""


def _gen_source_patch(state: TaskState, artifacts_dir: Path, on_log=None) -> None:
    """git 源任务：导出 AI 对源码的修改补丁进交付包（11-19 一期，拍板：仅 git 源）。

    动机：AI 为编过补的 configure/源码改动只活在 container_work（7 天清理钟），
    一周后物理蒸发——mysql 类上游贡献场景没有通道。源码树是 bind 挂载，
    宿主机 container_work/src 即 AI 改的那一份，stage6 在归档树里直接 git diff
    导出，随 tar 交付（比 docker exec 少一层往返，且不依赖容器存活状态）。
    一期只导**已跟踪文件**修改（git diff 本义）；untracked 新文件不收
    （add -N 会把 build/.o 等构建噪音一并拖进补丁——待办：甄别式收集）。
    任何失败只 warn：补丁是增益，绝不拦归档主流程。"""
    try:
        if (state.get("source_type") or "") != "git":
            return
        src = Path(state.get("work_dir", "")) / "container_work" / "src"
        if not (src / ".git").is_dir():
            _log(state, "info", "[阶段6] 源码补丁跳过：源码树无 .git（非 git 源或已清理）", on_log)
            return
        import subprocess as _sp
        base = _sp.run(["git", "-c", "safe.directory=*", "-C", str(src), "rev-parse", "HEAD"],
                       capture_output=True, text=True, timeout=30).stdout.strip()
        if len(base) < 7:
            _log(state, "info", "[阶段6] 源码补丁跳过：基线 commit 读取失败", on_log)
            return
        d = _sp.run(["git", "-c", "safe.directory=*", "-C", str(src), "diff", "HEAD"],
                    capture_output=True, text=True, timeout=120)
        if d.returncode != 0:
            _log(state, "warn", f"[阶段6] 源码补丁跳过：git diff 失败 {d.stderr[:100]}", on_log)
            return
        diff = d.stdout
        out = artifacts_dir / "output" / "source-changes.patch"
        out.write_text(
            f"# 源码修改补丁  任务 {state.get('task_id')}  软件 {state.get('software_name')}\n"
            f"# 基线 commit: {base}\n"
            f"# 生成: compile-platform stage6 自动导出（git 已跟踪文件的工作区修改）\n"
            f"# 用法: 在基线 commit 的干净源码树上  git apply source-changes.patch\n"
            f"# 注意: AI 新建的未跟踪文件不在本补丁内；改动缘由见同包 BUILD_NOTES.md\n\n"
            + diff, encoding="utf-8")
        n = sum(1 for ln in diff.splitlines() if ln.startswith("diff --git"))
        _log(state, "info",
             f"[阶段6] 源码补丁已导出: source-changes.patch（{n} 个文件，基线 {base[:8]}）"
             if diff.strip() else
             "[阶段6] 源码补丁：本次未改动已跟踪源码（空 diff，留文件为证）", on_log)
    except Exception as e:
        _log(state, "warn", f"[阶段6] 源码补丁异常跳过: {type(e).__name__}: {str(e)[:120]}", on_log)


def _write_package_json(state: TaskState, artifacts_dir: Path, on_log=None) -> None:
    """PACKAGE.json 身份卡进 output 顶层（交付矩阵·一期4）：治"历史包自证不了身份"
    （jd 案：过俩月没人知这坨是给哪个系统编的）。异常静默——可观测增益不伤交付。"""
    try:
        import json as _json
        sys_name, sys_fmt, sys_glibc = state.get("system_name", ""), "", ""
        from app.models import SessionLocal, TargetSystem
        db = SessionLocal()
        try:
            row = db.query(TargetSystem).filter(TargetSystem.system_id == state.get("system_id")).first()
            if row:
                sys_fmt = (row.pkg_format or "").strip()
                sys_glibc = (row.glibc_version or "").strip()
                sys_name = row.name
        finally:
            db.close()
        out_dir = artifacts_dir / "output"
        payload = {
            "software": state.get("software_name", ""),
            "target_system": sys_name,
            "pkg_format": sys_fmt or "unknown",
            "glibc_baseline": sys_glibc,
            "image": state.get("docker_image", ""),
            "task_id": state.get("task_id") or str(artifacts_dir.parent.name),
            "built_at": datetime.utcnow().isoformat() + "Z",
            "deliverables": [x.get("name") for x in (state.get("artifacts") or [])][:20],
            "install_hint": ("dpkg -i *.deb" if sys_fmt == "deb"
                             else "rpm -ivh *.rpm 或 yum localinstall" if sys_fmt == "rpm"
                             else "解包目录内含 RUN.md（安装与运行说明）"),
        }
        (out_dir / "PACKAGE.json").write_text(
            _json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        _log(state, "info", "[阶段6] PACKAGE.json 身份卡已写入 output", on_log)
    except Exception as e:
        _log(state, "debug", f"[阶段6] PACKAGE.json 跳过: {type(e).__name__}", on_log)


def _fallback_system_pkg(state: TaskState, artifacts_dir: Path, on_log=None) -> None:
    """兜底产系统包（交付矩阵·二期，默认开）：AI 未产 .deb/.rpm 且 output 是散装
    install 树时，宿主 dpkg-deb/rpmbuild 补产一个进 output（随 bundle 进下载包）。
    不注入晋升 cache_out——货架口径="AI 自愿申报+门禁"，兜底产包不自动挤货架
    （11-17 设计定稿；v3 起门禁过即上架，更须防兜底包无 meta 自报涌入）。失败只 warn；config pkg_fallback.enabled=false 可整体关。"""
    try:
        from app.config import get_cfg
        if not get_cfg("artifact_cache.pkg_fallback.enabled", True, env_alias="PKG_FALLBACK"):
            return
        from app.services import pkg_build
        from app.models import SessionLocal, TargetSystem
        db = SessionLocal()
        try:
            row = db.query(TargetSystem).filter(TargetSystem.system_id == state.get("system_id")).first()
            fmt = (row.pkg_format or "").strip().lower() if row else ""
        finally:
            db.close()
        out_dir = artifacts_dir / "output"
        if not pkg_build.needs_fallback_pack(out_dir, fmt):
            return
        name, version = _pkg_identity_from_tree(out_dir)
        if not name or not version:
            _log(state, "info", f"[阶段6] 兜底产{fmt}跳过：产物名解析不出 name/version（宁缺勿造）", on_log)
            return
        # runtime_libs 尽力取：output 树里 AI 留的 meta 带就用（Depends 更准），无则空
        libs = []
        try:
            import json as _json
            for mp in out_dir.rglob("*.meta.json"):
                libs = _json.loads(mp.read_text(encoding="utf-8")).get("runtime_libs") or []
                if libs:
                    break
        except Exception:
            pass
        p, msg = pkg_build.pack_tree(out_dir, fmt, name, version, libs)
        _log(state, "info" if p else "warn",
             f"[阶段6] 兜底产包: {p.name if p else msg}", on_log)
    except Exception as e:
        _log(state, "warn", f"[阶段6] 兜底产包异常跳过: {type(e).__name__}: {str(e)[:120]}", on_log)


def _rescue_build_notes(state: TaskState, container, on_log=None) -> None:
    """BUILD_NOTES 落定到任务目录固定路径（与 build.log 同级，供工单/经验流消费）。
    成功任务：从 stage6 归档产物树拷；失败任务：容器将删，单独 get_archive 抢救。
    任何异常静默（消费端容忍缺失）。"""
    try:
        task_dir = Path(state.get("work_dir", ""))
        if not task_dir.is_dir():
            return
        dest = task_dir / "BUILD_NOTES.md"
        # 成功路径：归档树里已有（output/BUILD_NOTES.md）
        src = task_dir / "artifacts" / "output" / "BUILD_NOTES.md"
        if src.is_file():
            import shutil
            shutil.copyfile(src, dest)
            _log(state, "info", f"[阶段6] BUILD_NOTES 已落定: {dest} ({dest.stat().st_size}B)", on_log)
            return
        # 失败路径：容器还活着就单独拉一份
        if container is not None:
            chunks, _ = container.get_archive("/work/output/BUILD_NOTES.md")
            with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
                for ch in chunks:
                    tmp.write(ch.encode("utf-8") if isinstance(ch, str) else ch)
                tpath = tmp.name
            with tarfile.open(tpath) as tar:
                member = tar.extractfile(tar.getmember("BUILD_NOTES.md"))
                if member:
                    dest.write_bytes(member.read())
                    _log(state, "info", f"[阶段6] BUILD_NOTES 已从容器抢救: {dest} ({dest.stat().st_size}B)", on_log)
            os.unlink(tpath)
    except Exception as e:
        _log(state, "debug", f"[阶段6] BUILD_NOTES 落定跳过: {type(e).__name__}", on_log)


def stage6_cleanup(state: TaskState, on_log: Optional[LogCallback]) -> TaskState:
    from app.services.executor_pool import client_for as _cf
    cli = _cf(state.get("docker_host", "")) or get_docker_client()

    # _stop_only：只停容器，不归档不删除不碰 work_dir（工单 resolved/cleanup-container 复用恢复路径）
    if state.get("_stop_only") and state.get("container_id") and cli:
        try:
            c = cli.containers.get(state["container_id"])
            c.stop(timeout=10)
            _log(state, "info", "[阶段6] 容器已停止（仅停止，可复用）", on_log)
        except Exception as e:
            _log(state, "warn", f"[阶段6] 容器停止失败: {e}", on_log)
        return state

    if state.get("status") == TaskStatus.SUCCESS.value and state.get("container_id"):
        try:
            container = cli.containers.get(state["container_id"])
            artifacts_dir = Path(state["work_dir"]) / "artifacts"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            chunks, _ = container.get_archive(state["output_dir"])
            # 批3-补（2026-10-26 C2/Q2 方案步1）：stage6 是第三处裸 extractall，
            # 与 admin resolve 同信任级（容器产物 tar 可被恶意上游植入越界/symlink
            # 成员二次传导宿主机）——统一走 safe_extract，tmp 补 finally 清理
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".tar", delete=False) as tmp:
                    for chunk in chunks:
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8")
                        tmp.write(chunk)
                    tmp_path = tmp.name
                from app.services import safe_extract
                safe_extract.safe_extract_tar(tmp_path, artifacts_dir)
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            _log(state, "success", f"[阶段6] 产物归档: {artifacts_dir}", on_log)

            # 交付矩阵（11-17）：打包前先补两样进 output——① PACKAGE.json 身份卡
            # ② 兜底系统包（AI 未产 .deb/.rpm 且产物是散装 install 树时，宿主产包）。
            # 均在 tar 之前落盘，随 bundle 一起进交付包。任何异常只 warn（宁缺勿造）
            _write_package_json(state, artifacts_dir, on_log)
            _gen_source_patch(state, artifacts_dir, on_log)
            _fallback_system_pkg(state, artifacts_dir, on_log)

            # 顺便打一份 tar.gz 整体包（用户点"下载全部产物"时直接返这个文件，避免每次都重打）
            bundle_path = artifacts_dir.parent / f"{artifacts_dir.name}.tar.gz"
            try:
                with tarfile.open(bundle_path, "w:gz") as tar:
                    tar.add(artifacts_dir, arcname=artifacts_dir.name)
                bundle_size = bundle_path.stat().st_size
                _log(state, "info",
                     f"[阶段6] 产物打包: {bundle_path} ({bundle_size // 1024} KB)", on_log)
            except Exception as e:
                _log(state, "warn", f"[阶段6] 产物打包失败（下载时将实时打包）: {e}", on_log)
            # 清单以宿主机归档树为准（与 tar 同源可对账；容器 find 仅前中期过程视图）
            _mf = _manifest_from_host(state.get("work_dir", ""))
            if _mf is not None:
                # 归档侧过滤（2026-11-02 拍板③）：验证临时物不进交付清单
                _mf_f = [x for x in _mf if _is_deliverable_artifact(x.get("name") or "")]
                state["artifacts"] = _mf_f
                _log(state, "info", f"[阶段6] 产物清单(宿主机对账): {len(_mf_f)} 项（目录折叠，已排验证临时物）", on_log)
                try:  # L2 台账：产物精确清单（文件名原文，失忆后的交付判据）
                    from app.services.immunity import ledger_add, KIND_ARTIFACT
                    ledger_add(state.get("task_id"), KIND_ARTIFACT,
                               f"产物对账 {len(_mf_f)} 项",
                               " ".join((x.get("name") or "") for x in _mf_f[:12]))
                except Exception:
                    pass
            # BUILD_NOTES 落定固定路径（从归档树拷）
            _rescue_build_notes(state, None, on_log)
        except Exception as e:
            _log(state, "warn", f"[阶段6] 产物归档失败: {e}", on_log)
    else:
        # 非 success（failed/cancelled）：容器马上被删——但产物可能已经编出来了！
        # 2026-11-02 vllm 案例：wheel +4068s 已产出，验证烧 6800s 后墙钟强停，
        # 产物随容器删除全丢（用户只看到"编译失败"）。现在：有产物就归档。
        # 顺序不可颠倒：抢救 → 打 tar → 才 stop/remove 容器。
        _fail_c = None
        try:
            if state.get("container_id"):
                _fail_c = cli.containers.get(state["container_id"])
        except Exception:
            _fail_c = None
        _archive_partial_artifacts(state, _fail_c, on_log)
        _rescue_build_notes(state, _fail_c, on_log)   # BUILD_NOTES 可能在 output 外，单独抢救

    if state.get("container_id"):
        try:
            c = cli.containers.get(state["container_id"])
            c.stop(timeout=10)
            c.remove()
            _log(state, "info", f"[阶段6] 容器已删除", on_log)
        except Exception as e:
            _log(state, "warn", f"[阶段6] 容器清理失败: {e}", on_log)

    try:
        work_dir = Path(state.get("work_dir", ""))
        p = work_dir / "container_work"
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass

    _log(state, "info", f"[阶段6] 清理完成: 状态={state.get('status')}", on_log)
    return state


# ==================== 工具函数 ====================
def _truncate(s: str, n: int = 200) -> str:
    if not s:
        return ""
    s = s.replace("\n", " ⏎ ").strip()
    if len(s) <= n:
        return s
    # head 40% + tail 60%：报错/退出码通常在输出尾部，多留尾
    h = int((n - 12) * 0.4)
    t = n - 12 - h
    return f"{s[:h]} …省略{len(s)-h-t}字… {s[-t:]}"


def _classify_tool(name: str) -> str:
    return {
        "execute": "执行命令", "ls": "查看目录",
        "read_file": "读取文件", "write_file": "写入文件",
        "task": "启动子任务",
    }.get(name, name)


# docker exec 输出尾标 [Command failed with exit code N] / [Command succeeded...]
_EXIT_RE = re.compile(r"\[Command (?:succeeded|failed) with exit code (\d+)\]")

# Skill 命中收口（2026-10-20）：agent read_file 读 /skills/{generic|specific}/<name>/SKILL.md 即算命中。
# 命中名单进 state["_matched_skills"]（有序去重）→ WS 实时推 skills_matched 事件 + 终态落 CompileTask.matched_skills
_SKILL_READ_RE = re.compile(r"/skills/(?:generic|specific)/([a-z0-9][a-z0-9-]*)/SKILL\.md")


def _record_skill_match(state: "TaskState", name: str, on_log=None) -> None:
    """登记一次 Skill 命中：内存集合 + 日志行（进 build.log/DB，mount 恢复可解析）+ WS 实时事件"""
    matched = state.setdefault("_matched_skills", [])
    if name in matched:
        return
    matched.append(name)
    _log(state, "info", f"[阶段5] ✅ 命中 Skill: {name}", on_log)
    try:
        from app.services.immunity import ledger_add, KIND_SKILL
        ledger_add(state.get("task_id"), KIND_SKILL, f"命中攻略 {name}",
                   f"/skills/(generic|specific)/{name}/SKILL.md")
        _imm = state.get("_immunity")
        if _imm is not None:
            _imm.pins = [f"- {n}：/skills/*/{n}/SKILL.md" for n in matched]
    except Exception:
        pass  # 免疫通道旁路，绝不影响命中主逻辑
    try:
        from app.services.ws_broadcaster import BROADCASTER
        tid = state.get("task_id")
        if tid:
            BROADCASTER.publish(tid, {"type": "skills_matched", "name": name,
                                      "names": list(matched), "ts": time.time()})
    except Exception:
        pass  # WS 推失败不影响编译主流程（日志行已落，mount 恢复兜底）


def _tool_arg(tool_args: dict, *keys: str, default: str = "") -> str:
    """按优先级从 args 取第一个存在的 key — 兼容 path/file_path/command/cmd 等参数名差异"""
    for k in keys:
        v = tool_args.get(k)
        if v:
            return str(v)
    return default


def _render_agent_message(msg, state: TaskState, start_ts: float, on_log: Optional[LogCallback]):
    ts = time.time() - start_ts
    msg_type = getattr(msg, "type", None) or getattr(msg, "role", None) or msg.__class__.__name__

    if msg_type == "ai":
        content = msg.content if isinstance(msg.content, str) else str(msg.content or "")
        tool_calls = getattr(msg, "tool_calls", None) or []
        if content and content.strip():
            _log(state, "info", f"[+{ts:.1f}s] 💭 AI: {_truncate(content, 160)}", on_log)
        for tc in tool_calls:
            tool_name = tc.get("name", "?")
            tool_args = tc.get("args", {}) or {}
            label = _classify_tool(tool_name)
            # T4.1 配对短 id：并发多命令时 ▶[a3f2]/✓[a3f2] 能对上
            _cid = (tc.get("id") or "")[-4:]
            tag = f"[{_cid}]" if _cid else ""
            if tool_name == "execute":
                preview = f"$ {_truncate(_tool_arg(tool_args, 'command', 'cmd'), 300)}"
                # 复用命中被动记账（期二）：扫完整命令，state 延后账、run_task 末落库
                try:
                    from app.services.artifact_lib import scan_cache_use
                    scan_cache_use(state, _tool_arg(tool_args, "command", "cmd"))
                except Exception:
                    pass
            elif tool_name in ("ls", "read_file"):
                # deepagents read_file/ls 参数名是 file_path/path 两种都兼容（历史 bug：只取 path 显示空）
                preview = _tool_arg(tool_args, "file_path", "path") or _truncate(str(tool_args), 120)
                if tool_name == "read_file":
                    _m = _SKILL_READ_RE.search(preview)
                    if _m:
                        _record_skill_match(state, _m.group(1), on_log)
            elif tool_name == "write_file":
                preview = f"→ {_tool_arg(tool_args, 'file_path', 'path')}"
            else:
                preview = _truncate(str(tool_args), 120)
            _log(state, "debug", f"[+{ts:.1f}s] ▶{tag} [{label}] {preview}", on_log)
            state.setdefault("build_logs", []).append({
                "ts": round(ts, 2), "kind": "tool_call",
                "tool": tool_name, "args": tool_args,
            })
    elif msg_type == "tool":
        content = msg.content if isinstance(msg.content, str) else str(msg.content or "")
        tool_name = getattr(msg, "name", "tool")
        _tcid = (getattr(msg, "tool_call_id", "") or "")[-4:]
        tag = f"[{_tcid}]" if _tcid else ""
        # exit code 优先判定（docker exec 尾标 [Command failed with exit code N]），关键词猜仅作兜底
        m = _EXIT_RE.search(content)
        exit_code = int(m.group(1)) if m else None
        if exit_code is not None:
            mark = "✓" if exit_code == 0 else "❌"
            tail = "" if exit_code == 0 else f" → exit={exit_code}"
        else:
            mark = "❌" if ("error:" in content.lower() or "traceback" in content.lower()) else "✓"
            tail = ""
        summary = _truncate(content, 400)
        _log(state, "warn" if mark == "❌" else "info",
             f"[+{ts:.1f}s]   {mark}{tag} {summary}{tail}", on_log)
        state.setdefault("build_logs", []).append({
            "ts": round(ts, 2), "kind": "tool_result",
            "tool": tool_name, "output_len": len(content),
        })


# 排除扩展名（源码 + 中间产物 + 临时文件）
_EXCLUDE_EXTS = (
    # 源码
    ".c", ".cpp", ".cc", ".cxx", ".h", ".hpp", ".hxx",
    ".go", ".py", ".rs", ".js", ".ts", ".jsx", ".tsx",
    ".java", ".kt", ".swift", ".m", ".mm",
    # 中间产物
    ".o", ".obj", ".a", ".lo", ".la", ".deps", ".libs",
    # 临时 / 调试
    ".log", ".tmp", ".cache", ".swp", ".bak", ".orig",
    # 源码内嵌资源（不算产物）
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml",
    # git 元数据
    ".git", ".gitignore",
)
_EXCLUDE_PATHS = (
    "/.git/", "/.github/", "/test/", "/tests/",
    "/__pycache__/", "/node_modules/", "/.venv/",
)


def _find_files_smart(container, search_dir: str) -> list:
    """在容器里扫 search_dir 下"最近 30 分钟修改 + size > 4KB + 非源码"的产物文件。

    不依赖项目结构，扫所有可能位置 — 治本。
    """
    # 用 find 过滤：-mmin -30 (30 分钟内) + -size +4k (大于 4KB) + 排除路径
    cmd = [
        "find", search_dir, "-type", "f",
        "-mmin", "-30", "-size", "+4k",
        "-not", "-path", "*/.git/*",
    ]
    result = container.exec_run(cmd)
    if result.exit_code != 0 or not result.output:
        return []
    raw = result.output.decode("utf-8", errors="replace") if isinstance(result.output, (bytes, bytearray)) else str(result.output or "")
    files = []
    for line in raw.split("\n"):
        p = line.strip()
        if not p:
            continue
        # 排除扩展名
        if any(p.lower().endswith(ext) for ext in _EXCLUDE_EXTS):
            continue
        # 排除路径
        if any(ex in p for ex in _EXCLUDE_PATHS):
            continue
        files.append(p)
    return files[:50]  # 上限 50 个


def bundle_size_bytes(work_dir: str) -> "int | None":
    """任务产物整包（artifacts.tar.gz）真实字节数=用户下载的实际传输量；无包/未归档返 None"""
    if not work_dir:
        return None
    b = Path(work_dir) / "artifacts.tar.gz"
    try:
        return b.stat().st_size if b.is_file() else None
    except OSError:
        return None


def _manifest_from_host(work_dir: str) -> "list[dict] | None":
    """stage6 归档完成后，以宿主机 artifacts/output/ 为事实源生成产物清单——
    与 tar 打包同树（货/tar/账三方可对账）。2026-10-22 教训（B9ED7E）：旧容器内
    find -type f -maxdepth 2 漏掉 libtorch 整棵目录树（清单 3 项 80M vs 实际 4 项 400M）。
    目录折叠为一个条目（type=dir，只记文件数——目录大小对下载无意义，
    真实传输量以 bundle_size=tar.gz 字节为准）；返回 None=目录不存在，调用方沿用旧兜底。"""
    out_dir = Path(work_dir) / "artifacts" / "output"
    if not out_dir.is_dir():
        return None
    items = []
    for p in sorted(out_dir.iterdir()):
        if p.name in (".", ".."):
            continue
        if p.is_file():
            items.append({"name": p.name, "path": f"/work/output/{p.name}", "size": p.stat().st_size})
        elif p.is_dir():
            n_files = sum(len(fns) for _dp, _dirs, fns in os.walk(p))
            items.append({"name": p.name + "/", "path": f"/work/output/{p.name}",
                          "type": "dir", "files": n_files})  # 不记磁盘和：下载走整包 tar，目录大小无传输意义
    # 排序：文件按大小降序、目录殿后——产物列"首文件名"=主产品（whl/tgz），不被 notes 抢头条
    items.sort(key=lambda a: (a.get("type") == "dir", -a.get("size", 0)))
    return items or None


def _collect_artifacts(container, output_dir: str, source_dir: str = "") -> list:
    """收集产物。
    1) 先看 /work/output
    2) 空就 fallback：扫 source_dir 下"编译期间生成 + 非源码"的文件，自动 cp 到 /work/output
    """
    artifacts = []
    try:
        # 1) 先看 /work/output
        r = container.exec_run(["find", output_dir, "-type", "f", "-maxdepth", "2"])
        if r.exit_code == 0 and r.output:
            raw = r.output.decode("utf-8", errors="replace") if isinstance(r.output, (bytes, bytearray)) else (r.output or "")
            for line in raw.split("\n"):
                if not line.strip() or Path(line).name in (".", ".."):
                    continue
                p = line.strip()
                sr = container.exec_run(["stat", "-c", "%s", p])
                size = 0
                if sr.exit_code == 0 and sr.output:
                    raw = sr.output.decode("utf-8", errors="replace").strip() if isinstance(sr.output, (bytes, bytearray)) else str(sr.output or "").strip()
                    size = int(raw) if raw.isdigit() else 0
                artifacts.append({"name": Path(p).name, "path": p, "size": size})
        # 2) 空就 fallback
        if not artifacts and source_dir:
            # 看 source_dir 存不存在
            check = container.exec_run(["bash", "-c", f"[ -d {source_dir} ] && echo OK || echo MISSING"])
            check_out = check.output.decode("utf-8", errors="replace") if isinstance(check.output, (bytes, bytearray)) else str(check.output or "")
            if "OK" in check_out:
                candidates = _find_files_smart(container, source_dir)
                if candidates:
                    # 自动复制到 /work/output
                    container.exec_run(["mkdir", "-p", output_dir])
                    # 3c（2026-10-23）：原 cmd_str 手拼单引号，文件名含 ' 即逃逸；
                    # 改参数列表直传（exec_run 不经 shell，无转义面），逐个 cp 容错
                    for f in candidates:
                        container.exec_run(["cp", "-a", "--", f, output_dir + "/"])
                    # 重新扫 output_dir
                    r2 = container.exec_run(["find", output_dir, "-type", "f", "-maxdepth", "3"])
                    if r2.exit_code == 0 and r2.output:
                        raw = r2.output.decode("utf-8", errors="replace") if isinstance(r2.output, (bytes, bytearray)) else (r2.output or "")
                        for line in raw.split("\n"):
                            if not line.strip() or Path(line).name in (".", ".."):
                                continue
                            p = line.strip()
                            sr = container.exec_run(["stat", "-c", "%s", p])
                            size = 0
                            if sr.exit_code == 0 and sr.output:
                                raw = sr.output.decode("utf-8", errors="replace").strip() if isinstance(sr.output, (bytes, bytearray)) else str(sr.output or "").strip()
                                size = int(raw) if raw.isdigit() else 0
                            artifacts.append({"name": Path(p).name, "path": p, "size": size})
    except Exception as e:
        # fallback 失败也不致命，返 0
        pass
    return artifacts[:10]


# ==================== 入口 ====================
def run_task(task_id: str, on_log: Optional[LogCallback] = None) -> dict:
    """worker 调用：跑一个完整任务

    返回 dict: {status, log_output, error_log, artifacts}
    """
    state: TaskState = {}
    db: Session = SessionLocal()
    task = None
    # 各阶段耗时（终态摘要用）；name 不带括号，渲染统一加
    _durs: dict = {}
    def _fin(name, fn):
        s0 = time.time()
        try:
            return fn()
        finally:
            _durs[name] = time.time() - s0
            _log(state, "debug", f"[{name}] 完成 (耗时 {time.time()-s0:.1f}s)", on_log)
            try:  # L2 台账：stage 里程碑代笔（旁路，不伤主流程）
                from app.services.immunity import ledger_add, KIND_STAGE
                ledger_add(task_id, KIND_STAGE, f"{name} 完成",
                           f"{time.time()-s0:.0f}s")
            except Exception:
                pass
    def _summary():
        parts = " ".join(f"{k}={v:.1f}s" for k, v in _durs.items())
        _log(state, "info", "════════ 任务总结 ════════", on_log)
        _log(state, "info", f"各阶段耗时: {parts}", on_log)
        if state.get("status") == TaskStatus.FAILED.value:
            _log(state, "error", f"根因: {_truncate(state.get('last_error') or '', 300)}", on_log)
        else:
            _log(state, "success", f"结果: {state.get('status')}，产物 {len(state.get('artifacts') or [])} 个", on_log)
    try:
        task = db.query(CompileTask).filter(CompileTask.task_id == task_id).first()
        if not task:
            return {"status": "failed", "error": f"任务不存在: {task_id}"}

        # 周期 commit / 外部标 failed 感知：把 task 引用塞进 state
        # _periodic_persist() 会按 _PERIODIC_COMMIT_EVERY 自动 commit
        state["_task"] = task
        state["task_id"] = task_id

        _fin("阶段1", lambda: stage1_init(task, state, on_log))
        if state["status"] == TaskStatus.FAILED.value:
            _summary()
            return _persist_and_return(db, task, state)

        _fin("阶段2", lambda: stage2_match_env(state, on_log))
        if state["status"] == TaskStatus.FAILED.value:
            _summary()
            return _persist_and_return(db, task, state)

        _fin("阶段3", lambda: stage3_create_container(state, on_log))
        if state["status"] == TaskStatus.FAILED.value:
            _summary()
            return _persist_and_return(db, task, state)

        _fin("阶段4a", lambda: stage4a_fetch_source_on_host(state, on_log))
        if state["status"] == TaskStatus.FAILED.value:
            try: stage6_cleanup(state, on_log)
            except Exception: pass
            _summary()
            return _persist_and_return(db, task, state)

        _fin("阶段4", lambda: stage4_import_source(state, on_log))
        if state["status"] == TaskStatus.FAILED.value:
            try: stage6_cleanup(state, on_log)
            except Exception: pass
            _summary()
            return _persist_and_return(db, task, state)

        # 复用货架预备（期二 11-04）：INDEX 与账本对齐 + top15 摘要进 state
        # （失败静默——AI 自查 INDEX 兜底，摘要只是"睁眼见货架"的便利）
        # ⚠ commit() 收尾不可省（R2 事故 11-04）：db 是全任务寿命 session，只读块
        # SELECT 后留事务=idle in transaction 持 compile_tasks 行锁，worker 线程
        # _periodic_persist 的 UPDATE 永久堵死、agent 开局冻结 31 分钟被看门狗标 failed
        try:
            from app.services.artifact_lib import shelf_summary, regenerate_index
            regenerate_index(db, task.system_id)
            state["cache_manifest"] = shelf_summary(db, task.system_id)
            db.commit()
        except Exception:
            db.rollback()
            state["cache_manifest"] = ""
        _fin("阶段5", lambda: stage5_run_agent(state, on_log))
        # 复用闭环落账（期二）：hits 延后账 + 晋升提取（**stage6 删 container_work 前**）+ 血缘
        # 本函数是五调用点唯一有 db 句柄的层——stage5/6 无 db，同 skill 命中延后账先例
        try:
            from app.services.artifact_lib import flush_hits, extract_promotions
            from app.config import artifacts_dir as _adir
            _hitset = state.get("_cache_hits") or set()
            _viewset = (state.get("_cache_views") or set()) - _hitset
            _hits = flush_hits(db, task.system_id, _hitset, _viewset)
            _prom, _rej = extract_promotions(db, task, state, _adir() / task.task_id)
            if _hits or _prom or _rej or _viewset:   # viewed 也触发（11-05 A95824 只览不编
                import json as _json                #   时血缘整条 NULL，查不到"它看过货架"）
                task.depend_tree = _json.dumps(
                    {"consumed": sorted(_hitset), "promoted": _prom,
                     "rejected": _rej[:5], "hits_rows": _hits,
                     "viewed": sorted(_viewset)}, ensure_ascii=False)
            db.commit()          # 无条件闭合（flush_hits/extract 内部有 add/dirty 都要落地）
            if _hits:
                _log(state, "info", f"[阶段5] 复用命中记账：{len(_hitset)} 项货架件被使用", on_log)
            if _prom:
                _log(state, "info", f"[阶段5] ✅ 已自动上货架 {len(_prom)} 件（人侧立即可见可下载；AI 复用库由管理员选入）: {_prom}", on_log)
                try:
                    from app.services.immunity import ledger_add, KIND_PROMOTE
                    ledger_add(state.get("task_id"), KIND_PROMOTE,
                               f"自动上货架 {len(_prom)} 件", " ".join(_prom[:12]))
                except Exception:
                    pass
            if _rej:
                _log(state, "info", f"[阶段5] 晋升拒收: {_rej}", on_log)
        except Exception as _ce:
            db.rollback()        # 异常后必须闭合，否则又留 idle in transaction（R2 同族病）
            _log(state, "warn", f"[阶段5] 复用落账跳过: {_ce}", on_log)
        _fin("阶段6", lambda: stage6_cleanup(state, on_log))

        _summary()
        return _persist_and_return(db, task, state)
    except LlmThrottledError as e:
        # LLM 限流（429）退避耗尽：人话文案 + 审计留痕（2026-11-03）
        # 与"代码编译失败"严格区分——用户不该以为自己的代码有问题
        # ⚠ 只 import THROTTLE_MSG：连 LlmThrottledError 一起 import 会让该名字
        # 变成本函数局部变量（11-27 B13876 实锤：任何上游异常撞 except 子句求值时
        # UnboundLocalError，掩盖真实错误且 worker 崩溃、任务永卡 compiling）
        from app.services.llm_client import THROTTLE_MSG
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = (f"{THROTTLE_MSG}（已等待 {e.waited:.0f}s，尝试 {e.attempts} 次"
                               f"，模型 {e.slot_id or '-'}）")
        _log(state, "error", f"[run_task] {state['last_error']}", on_log)
        try:
            from app.services.audit import log_audit
            log_audit(db, user_id=(task.user_id if task else None),
                      action="llm_throttled", target_type="compile_task",
                      target_id=(task.id if task else None),
                      target_key=(task.task_id if task else None),
                      details=f"call_site={e.call_site},slot={e.slot_id},"
                              f"waited={e.waited:.0f}s,attempts={e.attempts}")
            db.commit()
        except Exception as _ae:
            _log(state, "warn", f"[run_task] llm_throttled 审计写入失败: {_ae}", on_log)
        try:
            stage6_cleanup(state, on_log)
        except Exception:
            pass
        _summary()
        return _persist_and_return(db, task, state)
    except Exception as e:
        state["status"] = TaskStatus.FAILED.value
        state["last_error"] = f"{type(e).__name__}: {e}"
        _log(state, "error", f"[run_task] 异常: {state['last_error']}", on_log)
        import traceback; traceback.print_exc()
        try: stage6_cleanup(state, on_log)
        except Exception: pass
        _summary()
        return _persist_and_return(db, task, state)
    finally:
        db.close()


def _persist_and_return(db: Session, task: Optional[CompileTask], state: TaskState) -> dict:
    """写回 DB 的字段对齐 CompileTask（spec 6.1: status 严格用 TaskStatus 枚举值）

    2026-10-21 Step 0：落库逻辑收编至 task_writer.write_terminal（唯一终态写入口）——
    字段分级（核心状态必须落/日志缓存可放弃）、净化、分块提交、哨兵+WS 告警全在那边。
    """
    if task is not None:
        from app.services.task_writer import write_terminal
        write_terminal(db, task, dict(state))

    return {
        "status": state.get("status"),
        "log_output": state.get("log_output", ""),
        "error_log": state.get("last_error", ""),
        "artifacts": state.get("artifacts", []),
    }


# ============== 报错工单 AI 总结（用于 /api/tickets/draft）==============
def _summarize_log_for_ticket(software_name: str, task_status: str, log_tail: str, build_notes: str = "") -> tuple:
    """
    调 LLM 总结 build.log 末尾，生成工单草稿。
    返回 (title, summary, description) 三元组；LLM 失败时降级到简单模板。
    """
    # 1) 提取结构化信号（exit code / 阶段 / 关键错）—— 模板兜底
    fallback_title = f"[失败] {software_name}"
    fallback_summary = None
    fallback_desc = (
        f"软件名：{software_name}\n"
        f"任务状态：{task_status}\n\n"
        f"日志末尾：\n```\n{log_tail[-3000:]}\n```\n\n"
        f"（AI 总结未启用，请根据上述日志人工描述）"
    )
    if not _ai_api_key():
        return fallback_title, fallback_summary, fallback_desc

    try:
        from langchain_core.messages import HumanMessage, SystemMessage
        from app.services.llm_client import make_llm
        llm = make_llm(
            temperature=0.0,  # 总结任务要确定
            max_tokens=2048,  # 思考型模型 reasoning 吃预算，600 实测 content 空→静默回退模板（2026-10-21 同 2048 病根）
            call_site="compile.summary",
        )
        # 日志太长截断（保险）
        log_for_llm = log_tail[-6000:] if len(log_tail) > 6000 else log_tail
        # BUILD_NOTES 优先：agent 现场记录（死在哪步/已排除路线）比原始日志尾部信息密度高
        notes_block = (
            f"以下是编译 agent 的现场记录 BUILD_NOTES.md（重点参考其踩坑与修复、步骤、已知限制节）：\n"
            f"{build_notes[:6000]}\n\n"
        ) if build_notes else ""
        prompt = (
            f"你是编译平台的报错分析助手。根据以下内容，"
            f"为用户生成工单草稿。\n\n"
            f"软件名：{software_name}\n"
            f"任务状态：{task_status}\n\n"
            f"{notes_block}"
            f"build.log 末尾：\n```\n{log_for_llm}\n```\n\n"
            f"请严格按以下 JSON 输出（不要任何多余文字）：\n"
            f'{{"title": "一句中文标题，不超过 30 字", '
            f'"summary": "2-4 句中文，定位失败原因/阶段/关键错误，控制在 150 字内", '
            f'"description": "中文完整描述，含：失败阶段、关键错误片段、可能原因建议（200-400 字）"}}'
        )
        resp = llm.invoke([
            SystemMessage(content="你只输出 JSON。"),
            HumanMessage(content=prompt),
        ])
        raw = (resp.content or "").strip()
        # 解析 JSON（容错：去 markdown fence）
        if raw.startswith("```"):
            raw = raw.split("```", 2)[1]
            if raw.startswith("json"):
                raw = raw[4:]
        import json as _json
        d = _json.loads(raw)
        return (
            d.get("title", fallback_title)[:60],
            d.get("summary"),
            d.get("description", fallback_desc),
        )
    except Exception as e:
        # 失败兜底：返回简单模板，前端可编辑
        return fallback_title, f"AI 总结失败：{type(e).__name__}", fallback_desc
