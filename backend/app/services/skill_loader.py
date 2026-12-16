"""Skill 经验库自动发现 + 磁盘同步

扫描 compile-platform/skills/ 目录，返回 DeepAgents SkillsMiddleware
所需的容器内 source 路径列表。

约定（与 DeepAgents 期望一致）：
- 每个 SKILL.md 是子目录里的一个 skill
- source 路径 = SKILL.md 的祖父目录（即 source/<skill>/SKILL.md）
- 加新 skill：直接新建子目录 + 写 SKILL.md，**不用改代码**重启即生效

容器内挂载方式（由 compile_engine 调用）：
  宿主机 {SKILLS_DIR_HOST} → 容器 {SKILLS_DIR_CONTAINER} (ro)

写盘约束（write_skill_to_disk / remove_skill_from_disk）：
- skill_name 必须匹配 ^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$（DeepAgents spec）
- 真实路径必须落在 SKILLS_DIR_HOST 下，防 symlink/path traversal 逃逸
- 原子写：先写 .tmp 再 os.replace
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session
    from app.models import Experience, ExperienceStatus

logger = logging.getLogger(__name__)

# 宿主机路径（指向 compile-platform/skills/）
# compile-platform 仓库根目录结构：backend/app/services/skill_loader.py
# skills 在仓库根目录，所以往上跳两级
SKILLS_DIR_HOST = Path(__file__).resolve().parents[3] / "skills"

# 容器内挂载点（在 stage3 / stage5 创建容器时挂载）
SKILLS_DIR_CONTAINER = "/skills"

# DeepAgents spec: lowercase alphanumeric + hyphens, 1-64 chars
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}[a-z0-9]$")
_VALID_TYPES = {"generic", "specific"}


def _validate_skill_name(name: str) -> str:
    """校验 skill_name，返回原值；非法直接 raise ValueError"""
    if not isinstance(name, str) or not _SKILL_NAME_RE.match(name):
        raise ValueError(
            f"skill_name 不合法: {name!r}（须匹配 ^[a-z0-9][a-z0-9-]{{0,62}}[a-z0-9]$）"
        )
    return name


def _validate_type(skill_type: str) -> str:
    if skill_type not in _VALID_TYPES:
        raise ValueError(f"skill_type 不合法: {skill_type!r}（须为 generic/specific）")
    return skill_type


def _resolve_skill_dir(skill_type: str, skill_name: str) -> Path:
    """组装安全路径，并校验真实位置仍落在 SKILLS_DIR_HOST 下

    防 symlink / .. 逃逸：resolve() 后用 is_relative_to 判定
    """
    _validate_type(skill_type)
    _validate_skill_name(skill_name)

    # Path.joinpath 已用 _validate_skill_name 锁住非法字符；再 .resolve 解析 .. 和 symlink
    skill_dir = (SKILLS_DIR_HOST / skill_type / skill_name).resolve()
    skills_root = SKILLS_DIR_HOST.resolve()
    try:
        skill_dir.relative_to(skills_root)
    except ValueError as e:
        raise ValueError(f"skill 路径逃逸 SKILLS_DIR_HOST: {skill_dir}") from e
    return skill_dir


def discover_skill_sources(host_root: Path = None, container_root: str = None) -> list[str]:
    """扫描 skills/ 目录，返回 DeepAgents sources 格式的容器内路径列表

    排序规则：字母序（保证 later-wins 语义稳定）
    """
    host_root = host_root or SKILLS_DIR_HOST
    container_root = container_root or SKILLS_DIR_CONTAINER

    if not host_root.exists():
        return []

    sources = {
        skill_md.parent.parent.relative_to(host_root)
        for skill_md in host_root.rglob("SKILL.md")
    }
    return [f"{container_root}/{s.as_posix()}" for s in sorted(sources)]


def get_skills_paths() -> list[str]:
    """每次调用都重新扫描（替代旧的 module-level cache）

    approve/update/delete skill 后调用一次即可热生效
    性能：rglob 几个文件 < 5ms，可忽略

    ⚠ 返回【层目录】(generic/specific)不是单篇路径——既有契约：
    DeepAgents SkillsMiddleware 经 backend.ls 从 source 根【递归】
    发现 SKILL.md，29 篇全在视野内；日志 skills=N 的 N=source 数
    （11-27 实证，勿误读为篇数）。按系统过滤闸=DockerBackend.ls 的
    skill_excl 剔除式（本模块 skill_exclusion_paths 供路径）。
    """
    return discover_skill_sources()


def skill_exclusion_paths(system_id, container_root: "str | None" = None) -> list[str]:
    """按目标系统算【应剔除】的 skill 目录容器路径（§九方案 a，11-27）。

    语义：篇的 DB system_ids 非空 ∧ 不含本系统 → 剔除；
    空数组=通用放行；DB 无行（磁盘新篇未 reconcile）放行——
    闸门失效模式只允许"经验少一条"，不允许错注入/误杀。
    system_id 空/非法 → [] （=不过滤，工单/问答台走这路）。
    返回容器路径（DeepAgents 的 ls 世界）；DockerBackend.ls 按
    祖先匹配剔除，被剔篇连目录条目都不给 agent。"""
    if system_id is None or str(system_id).strip() == "":
        return []
    try:
        sid = int(system_id)
    except (TypeError, ValueError):
        return []
    from app.models import SessionLocal, Skill
    excl = []
    cr = container_root or SKILLS_DIR_CONTAINER
    pdb = SessionLocal()
    try:
        # 12-15 修：禁用开关此前是摆设（两条裁决通道都只滤 deleted_at）——
        # is_active=False 必须与 UI"已禁用"语义对齐：全系统不可见
        for sk in pdb.query(Skill).filter(Skill.deleted_at.is_(None),
                                          Skill.is_active.is_(True)).all():
            # 12-04 丙案：与视图构建同一裁决（_ids_allows），
            # 避免两处语义漂移（旧版把 'all' 混排名单误读为枚举）
            if not _ids_allows(str(sk.system_ids or ""), sid):
                excl.append(f"{cr}/{sk.type}/{sk.name}")
        # 12-15 修：禁用篇全系统剔除（上面的查询已滤掉禁用行，
        # 单查一次补进剔除名单——否则禁用篇从裁决面消失=反而放行）
        for sk in pdb.query(Skill).filter(Skill.deleted_at.is_(None),
                                          Skill.is_active.is_(False)).all():
            excl.append(f"{cr}/{sk.type}/{sk.name}")
    finally:
        pdb.close()
    return excl


# ==================== per-system 技能视图（12-04 甲案） ====================
# 背景：整树 bind + ls 投影闸 = shell 旁路物理失明失败（T-…6479FE 案）。
# 治法：建容器前按 system_id 裁一棵物理视图树，bind 源=视图——
# 不可见篇在容器里【不存在】，grep/cat 也翻不出来。
# 语义（与 skill_exclusion_paths 闸同源）：
#   空清单 = 全部系统适用（含未来新建——丙案：generic 层清空，
#   新系统不再被显式枚举名单排除在外）；"all" 字符串同义宽容。
#   DB 无行（磁盘新篇未 reconcile）放行——失效模式只许"少一条"。
#   system_id 非法/为空 → 返回全树（工单/问答台路径不变）。
SKILLS_VIEWS_DIR = SKILLS_DIR_HOST.parent / "skills-views"


def _ids_allows(raw: str, sid: int) -> bool:
    """system_ids 列值 → 本系统是否可见（空/含 all = 可见）"""
    try:
        ids = json.loads(raw) if raw else []
    except ValueError:
        ids = []
    if not isinstance(ids, list) or not ids:
        return True
    if any(str(x).strip().lower() == "all" for x in ids):
        return True
    return any(str(x) == str(sid) for x in ids)


def _visible_skill_dirs(system_id, pdb) -> "set[tuple[str, str]] | None":
    """磁盘为准枚举 (type, name)；DB 行裁决可见性。
    返回 None = 不过滤（无效 system_id，调用方挂全树）。"""
    from app.models import Skill
    if system_id is None or str(system_id).strip() == "":
        return None
    try:
        sid = int(system_id)
    except (TypeError, ValueError):
        return None
    db_rows = {str(sk.name): str(sk.system_ids or "")
               for sk in pdb.query(Skill).filter(Skill.deleted_at.is_(None),
                                                 Skill.is_active.is_(True)).all()}
    # 12-15 修：禁用篇即使磁盘有目录也不进视图（无行=放行的旧语义
    # 会把禁用篇误放——显式黑名单压过放行）
    disabled = {str(sk.name) for sk in pdb.query(Skill).filter(
        Skill.deleted_at.is_(None), Skill.is_active.is_(False)).all()}
    vis = set()
    for layer in ("generic", "specific"):
        d = SKILLS_DIR_HOST / layer
        if not d.is_dir():
            continue
        for sd in d.iterdir():
            if not (sd.is_dir() and (sd / "SKILL.md").is_file()):
                continue
            if sd.name in disabled:
                continue
            raw = db_rows.get(sd.name)
            if raw is None or _ids_allows(raw, sid):   # 无行=放行
                vis.add((layer, sd.name))
    return vis


def ensure_skill_view(system_id) -> Path:
    """按系统取（或懒建）物理视图目录，返回 bind 源路径。
    版本目录 = <views>/<sid>/<fp16>/，指纹涵盖可见集+内容 mtime；
    变更开新版本而非改写旧目录——在跑容器的 bind（旧 inode）不受扰。
    构建失败 → 回退全树（宁泄漏不拦路，闸层仍双保险）。"""
    from app.models import SessionLocal
    if not SKILLS_DIR_HOST.exists():
        return SKILLS_DIR_HOST
    import hashlib
    pdb = SessionLocal()
    try:
        vis = _visible_skill_dirs(system_id, pdb)
        if vis is None:
            return SKILLS_DIR_HOST
        h = hashlib.md5()
        for layer, name in sorted(vis):
            mt = (SKILLS_DIR_HOST / layer / name / "SKILL.md").stat().st_mtime_ns
            h.update(f"{layer}/{name}:{mt}\n".encode())
        fp = h.hexdigest()[:16]
        view = SKILLS_VIEWS_DIR / str(int(system_id)) / fp
        if (view / ".built").is_file():
            return view
        view.parent.mkdir(parents=True, exist_ok=True)
        tmp = view.with_name(view.name + ".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        for layer, name in sorted(vis):
            (tmp / layer).mkdir(parents=True, exist_ok=True)
            shutil.copytree(SKILLS_DIR_HOST / layer / name, tmp / layer / name)
        for layer in ("generic", "specific"):   # 空层也建目录（bind 契约）
            (tmp / layer).mkdir(exist_ok=True)
        (tmp / ".built").write_text(datetime.now().isoformat())
        if view.exists():
            shutil.rmtree(view, ignore_errors=True)
        os.replace(tmp, view)
        # 轻量 GC：每系统最多留 3 版（在跑容器可能还bind着旧版）
        vers = sorted((d for d in view.parent.iterdir() if d.is_dir()),
                      key=lambda d: d.stat().st_mtime, reverse=True)
        for old in vers[3:]:
            shutil.rmtree(old, ignore_errors=True)
        logger.info("skill view 就绪 system=%s 可见%d篇 fp=%s", system_id, len(vis), fp)
        return view
    except Exception as e:
        logger.warning("skill view 构建失败(%s)，回退全树挂载", e)
        return SKILLS_DIR_HOST
    finally:
        pdb.close()


def write_skill_to_disk(skill_type: str, skill_name: str, content: str,
                        version: str | None = None) -> Path:
    """把 SKILL.md 写到磁盘，返回写入的文件路径

    - 自动 mkdir -p
    - 原子写：先写 SKILL.md.tmp 再 os.replace
    - 文件头加一行注释 `# version: <version>`（如有）便于追溯
    - 失败时抛 RuntimeError（含原始错误）
    """
    skill_dir = _resolve_skill_dir(skill_type, skill_name)
    target = skill_dir / "SKILL.md"
    tmp = skill_dir / "SKILL.md.tmp"

    body = content or ""
    # 注意：不能在 SKILL.md 前面加任何 header（即使 # 注释或 HTML 注释），
    # DeepAgents SkillsMiddleware 用 ^---\s*\n 匹配 frontmatter 起点，
    # 任何前置字符都会让 frontmatter 解析失败、skill 被 skip
    # version 信息从 DB skills.version 字段查；如要写到文件，append 到 frontmatter 内

    try:
        # mkdir 纳入 try：目标路径被普通文件占据时 FileExistsError(OSError) 也走统一 RuntimeError
        skill_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)
    except Exception as e:
        # 清理 tmp 残留
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass
        raise RuntimeError(f"写 SKILL.md 失败 ({skill_dir}): {type(e).__name__}: {e}") from e
    return target


def read_skill_from_disk(skill_type: str, skill_name: str) -> "str | None":
    """T9批1: 写盘前快照旧内容，供 commit 失败时恢复（None=此前不存在）。"""
    try:
        p = _resolve_skill_dir(skill_type, skill_name) / "SKILL.md"
        return p.read_text(encoding="utf-8") if p.exists() else None
    except Exception:
        return None


def remove_skill_from_disk(skill_type: str, skill_name: str) -> bool:
    """删除磁盘上的 skill 目录，返回是否真有删除动作

    不存在视为 False（幂等），但不报错
    """
    skill_dir = _resolve_skill_dir(skill_type, skill_name)
    if not skill_dir.exists():
        return False
    try:
        shutil.rmtree(skill_dir)
    except Exception as e:
        raise RuntimeError(f"删 skill 目录失败 ({skill_dir}): {type(e).__name__}: {e}") from e
    return True


# 向后兼容：保留旧名 SKILLS_PATHS 但改为「首次调用时计算」
# 注意：旧代码 `from skill_loader import SKILLS_PATHS` 仍能拿到一个 list（启动时的快照），
# 但 stage5 启动会重新调 get_skills_paths() 拿最新。详见 compile_engine 改造。
SKILLS_PATHS: list[str] = get_skills_paths()


# ==================== Reconcile（磁盘 → DB 同步）====================
# 设计：磁盘是 source of truth，DB 是 derived cache。
# 触发方式：前端进入 SkillLib 页面时调一次 /admin/skills/reconcile。
# 2 状态机：
#   - disk_only : 磁盘有，DB 没有 → 插入 DB（source='admin'）
#   - db_only   : DB 有，磁盘没  → 删 DB 行（磁盘删了，留 DB 没意义）
# 不做 hash 比对 → admin 编辑保存会先写盘后写 DB，永远不会 drift。
# 如果有人手改磁盘文件，下次进页面会被覆盖（接受此取舍）。

def reconcile_all(db: "Session", *, dry_run: bool = False) -> dict:
    """2 状态 reconcile。返回变更计数。"""
    from app.models import Skill, Experience, ExperienceStatus

    # 1. 扫磁盘：拿到所有 (type, name) 集合
    disk_keys: set[tuple[str, str]] = set()
    if SKILLS_DIR_HOST.exists():
        for skill_md in SKILLS_DIR_HOST.rglob("SKILL.md"):
            rel = skill_md.relative_to(SKILLS_DIR_HOST)
            parts = rel.parts
            if len(parts) != 3 or parts[0] not in ("generic", "specific"):
                continue
            disk_keys.add((parts[0], parts[1]))

    # 2. 扫 DB
    db_skills: dict[tuple[str, str], Skill] = {}
    for s in db.query(Skill).all():
        db_skills[(str(s.type), str(s.name))] = s

    disk_only_keys = disk_keys - set(db_skills.keys())
    db_only_keys = set(db_skills.keys()) - disk_keys

    # 第三态 mismatch（11-09）：两边都有但内容不一致——典型来源是 git pull 更新了磁盘
    # 而 DB 备份还是旧文（models 注释既定"磁盘为准"）。reconcile 只检测上报，
    # 绝不动手：覆盖 DB 是写操作，由管理页【从磁盘同步】按钮（sync_disk_content）显式触发。
    mismatch = []
    for key in sorted(disk_keys & set(db_skills.keys())):
        skill_type, skill_name = key
        try:
            disk_body = (SKILLS_DIR_HOST / skill_type / skill_name / "SKILL.md").read_text(encoding="utf-8")
        except OSError:
            continue
        db_body = db_skills[key].skill_content
        if (db_body or "").strip() != disk_body.strip():
            mismatch.append(skill_name)

    stats = {
        "disk_only": 0,
        "db_only": 0,
        "mismatch": len(mismatch),
        "mismatch_names": mismatch,
        "total_disks": len(disk_keys),
        "total_dbs": len(db_skills),
    }

    # 3. disk_only：插入 DB
    for key in disk_only_keys:
        skill_type, skill_name = key
        try:
            content = (SKILLS_DIR_HOST / skill_type / skill_name / "SKILL.md").read_text(encoding="utf-8")
            if dry_run:
                stats["disk_only"] += 1
                continue
            description = _parse_frontmatter_description(content)
            db.add(Skill(
                name=skill_name,
                type=skill_type,
                description=description,
                system_ids=json.dumps([]),
                version=None,
                skill_content=content,
                source="admin",  # 磁盘导入 = admin 行为
            ))
            db.commit()
            logger.info("[reconcile] disk_only → insert %s/%s", skill_type, skill_name)
            stats["disk_only"] += 1
        except Exception as e:
            db.rollback()
            logger.warning("[reconcile] disk_only 插入失败 %s/%s: %s", skill_type, skill_name, e)

    # 4. db_only：磁盘没有的 Skill 行 DB 硬删（删 = 真删）
    # 注：这里的 DB 行清理等同于手动 DELETE /skills/{id} 路径 — 同步级联清 Experience
    for key in db_only_keys:
        skill_type, skill_name = key
        try:
            skill = db_skills[key]
            if not dry_run:
                # 级联清关联 approved/synced Experience 行
                related_exps = db.query(Experience).filter(
                    Experience.skill_name == skill.name,
                    Experience.status.in_([ExperienceStatus.APPROVED.value, ExperienceStatus.SYNCED.value]),
                ).all()
                for e in related_exps:
                    db.delete(e)
                db.delete(skill)
                db.commit()
            logger.info("[reconcile] db_only → delete %s/%s", skill_type, skill_name)
            stats["db_only"] += 1
        except Exception as e:
            db.rollback()
            logger.warning("[reconcile] db_only 删除失败 %s/%s: %s", skill_type, skill_name, e)

    return stats


def sync_disk_content(db) -> dict:
    """【从磁盘同步】按钮后端：对 reconcile 认定的 mismatch 行，把磁盘 SKILL.md
    刷进 DB（skill_content + description 重析）。只覆盖两边都存在且内容不一致的行——
    disk_only 归 reconcile 插入、db_only 归 reconcile 删除，本函数不越权。
    磁盘是权威源（models 注释既定）；调用方负责审计。返回 {synced:[names]}。"""
    from app.models import Skill
    stats = {"synced": []}
    for s in db.query(Skill).filter(Skill.deleted_at.is_(None)).all() if hasattr(Skill, "deleted_at") else db.query(Skill).all():
        p = SKILLS_DIR_HOST / str(s.type) / str(s.name) / "SKILL.md"
        if not p.is_file():
            continue
        try:
            body = p.read_text(encoding="utf-8")
        except OSError:
            continue
        if (s.skill_content or "").strip() == body.strip():
            # 正文一致但描述仍是旧解析器的竖线产物 → 顺手重析（11-09 生产实弹暴露：
            # 内容同步在先、解析器修好在后，description 没人负责补）
            d = _parse_frontmatter_description(body)
            if d and (s.description or "").strip() in ("", "|", ">", "|-", ">-"):
                s.description = d
                stats["synced"].append(str(s.name))
            continue
        s.skill_content = body
        d = _parse_frontmatter_description(body)
        if d:
            s.description = d
        stats["synced"].append(str(s.name))
    db.commit()
    return stats


def _parse_frontmatter_description(content: str) -> str | None:
    """简单 YAML frontmatter 解析（只解 description）"""
    import re
    if not content or not content.startswith("---\n"):
        return None
    end = content.find("\n---", 4)
    if end < 0:
        return None
    fm = content[4:end]
    m = re.search(r"^description:[ \t]*(.*?)[ \t]*$", fm, re.MULTILINE)
    if not m:
        return None
    val = m.group(1).strip()
    if val in ("|", ">", "|-", ">-", "|+", ">+"):
        # block scalar（11-09 修）：10 篇里 7 篇用 description: | 多行写法，旧行式解析
        # 取到 "|" 本身。收 description 后的缩进行直到顶格键；换行并以空格连接
        # （管理页单行展示；AI 命中读磁盘原文不受影响）。不用 yaml 整块解析：
        # 攻略描述里半角冒号常见，YAML 严格模式反而整块炸 None。
        parts = []
        for line in fm[m.end():].split("\n"):
            if not line.strip():
                continue
            if line[0] in " \t":
                parts.append(line.strip())
            else:
                break
        val = " ".join(parts)
        return val or None
    if " #" in val:
        val = val.split(" #", 1)[0].strip()
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        val = val[1:-1]
    return val or None
