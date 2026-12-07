---
name: electron-toolchain
type: layer1-infra
description: 龙芯平台 Electron 成品获取（loongson 发布线）、npm 安装镜像改写、chromedriver 测试件与 native 模块头文件。   安装 Electron、electron 项目编译打包、"Could not find electron dist"、"404 downloading electron"、@electron/get、chromedriver loong64 时读这条。
allowed-tools: [execute, read_file]
---
# Electron 工具链（龙芯 LoongArch）

## 取货优先级（先货架后源）
1. `grep -i electron /work/cache/INDEX.md`——loong64 成品 zip（137MB 级）
   若已上架直接用本地件，别重下。
2. 货架没有 → 龙芯官方发布线（**唯一 loong64 成品源**）：
   https://github.com/loongson/electron/releases/
   - npmmirror binary 镜像无 loong64（实测各版本目录只有 x64/arm64/darwin）；
     upstream electron/electron 也没有。别再往公共源找，404 是必然。
3. 每 tag 资产成套（12-03 实测 v26.6.10 ~ v34.3.4 共 9 档）：
   - `electron-v<X>-linux-loong64.zip`（~137MB，运行时成品）
   - `chromedriver-v<X>-linux-loong64.zip`（测试驱动，配套同版本）
   - `ffmpeg-v<X>-linux-loong64.zip`、`mksnapshot-*`、`node_headers.tar.gz`
   - `SHASUMS256.txt`（下载后必核对）

## 版本边界（先对表再动工）
**版本清单现查，别信任何快照（含本篇）**——发布线会加档，一条命令拿全量：
```bash
curl -s "https://api.github.com/repos/loongson/electron/releases?per_page=100" \
  | python3 -c "
import json,sys
for r in json.load(sys.stdin):
    has=any(a['name'].startswith('electron-v') and 'loong64' in a['name'] for a in r.get('assets',[]))
    if has: print(r['tag_name'])"
```
- 12-03 实测口径：共 9 档 = v26.6.10 / 27.3.11 / 28.3.3 / 29.4.6 /
  30.5.1 / 31.7.7 / 32.3.3 / 33.4.6 / 34.3.4（每档均成套）。
- 项目要的精确小版本没有时，就近取同大版本更高 patch 或降一档 LTS，
  并核对内核代（Electron 34≈Chromium 132/Node 20，每跳大版本约 +2 Chromium 代）。
- loongson 线追 upstream LTS 段，**当前天花板 v34**；upstream latest 已 45.x。
- 项目 package.json 要 `electron: >34` → 没有现成 loong64 成品：
  降级到上表能跑就走降级路线（记录为版本妥协），
  非要新版本 = 攻略/工单，不在本任务自造上游。
  **措辞纪律**：NOTES/RUN.md 写"所需 vXX 超出 loongson 发布线天花板
  （现 v34）故跳过 desktop"——严禁写成"Electron 无 loong64 发布线"
  （12-07 dsh RUN.md 即误例：loongson 线成套 9 档 v26~v34 明明存在，
  全称否定会误导后人放弃本可降档交付的桌面端）。
- 选版本按项目 devDependencies 的精确值对 tag；表外新档出现 = 该命令
  比本篇新，以命令为准。

## npm 安装链改写（@electron/get 的镜像钩子）
electron npm 包本身是纯 JS+安装脚本；安装脚本按 `process.arch`（龙芯=loong64）
拼产物名去 GitHub electron 仓库下载 → 404。改指 loongson 线即可。
**12-03 实测定式（两枚必带参数，缺一装不完）**：
```bash
ELECTRON_MIRROR="https://github.com/loongson/electron/releases/download/" \
electron_use_remote_checksums=1 \
npm install electron@34.3.4 --registry https://registry.npmjs.org
```
- ELECTRON_MIRROR：@electron/get 拼 `{mirror}v{版本}/{文件名}`，loongson 仓库
  tag 与文件名和 upstream 完全同构，直接兼容（纯 @electron/get 单测
  download('34.3.4',{arch:'loong64',mirror}) → 下载+校验+入
  ~/.cache/electron 全链实证）。
