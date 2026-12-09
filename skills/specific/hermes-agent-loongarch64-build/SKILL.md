---
name: hermes-agent-loongarch64-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  hermes-agent（NousResearch）在 loongarch64 rpm 系的编译攻略。上游不发
  wheel：setup.py 带构建 guard、pm/lock.json 钉 CPython 3.14/node 26/pnpm 12
  多栈装配。触发词：hermes-agent、hermes 编译、NousResearch agent。
  读本篇再看 generic/python-package（自构 CPython 定式）与
  generic/nodejs-toolchain（pnpm 12 分发形态）。
---

# hermes-agent（loongarch64 · rpm 系）

## 上游形态判定（先读这段再动手——两条路线的成败分界）

- setup.py 是 **wheel/sdist 拦截器**：非 `HERMES_NIX_BUILD=1` 时
  bdist_wheel 直接 RuntimeError。该 flag 是上游 nix/CI 管道的内部
  开关，**不代表 wheel 是合法交付形态**。
- 真实依赖全在 `uv.lock`（338 包），pyproject 的核心依赖带
  `; python_version >= '3.14'` 标记——**用系统 3.11 打 wheel，
  METADATA 会是 0 依赖的空壳**（装机即 ModuleNotFoundError，
  当场冒烟靠手工补依赖能过，交付物是坏的=12-08 EF0995 反例）。
- 官方形态三选一：shell 安装器 / Docker 多阶段 / nix。
  移植跟随 **Docker 装配路径**：`scripts/build/agent.py`（离线
  装配器，`docker/build_agent.py` 给路径参数）+
  `scripts/write_install_stamp.py` 出 install-stamp.json。
- 版本口径：`scripts/releases/versioning.py` `SEED`（实测案号
  378 时为 "0.21.5"，会随上游漂移——**现查**）+ canary/stable
  tag 距离；别拿 pyproject 的占位 0.0.0 当版本。

## 交付判定（三选一，按任务要求；含糊时做 B 并在 RUN.md 交代）

- A 完整 bundle（推荐，9A998A 实证）：自构 CPython runtime +
  venv 依赖闭包 + node/pnpm 件 + tui/web 前端 → /opt/hermes 全树
  tar.gz + rpm。约 2.5~3h。CPython 部分照
  generic/python-package《自构建 CPython 交付定式》（rpath 两步、
  瘦身 565→88MB、拆腿验收）。
- B wheel+精确 requirements：HERMES_NIX_BUILD=1 出 wheel 可以，
  但必须同时交付用 3.14 解析或从 uv.lock 直读的
  requirements-loongarch64.txt（9A 的产物里有这文件），
  且 RUN.md 写明"3.11 装 wheel 不带依赖"。**只交裸 wheel=不合格**。
- C rpm：走 A 后 rpmbuild 封装；spec 口径见 generic/rpm-packaging
  （假依赖三查：Termux 桩/s6 shebang/双下划线 excludes）。

## 依赖取货速查（lpypi 对 cp314=零轮子世代）

| 件 | 姿势（均实测） |
|---|---|
| CPython 3.14 | 自编（源码 tar 从 python.org，注意 URL 是 /ftp/python/；货架有 3.14 全树则直取） |
| pydantic-core / jiter / watchfiles / cryptography | sdist + maturin 现编，**PATH 前置货架 rust-1.99**（rustup 自动新版 --no-rosegment 死结，第三次复现记录在 generic/python-package） |
| resvg-py | sdist+maturin（abi3，产出件 abi3-py310 标签可跨 3.14） |
| pillow-heif | 需 libheif≥1.23.4：货架有 libheif-1.23.7+libde265 全树件直取；否则自编并把 .so 塞进 runtime/lib |
| node | unofficial-builds v26.x loong64（generic/nodejs-toolchain） |
| pnpm 12 | @pnpm/exe.linux-loong64 直取（12.23~12.27 有货；packageManager 钉 12.15 无件就升 12.27 并记 RUN.md 版本妥协） |
| Pillow 13 | lpypi 有 cp314 loongarch wheel；browser-harness 钉 12.3.0 冲突按 uv.lock override 取 13（RESOLUTION_IMPOSSIBLE 时先查 [tool.uv] overrides 节再手工裁决，别降版本） |
| psutil 8.0.0 | uv.lock 里是 git pin——lpypi 只有 7.2.2 时用之并记 RUN.md"偏离 lock 的 git pin" |

## 验证三件套（最低口径）

1. 干净 venv 装产物 → import hermes_cli, agent, tools 全通过；
   ldd 无 not found 须按**全树 ELF 扫描**口径（见
   generic/build-notes-standard《交付纪律》外依全量扫描条——
   抽样扫三个代表件曾在 BE4E0A 漏掉 PIL 家族 6 库）
2. `hermes --version`（期望 vSEED+dist.gcommit 形态）+ `--help` +
   `status` 三个真调用
3. 拆腿测试（bundle 形态必做）：改名 runtime 前缀再跑 bin/hermes
   ——过了才叫自包含

## 案号索引

- 9A998A（209，success 234min）：A 路线全通，绕路=CPython rpath
  三进宫+3.11→3.13→3.14 三连跳（教训已上提 generic）
- 378BA2（201，failed）：C 路线，rpm 九连烧穿墙钟——死因见
  generic/rpm-packaging 与 docs/pack-loop-governance-design.md，
  其 BUILD_NOTES"上游形态判定"节是本篇蓝本
- EF0995（201，success 28min）：B 路线裸 wheel 轻交付**反例**，
  当场 verify 5/5 但交付物 0 依赖元数据——本篇"交付判定 B 必须
  带 requirements"即由此立法
