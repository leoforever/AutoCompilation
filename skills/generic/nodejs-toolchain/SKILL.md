---
name: nodejs-toolchain
type: layer1-infra
description: 龙芯平台 Node.js/Bun 工具链下载地址、版本选择、npm 源单一权威策略、原生件清点与 bun 生态移植（IntegrityCheckFailed、ELF_MACHINES、loong64 平台件 404 名单）。   安装 Node.js、npm/yarn 配置、Node 编译型项目（Electron、Next.js 等）、Bun 项目（bun install/bun build --compile）时读这条。
allowed-tools: [execute, read_file]
---

# Node.js 工具链（龙芯 LoongArch）

> 12-07 dsh 6D5C0F 修正三处旧论断：容器默认源=npmjs（非专源）、
> loong64 件 npmjs/专源两家分治、版本线已到 v24/26。以本篇现文为准。

## 下载地址
- 官方: https://unofficial-builds.nodejs.org/download/release/
- 这是 Node.js 官方维护的非官方构建，专门覆盖小众架构（含 loong64）
- 选择版本：node-vX.Y.Z-linux-loong64.tar.xz 或 .tar.gz

## 版本选择
- 按项目 engines 字段选：unofficial-builds 的 loong64 线实测覆盖 v18~v26.14
  共 115 版（12-07 index.json 实录），最新 LTS 24.x（v24.23.0）artifacts+headers 全。
- "推荐 v20/v22" 旧口径已废——engines 钉 ^24 的项目（如 dsh）实测 v24.23.0 直接可用。
- 项目构建脚本若检查 process.features.typescript（tsx/tsdown 系常见），
  意味着必须 node ≥ 24（该特性 24 起默认开）——先 grep 这一句再定版本。

## npm 源（12-07 dsh 实测修正：双源分工，旧"容器默认专源"论断作废）
容器实际默认 registry = https://registry.npmjs.org ——loongnix/debian 系镜像
**不预配专源**（旧文"容器默认已配"不实，宿主 ~/.npmrc 不会进容器）。分工原则：
- **带 lock 的项目（pnpm-lock/package-lock）：主树必须走 npmjs**，
  两条实锤理由（12-07 三发对照实验）：① 专源非全量镜像，普通件
  大量 "no such package"（@img/sharp 本体实测查无），解析阶段就断粮；
  ② 专源打过 loong64 补丁的件（sharp/rolldown 等）指纹≠npmjs 原值，
  按 lock 安装必 EINTEGRITY（npm ci+sharp 当场复现 wanted…Ywn4
  got…XgFQ）。注意纯 JS 包专源是原样透传指纹一致（acorn 三方比对
  实证）——所以是"随机炸在补丁件与缺件上"，不是每包都炸。
- 专源 https://registry.loongnix.cn:5873 的定位=**loong64 独有件 curl tgz
  手铺**：直链拉包铺进 node_modules，不动全局配置；仅 HTTPS（5873 端口）。
- 无 lock 的纯新装、或普通包提速：`--registry 专源` 单次传参可以；遇
  integrity 不符退回 npmjs。禁 config set 全局改源（对带 lock 项目是自伤）。
- 专源查无 *-linux-loong64 件时先别判"上游没有"——不少 loong64 件 npmjs
  本来就有（分类见下节"loong64 原生件两分类"），两边都查再定。

## 安装方式
```
curl -L -o /tmp/node.tar.xz https://unofficial-builds.nodejs.org/download/release/v22.0.0/node-v22.0.0-linux-loong64.tar.xz
tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1
ln -sf /usr/local/bin/node /usr/bin/node
ln -sf /usr/local/bin/npm /usr/bin/npm
ln -sf /usr/local/bin/npx /usr/bin/npx
```

## 已编译原生模块
- 很多 npm 包含 native binding（如 sqlite3、bcrypt）
- 用 prebuilt 时认准 loong64 标签；没 prebuilt 需本地 node-gyp 重编

