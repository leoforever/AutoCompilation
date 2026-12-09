"""压缩免疫通道 + 机器台账（12-08 批次1，docs/context-compression-immunity-design.md §5/§6）

问题（378BA2 尸检）：deepagents 压缩按位置摘对话区——task_prompt 契约、
read_file 进来的 skill 正文、里程碑数值全部阵亡，agent 带着"以为记得"
继续干活。对策不是磨压缩刀，而是把命根子搬到压缩碰不到的三个位置：
  L1 system_message 每轮现拼（契约块/skill 路径钉/台账摘要行）
  L2 DB 机器台账（引擎代笔，无损可审计）
  （挂载原文本就在容器 /skills——甲案视图树，零拷贝指针即够）

纪律：
  · 契约行宁抄原文勿概括（Hermes "paraphrase 即污染"）
  · 台账写入 best-effort，绝不影响编译主流程（同 WS 广播惯例）
  · middleware 全容错——初始化/注入炸了等于没这功能，不许拦路
"""
import logging
import re
import time

from langchain.agents.middleware import AgentMiddleware
from deepagents.middleware._utils import append_to_system_message

_log = logging.getLogger("immunity")

KIND_STAGE, KIND_ARTIFACT, KIND_VERIFY, KIND_SKILL, KIND_PROMOTE = (
    "stage", "artifact", "verify", "skill", "promote")
KIND_COMPACT = "compress"   # 观测哨：压缩被看见一次记一行（KPI 用，见 §下）


def ledger_add(task_id, kind, event, detail=""):
    """里程碑代笔（引擎钩子调用）。任何异常静默——记账失败不许伤编译。"""
    if not task_id:
        return
    try:
        from app.models import SessionLocal, TaskLedger
        s = SessionLocal()
        try:
            s.add(TaskLedger(task_id=str(task_id), kind=str(kind)[:20],
                             event=str(event)[:300], detail=str(detail)[:2000]))
            s.commit()
        finally:
            s.close()
    except Exception as e:  # noqa: BLE001
        _log.debug("ledger_add 旁路失败(%s): %s/%s", e, task_id, kind)


def _rows(task_id, limit=60):
    """读出即转纯元组：会话 close 后 ORM 实例即 detached，跨函数取列会抛
    DetachedInstanceError——这里一次性把值拷出来。"""
    from app.models import SessionLocal, TaskLedger
    s = SessionLocal()
    try:
        rs = (s.query(TaskLedger)
               .filter(TaskLedger.task_id == str(task_id))
               .order_by(TaskLedger.id.desc()).limit(limit).all())
        return [(r.ts, r.kind, str(r.event or ""), str(r.detail or ""))
                for r in reversed(rs)]
    finally:
        s.close()


def ledger_full(task_id, limit=60):
    """get_task_ledger() 工具正文：精确账（时刻|事件|数值），无损不转写。"""
    try:
        rs = _rows(task_id, limit)
    except Exception as e:  # noqa: BLE001
        return f"[台账读取失败: {type(e).__name__}]（build.log 仍有全量时序）"
    return "\n".join(_fmt_rows(task_id, rs))


def _fmt_rows(task_id, rs):
    out = [f"任务 {task_id} 机器台账（引擎代笔·压缩无关·共 {len(rs)} 条）："]
    for ts, kind, event, det in rs:
        out.append(f"[{ts:%H:%M:%S}] {kind}|{event}" + (f" => {det}" if det else ""))
    return out


def ledger_summary(task_id, ttl=30.0, _cache={}):
    """system 投影一行：最近里程碑。DB 查询带 TTL 缓存（每模型调用都跑会亏）。"""
    now = time.time()
    hit = _cache.get(task_id)
    if hit and now - hit[0] < ttl:
        return hit[1]
    try:
        rs = _rows(task_id, 6)
        text = " ; ".join(f"{ts:%H:%M} {k}:{ev}"[:90] for ts, k, ev, _ in rs[-4:]) or "尚无里程碑"
    except Exception:
        text = "台账暂不可用"
    _cache[task_id] = (now, text)
    return text


