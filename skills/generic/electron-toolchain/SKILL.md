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
- loongson 线追到 upstream 的 LTS 段，**当前最高 v34.3.4**；upstream latest 已 45.x。
- 项目 package.json 要 `electron: >34` → 没有现成 loong64 成品：
  降级到 34/33/32（查上表）能跑就走降级路线（记录为版本妥协），
  非要新版本 = 攻略/工单，不在本任务自造上游。
- 选版本按项目 devDependencies 的精确值对 tag（v26/27/28/29/30/31/32/33/34 各有 patch 档）。

## npm 安装链改写（@electron/get 的镜像钩子）
electron npm 包本身是纯 JS+安装脚本；安装脚本按 `process.arch`（龙芯=loong64）
拼产物名去 GitHub electron 仓库下载 → 404。改指 loongson 线即可：
```bash
# 方式一（推荐，单次传参，不落全局配置）：
ELECTRON_MIRROR="https://github.com/loongson/electron/releases/download/" npm install electron@34.3.4
# 方式二（项目级 .npmrc）：
#   electron_mirror=https://github.com/loongson/electron/releases/download/
```
- 镜像 URL 语义：@electron/get 拼 `{mirror}v{版本}/{文件名}`，loongson 仓库
  tag 与文件名和 upstream 完全同构，直接兼容。
- 已下过的缓存会校验 integrity/文件名，换源后装失败先清 `~/.npm/_cacache` 与
  `~/.cache/electron`。
- pnpm/yarn 同理走各自的 config 单次传参，禁全局改 registry（nodejs-toolchain 同律）。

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

（12-03 建档：源=github.com/loongson/electron API 实测清单；
"打包/headers 改名"两节姿势来自通用生态经验，龙芯现场未逐单实证——
首单执行时把实测结果回写本节。）