## 安装 Node 项目后必做原生件清点（防延迟爆炸）
npm 按包内 os/cpu 元数据在 loong64 上**静默跳过**平台件（optionalDependencies 只留一行
Unsupported platform 警告），装程"成功"、运行期才炸 Cannot find module ...loong64：
1. grep 安装日志 Unsupported platform / EBADPLATFORM，列出被跳过的平台件
2. 对每个被跳过的件做 require/启动冒烟——别信"装完了"
3. 缺失件按名去专源找 loong64 变体（@rolldown/binding-linux-loong64-gnu 实测专源 200、
   npmmirror 404）：有 → tgz 拉下铺进 node_modules 对应位置；无 → 试源码编译
   （需 g++/make/python3，node-gyp headers 拿不到时回退 unofficial-builds 直连）；
   再无非标"该平台件缺"
4. Node 类产物验收**必须含一次真实启动**（profile boot / 服务起+接口断言）；
   只 dump 版本号或"包装上了"不构成验收（dsh 案：22 项 PASS 未盖 boot，交付即坏）

## 原生模块 / PTY·交互类库的验证（必读）
验证必须**非交互、能自然退出**，否则任务挂死：
- ❌ 反例（实证事故 2026-10-22 T-20261022110307-65072C，node-pty）：
  `node -e "pty.spawn('/bin/bash')"` 裸跑——shell 等输入永不退出，整任务挂 2.5 小时被硬闸强退，产物没归档。
- ✅ 正确姿势（两段式，带 timeout 保险）：
  ```bash
  timeout 30 node -e "
  const pty = require('node-pty');
  const p = pty.spawn('/bin/bash', ['-c', 'echo pty-ok'], {name:'xterm', cols:80, rows:24});
  let out=''; p.onData(d=>{out+=d; if(out.includes('pty-ok')){console.log('PTY_OK'); p.kill(); process.exit(0);}});
  setTimeout(()=>{console.log('PTY_TIMEOUT'); process.exit(1);}, 10000);
  "
  ```
  要点：起进程→onData 断言预期输出→kill；自身带 10s 兜底 + 外层 timeout 30。
- 一般原生模块验收 = 加载断言即可：`timeout 30 node -e "const m=require('模块'); console.log(Object.keys(m))"`。
- 前台服务器类（express listen 等）同理：后台起 → curl 断言 → kill。

## pnpm 12 起是"原生二进制"包（12-07 hermes 9A998A 实测）
pnpm≥12 主包 tgz 内是 ELF 二进制 loader，按 @pnpm/exe.<os>-<arch>
分发平台件——**loong64 有货且发在 npmjs**：@pnpm/exe.linux-loong64
实测版本线 12.23.0/12.24.0/12.25.0/12.25.1/12.26.0/12.27.0
（比 npmjs 主包 latest 还新）。仓库 packageManager 钉的精确版
（如 12.15.0）没有 loong64 件时：就近升 12.2x+，别回退 pnpm 10
（JS 版，10.34.9 实测可用但形态不同、非上游意图）。
npm i -g 装 pnpm@12.27.0 直接得 loong64 可执行（install.js
自动拉 exe 包）；`--ignore-scripts` 时手动把 package/pnpm
ELF 链进 bin 即可。

## loong64 原生件两分类（12-07 dsh 6D5C0F + 12-03 opencode E226A6 双案实测）
**npmjs 也有（lock 内直接装得上，别绕专源）**：
@esbuild/linux-loong64（0.21/0.25/0.28 系全有）、@koromix/koffi-linux-loong64、
@rollup/rollup-linux-loong64-gnu、@typescript/typescript-linux-loong64。
**专源独有（npmjs 404，curl tgz 手铺）**：
@rolldown/binding-linux-loong64-gnu（1.1.1/1.2.7 专源成套）、
lightningcss-linux-loong64-gnu（1.33.0；npmjs 整包 404）、
@img/sharp-linux-loong64 + @img/sharp-libvips-linux-loong64（0.35.5/1.3.4）、
node-addon-require-builtin-linux-loong64-gnu、
opentui/core、tailwindcss/oxide、@parcel/watcher（此件连专源都 404——预算 stub）。
**两边都无、必须源码编**：node-pty（prebuilds 无 loong64）——node-gyp
  重编时 headers 走 unofficial-builds 常超时，定式：
  `curl -fL --retry 5 -C - <headers.tar.gz>` 后台续传拿到本地后
  `npm_config_tarball=<本地包> node-gyp rebuild`（6D5C0F 实测 7min 全解）。