# 平台机读契约行（与 compile_engine._MARK_* 同源，勿转写——两处字面必须一致）
CONTRACT_MARKS = "[产物就绪] <产物文件名，空格分隔> / [验证通过] <一句结论> / [验证失败] <原因>"


class ImmunityMiddleware(AgentMiddleware):
    """L1 注入通道：每轮把 [契约块+skill路径钉+台账行] 拼进 system_message。
    该通道由框架每轮现拼（SkillsMiddleware 同门 graph.py:655 'Skills and Memory
    keep their fragment'），对话区压缩结构上碰不到这里。"""

    def __init__(self, task_id, *, software, system_name, src_dir="/work/src",
                 output_dir="/work/output", ledger_en=True):
        self.task_id = task_id
        self.software = software
        self.system_name = system_name
        self.src_dir = src_dir
        self.output_dir = output_dir
        self.ledger_en = ledger_en
        # 压缩观测哨（TODO 三件套①的数据源）：deepagents 消息流只增
        # 不减，唯一减事件=压缩以 1 条摘要替换 N 条旧消息（源码核实
        # summarization.py：替换块含唯一 summary message）。条数净减
        # 即视为压缩发生，记一行账；dedup 到"每次减事件一行"。
        self._prev_n = None
        self._compact_cnt = 0

    def _watch_compaction(self, request):
        try:
            n = len(request.messages)
        except Exception:
            return
        prev = self._prev_n
        self._prev_n = n
        if prev is not None and n < prev:
            self._compact_cnt += 1
            ledger_add(self.task_id, KIND_COMPACT,
                       f"第{self._compact_cnt}次上下文压缩(观测)",
                       f"消息 {prev}→{n} 条（摘要替换 {prev - n - 1} 条）")

    def _block(self, request):
        pins = getattr(self, "pins", None) or []
        seg = [
            "<task-immunity>",
            f"任务：{self.software} → {self.system_name}（源码 {self.src_dir}，产物 {self.output_dir}）",
            f"机读契约（平台据此判进度与产物保留，声明时逐字使用）：{CONTRACT_MARKS}",
            "本会话已命中攻略：",
        ] + [f"- {p}（压缩后细则凭此回查，存疑先重读再动手）" for p in pins]
        if self.ledger_en:
            seg.append(f"机器台账最近：{ledger_summary(self.task_id)}；"
                       "完整精确账用 get_task_ledger() 取")
        seg.append("</task-immunity>")
        return "\n".join(seg)

    def wrap_model_call(self, request, handler):
        self._watch_compaction(request)
        try:
            request = request.override(
                system_message=append_to_system_message(request.system_message, self._block(request)))
        except Exception as e:  # noqa: BLE001
            _log.debug("immunity 注入旁路(%s)", e)
        return handler(request)

    async def awrap_model_call(self, request, handler):
        self._watch_compaction(request)
        try:
            request = request.override(
                system_message=append_to_system_message(request.system_message, self._block(request)))
        except Exception as e:  # noqa: BLE001
            _log.debug("immunity 注入旁路(async, %s)", e)
        return await handler(request)


def make_ledger_tool(task_id):
    """get_task_ledger 工具（L2 读取口）：绑定 task_id 的无参 tool。"""
    from langchain_core.tools import tool

    @tool
    def get_task_ledger() -> str:
        """读本任务的机器台账（引擎在里程碑代笔的精确账：阶段耗时/产物清单/verify 结果/命中攻略）。与上下文摘要无关——失忆时的进度真相源。"""
        return ledger_full(task_id)

    return get_task_ledger


def skill_mount_path(name):
    """命中名 → 容器挂载路径钉（零拷贝：甲案视图树 bind 在 /skills，
    generic/specific 两层各试，stage5 注入方按视图实际分层给全路径）。"""
    return f"/skills/*/({name})/SKILL.md"