- electron_use_remote_checksums=1【必带】：electron 包内置 checksums.json
  只含官方架构，loong64 zip 查无散列直接
  "No checksum found in checksum file"；此变量改走 release 页
  SHASUMS256.txt（实测 loongson 线该文件齐全、纯 LF，兼容）。
- --registry npmjs【必带】：loongnix 专源的 electron npm 包元数据被改毒
  （extract-zip 依赖钉到不存在的 @electron-internal/extract-zip → 404）；
  宿主 .npmrc 若全局指专源，不加此参数整单装不动。单次传参，不落全局。
- 换源后装失败先清缓存：`~/.cache/electron` 与 `~/.npm/_cacache`。
- pnpm/yarn 同理走各 config 单次传参，禁全局改 registry（nodejs-toolchain 同律）。

## native 模块（node-gyp/预编译件）
- 每个 release 带 `node_headers.tar.gz`——注意文件名**不是** node-gyp 默认
  期望的 `node-v<headers_ver>-headers.tar.gz` 形态，直连 dist-url 会 404。
  姿势：解包看内层 version，按 node-gyp 命名规则改名/建软链后
  `npm_config_disturl=<本地或改名后的URL> npm rebuild <模块> --runtime=electron --target=<E版本>`。
- 带 prebuild 的模块（*.node 按 ABI 分发）：先查 loongnix npm 专源有无
  loong64 变体（同 nodejs-toolchain 清点法）；没有再本地重编（需 g++/make，
  deb 系 `apt-get install -y build-essential python3`）。
- ABI 对应：electron 大版本锁 node 内核版本（34→node 20.x 系），
  rebuild 的 --target/--runtime 与 electron 不符 = dlopen 时
  "NODE_MODULE_VERSION mismatch"，报这串先回查 target。

## 打包与分发
- electron-builder / electron-packager 打 loong64：指定
  `electronVersion` 指向上表版本 + 同款 ELECTRON_MIRROR；
  loong64 目标在老版 builder 可能不在平台枚举——`--linux dir` 出目录形态，
  deb/tgz 自己套壳（loong64 无官方 .deb 成品时，dir+自打 deb 是正路，
  见 debian-packaging）。
- asar 无关架构，正常用。

## 测试（WebdriverIO/Spectron 类）
- 同版本 chromedriver zip 解出 `chromedriver`，显式传 binary 路径；
  驱动与 electron 版本必须同档（不同档报 session not created）。
- 容器/无显示环境：`xvfb-run -a <测试命令>`（deb 装 xvfb，rpm 系装
  xorg-x11-server-Xvfb）；验证脚本必须非交互能自然退出
  （nodejs-toolchain 的 PTY 教训同款）。

## 运行验证三件套（薄口径）
0. **root 环境必带 `--no-sandbox`**（12-03 实测：裸跑第一条输出就是
   `FATAL:electron_main_delegate.cc Running as root without --no-sandbox
   is not supported`）——容器/root 宿主上所有 electron 命令（含 --version）
   都要加；普通用户环境可省。
1. `unzip` 后 `./electron --version` 输出目标版本（无显示环境此步仍应可跑，
   跑不动先补 GUI 依赖：ldd electron | grep "not found" 逐个对
   gtk3/libgbm/libnss3/alsa/libxkb 等，包名按当系源现查）；
2. 载一个最小 app（main.js 开窗口即可）xvfb 下起 + 断言进程活着/标题输出；
3. 有 native 模块的，加载该模块的 require 冒烟一条。
全过再谈完整应用。

## 不要做
- 不要去 npmmirror/官方 GitHub 找 loong64 成品（实测无，纯烧时间）
- 不要 electron 版本 >34 硬装（镜像必 404，先版本对表）
- 不要全局改 npm registry 绕 404（治标引新疾，见 nodejs-toolchain）
- chromedriver/electron/headers 三件套混版本 = 玄学报错之源，同 tag 取齐

（12-03 建档+首单实测：源清单=github.com/loongson/electron API 逐档核实；
安装链定式（镜像+remote checksums+npmjs registry 三参）与运行三件套
（--no-sandbox / xvfb 开窗 / 标题断言）已在本机 loong64 全链跑通。
"打包/headers 改名"两节姿势来自通用生态经验，龙芯现场未逐单实证——
后续首单把实测结果回写本节。）