清点法不变（grep Unsupported platform/EBADPLATFORM 列名单），但对照本表
分类处置，别再"独此一家"一刀切。
**晋升记账纪律**（12-07 9A998A 6 件拒收教训）：npm 原生件 tgz/ELF
送 cache_out 时，meta.json 的 toolchain 必须带 **node**（连带
glibc/gcc）版本键、kind 别写 tool（白名单外必拒）——写全了
rolldown/lightningcss/pnpm 这类件本来能进货架，下一单免重拉。

## 交付=可安装形态时，补丁必须"布局无关"（12-07 dsh 血泪，最重要一条）
pnpm 的 node_modules 是 `.pnpm/<pkg>@<ver>/node_modules/...` 严格 symlink 树；
客户拿 npm tarball 装出来是平铺 `node_modules/<pkg>`。只修 .pnpm 路径的补丁，
构建全绿、**交付即坏**（dsh 首轮 13 项验 3 挂全因于此）。定式：
1. 补丁/铺件写成 `apply-loong64.sh <dir>`：以 `<dir>/node_modules` 为根、
   按包存在性守卫、幂等；pnpm 树传 `node_modules/.pnpm/<pkg>@<v>/node_modules`
   当根、npm 树直接传项目根，同一脚本通吃。
2. 三件套验收必须在**干净消费者目录**做（npm install 交付 tarball 集），
   不是在工作树里跑通就算——`verify-packed-install` 思路。
3. loader 类补丁（sharp `dist/sharp.{cjs,mjs}` switch 补
   `case "linux-loong64"` 之类）要进套件而不是记忆；@img 两件必须作
   兄弟目录铺（sharp 的 RPATH 按 `../../sharp-libvips-.../lib` 相对找）。
4. 套件内部解包用 python3 tarfile：npm tgz 的 package/ 前缀用 tar
   --strip-components 易铺错层（主因，任何引擎都在）；fchmodat2
   seccomp 坑仅老引擎存在（≥29 已放行，见 container-fperm-epm 分界注）。

## 老 docker(18.09) 容器解 Node 发行包（引擎 ≥29 无此坑，先鉴别）
`tar -xJf node-*.tar.xz` root 身份也报千条 `Cannot change mode`
（fchmodat2 指纹）→ `fakeroot tar -xJf ...` 一次过（6D5C0F 实测）。
12-12 实测 docker 29 上直接 tar -xJf 即 PASS——鉴别三步见
container-fperm-epm；命中才 fakeroot，未命中别绕。

## lefthook 类"仅开发期"二进制的正解
上游脚本普遍带 CI 跳过分支（dsh 的 install-lefthook.mjs:622
`process.env.CI==='true' → return`）。**先 grep 脚本找官方逃生门**，
CI=true 环境变量走起——别急着改源码或造垫片。

## 注意事项
- Electron / node-gyp 项目需要 C++ 工具链（见 toolchain-paths）
- pnpm 同样遵循上节双源分工：带 lock 项目主树走 npmjs（--frozen-lockfile
  的 sha512 对得上），禁 config set 全局改源；核心场景（frozen install）
  与 npm 同规

## 不要做
- 不要直接 apt/dnf install nodejs（版本通常严重过时）
- 不要混用 nvm 和系统 node（容易污染 PATH）
- 不要把全局 registry 改来改去（config set 是禁区；单点需求走
  --registry 单次传参或 curl tgz 手铺）
- 不要在带 lock 的项目上主树强行走专源（缺件查无此包 + 补丁件
  指纹漂移 EINTEGRITY，两类随机炸均有 12-07 实测复现）
- 不要把"npmjs 没有某 loong64 包"直接写成"loong64 无发布线"——
  先查专源、再查 loongson GitHub 发布线、再分档判（见 electron-toolchain）

## Bun 生态移植（12-03 opencode E226A6 全案实测，25.1-rc1 deb 镜像）

### 工具链获取
- bun 本体：npmjs 与 apt 都没有 loong64 版；专源有 @oven/bun-linux-loong64
  （1.4.4/1.4.5）：`curl -o bun.tgz https://registry.loongnix.cn:5873/@oven/bun-linux-loong64/-/bun-linux-loong64-1.4.4.tgz`
  → tar 解包取 package/bin/bun 即用（bun -p "process.arch" → loong64）。
- 上游 bun 是 Rust 项目但此路只下载成品，不需要编 bun 本体。

### IntegrityCheckFailed 定式（专源最大新坑，必背）
专源 tgz 是重打包产物（内容变了、integrity 非 npmjs 原值）。bun install / npm ci
按 lock 里 npmjs 的 sha512 校验 → 专源件成批 IntegrityCheckFailed
（实测 lightningcss/oxc-parser/sharp/bun-ffi-structs 全挂）。
定式=双源分工，别硬修 lock：
1. 主依赖树走公共源：`bun install --registry https://registry.npmjs.org`
   （单次传参，禁改全局配置；实测 139 包 80s 装完）
2. loong64 独有件从专源 curl tgz 手铺进 node_modules（清单见下）；
   bun 的 node_modules 布局是 `.bun/<pkg>@<ver>/node_modules/<ns>/<name>/`
   硬链接树——铺件后用 relink 姿势补各 consumer 目录的符号链接，
   或直接改 loader JS 让它 require 绝对路径。
3. 装完必清点：bun 对 loong64 静默 skip 平台件（warn: unsupported platform），
   grep 日志 skipping 名单逐个对。

### loong64 平台件 404 名单（npmjs 实测，均只有专源有）
@opentui/core-linux-loong64 / @tailwindcss/oxide-linux-loong64-gnu /
lightningcss-linux-loong64-gnu / @rolldown/binding-linux-loong64-gnu /
@img/sharp-linux-loong64 + sharp-libvips / @opencode/pty-linux-loong64-gnu /
@ff-labs/fff-bin-linux-loong64-gnu / @lydell/node-pty-linux-loong64 /
bun-pty(带 loong .so 的专源 0.4.11 版) / @parcel/watcher-linux-loong64-glibc
（**连专源都 404**——遇 bun compile 类项目预算 stub 掉 watcher 分支）。
例外：@esbuild/linux-loong64 是 esbuild 官方发布线，npmjs 直拉（0.25/0.28 系都有）。

### bun build --compile 三雷（单文件 embed 形态）
1. 上游架构枚举表缺 loongarch：典型 script/native-arch.ts 的
   `ELF_MACHINES = {62,183,3,40}` 缺 `258: "loong64"` → verify() 报
   "Unknown build target: undefined"；同类 target 数组
   `{os:"linux",arch:"x64"}` 白名单要手动加 loong64 条目。
2. loader JS 硬编码 arm64/x64 分支（opentui 的
   `target.arch !== "arm64" && target.arch !== "x64" → throw`），
   loong64 进不去 → 打补丁加 loong64 分支指向手铺的 -linux-loong64 件。
3. bun-pty 类"同名多 so"包：npmjs 版 librust_pty.so 默认是 x64 的
   （embed 进编译产物后 native-arch 校验炸 "ELF x64 at byte N"）；
   loong 变体（librust_pty_loong64.so）藏在专源同版本包里——从专源件
   cp .so 进安装副本 + 给 loader 加 process.arch==="loong64" 分支。

### 跨版本 .so 嫁接前的 ABI 对表法（15min 省一整轮编译，值）
专源件版本常比上游 lock 需求旧一档（实测 opentui 专源 latest=0.9.9、
上游要 0.9.12）时，别急着自己编——先证明旧 .so 配新 JS 行不行：
1. 新 JS 侧提取 FFI 需求：grep chunk-*.js 的 dlopen/符号名字符串集
2. 旧 .so 侧 `nm -D --defined-only` 拿导出符号
3. comm 对 diff：函数签名/结构体布局(FFI struct fields offset)逐项比，
   missing=0 才嫁接；顺带 objdump -p 记录 glibc 上限进 meta。
（E226A6 实测：296 函数/912 结构 diff=0，0.9.9 so 直喂 0.9.12 JS 通过。）

### 交付与留档姿势（该单自发做对，升标准）
- 404 缺口清单、嫁接件版本对应、loader 补丁点全部写进
  source-changes.patch + patches/*.diff（以 pristine npm tarball 为基准，
  patch -p1 --dry-run 验证可套用）——下任同族项目直接抄补丁，
  别再从 ELF_MACHINES 开始考古。
