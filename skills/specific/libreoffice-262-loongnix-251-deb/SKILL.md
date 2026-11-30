---
name: libreoffice-262-loongnix-251-deb
type: layer2-build
allowed-tools: [execute, read_file, edit_file, write_file]
description: |
  LibreOffice 26.2.7.3 在 Loongnix 25.1-rc1（Debian 底，deb 交付）的编译路线与四大上游坑。
  以下场景读这条：LO 编译 deb 包、instsetoo 报 filelist 悬空（Pyuno/mailmerge.filelist）、
  epm -f deb 后 dpkg-deb 报 "version contains '<'"、pyuno Conflicts 反杀 librelogo、
  tar/dpkg-deb -x 报 Cannot change mode、loongnix 25 系 apt 装 LO 依赖。
  rpm 路线（23.2/kylin/openEuler）读本篇姊妹篇 libreoffice-262-loongnix-server-232，
  两侧开关集互不通用（本篇 --disable-scripting 在 deb 路线必挂）。
---

# LibreOffice 26.2.7.3 @ Loongnix 25.1-rc1（deb 路线，源自 T-20261127170911-2AED0F）

## 任务账（先说教训）

- 源码同 23.2 篇：tag libreoffice-26.2.7.3（commit 08dfbf04d）。
- 产物实际做成：30 个 deb 共 152MB，dpkg-deb -I 全过、fakeroot -x 全过、
  --force-script-chrootless 全装、soffice --version/txt→pdf/csv→xlsx→csv
  回环全绿——**产物是真好的**。
- 任务判 failed：三件套全绿后又追 12 分钟 UNO socket 桥验证（本容器环境
  敏感项，见"死穴"节），撞 stage5 chunk 上限 1000 强停。
- 教训一句话：本篇的"收尾纪律"节是拿 4 小时换来的，照做。
- 耗时标尺（无本篇时实测）：clone 186s / apt 依赖三批 ~10min / tarball
  预取 ~5min / autogen ~1.5min×4 / make 主体 ~2h10m / 修坑+复验 ~1.5h。
  墙钟预算 ≥4h；照本篇跳坑 retry 预计 3h 级。

## 环境账（与 23.2 的镜像差异）

- 镜像 `lcr.loongnix.cn/library/loongnix:25.1-rc1`：apt 3.0.3、dpkg 记录 arch
  为 `loong64`（cputable 认 `loongarch64` 别名，epm 产物里 loongarch64 会被
  dpkg 安装时归一，不阻塞）、glibc 2.41、gcc 14.2、python 3.13（系统即有）、
  裸镜像无 gcc/git/curl/java——`build-essential curl wget git ca-certificates
  file pkg-config fakeroot dpkg-dev` 先装。
- Java：scripting 开着就必须 **full openjdk-21-jdk**（不是 headless）——
  officebean 链 -ljawt，headless 版无 libjawt.so/jawt.h（实测补装即解）。
  `--with-jdk-home=/usr/lib/jvm/java-21-openjdk-loong64` 显式给。
- boost：deb 拆包细，`libboost-date-time-dev libboost-filesystem-dev
  libboost-iostreams-dev libboost-locale-dev libboost-regex-dev` 逐个补
  （23.2 dnf 侧一个 boost-devel 全覆盖，autogen 报
  "Could not find Boost::Date_Time" 即此）。

## 照抄层：autogen.input 要点（deb 版）

```
--prefix=/usr --with-vendor=Loongnix --with-package-format=deb --enable-epm
--with-lang=en-US --without-help --without-helppack-integration
（scripting 相关开关一个都不写——保持上游默认=开，见坑 B）
--enable-release-build --enable-mergelibs（可选提速，23.2 篇同款）
系统库复用按 deb 名给：--with-system-boost --with-system-cppunit
--with-system-zlib --with-system-libxml 等（configure 会报缺谁补谁）
```

- **开关名逐个用 `./configure --help` 输出 comm 校验**（23.2 篇同款纪律，
  deb 侧同样炸过：`--disable-odbc` unrecognized，deb 只有
  `--with-system-odbc`，无 odbc 时不写即可）。autogen 的 option-checking
  fatal 是全有或全无，要逐名试错时用
  `./configure --enable-option-checking=fatal <候选名>` 单测。
- 子模块 helpcontent2/translations/dictionaries 均不克隆：
  `--without-help --with-lang=en-US` 下 GIT_NEEDED_SUBMODULES 为空（实测）。

## tarball 预取（download.lst 变量展开陷阱）

152 项 ~830MB。download.lst 里大量 `XXX_TARBALL := foo-1.2.$(VER_MICRO).tar.xz`
形态：**awk 手拼不会展开 $()**（实测产出 `libetonyek-0.1.$(ETONYEK_VERSION_MICRO)
.tar.xz` 404 FAIL 若干）；make -f 反查也踩 $(info) 行为坑。**用 python 两遍扫
先展开 `NAME := value` 再替换 $()**，一次拿全 152 条（url 前缀
https://dev-www.libreoffice.org/src/，脚本见 23.2 篇同款思路+展开层）。
后台 nohup 并发 curl + sha256 校验，~5 分钟。

## 四大上游坑（deb 路线专属，全部实测复现）

### 坑 A：tar/dpkg 目录 chmod 全 EPERM（fchmodat2 × 老 docker seccomp）

make 解包/打包、dpkg-deb -x 随机挂 "Cannot change mode / changing
permissions of ...: Operation not permitted"（root 也挂，单条 chmod 正常）。
机理、三步鉴别、通用解法见 **generic/container-fperm-epm**。LO 落点：
- `GNUTAR=/work/build/bin/lo-tar ./autogen.sh` 注入包装件（内部走
  python tarfile，实测 config_host.mk `export GNUTAR=` 全链生效）；
- `sysui/CustomTarget_deb.mk` 的 `chmod -R g-w $(deb_WORKDIR)/$*` 改
  `find $(deb_WORKDIR)/$* \( -type f -o -type d \) -exec chmod g-w {} +`
  （必须排除 -type l：包里 9 个 dangling .desktop 符号链接会让 chmod
  报 cannot operate on dangling symlink 拖挂 recipe）；
- 交付验证的 `dpkg-deb -x` 全部套 `fakeroot`。

### 坑 B：--disable-scripting 在 deb 路线必挂（rpm 侧无此雷）

instsetoo 打包报缺 `Pyuno/mailmerge.filelist`、
`scripting_ScriptsPython.filelist`、`UIConfig/modules/BasicIDE.filelist` 等
6 项。根因（本单 1 小时定案）：`Repository.mk` 的注册有
`gb_Helper_optional,SCRIPTING` 门，但 **scp2/AutoInstall 生成层无门**——
关 scripting 后 AutoInstall 清单仍引用这些 filelist → installer 悬空引用
fatal。**解法=不关 scripting**，代价是装 full jdk（见环境账）+ ridljar/
basctl/basic/vbahelper 增量编译（实测 +2h 里的主要增项，make5 轮 1517 目标）。
23.2 篇照抄层里的 `--disable-scripting` 系列在 deb 路线**一个字都别抄**。

### 坑 C：epm 4.2 出 deb 的 Depends 双版本被 dpkg 拒收

`epm -f deb` 渲染 `Depends: x (>= 26.2.7.3, <= 26.2.7.3-3)` → dpkg-deb 报
`version contains '<' instead of ')'`，30 个包全军。实测各 %requires 形式：
三 token→`(>= a, <= b)` 拒收；两 token→`(>= a)` 合法；裸名合法；带操作符
写法 EPM-FAIL。LO 落点：`solenv/bin/modules/installer/epmfile.pm` 的
`debian_rewrite` 子程序里把「名 ver rel」降为「名 rel 单约束」，并在
%requires 写入循环里接上该重写（本单实测 patch 后 30/30 出包、
`dpkg-deb -I` 全 valid）。通用机理与探测命令见 generic/container-fperm-epm。

### 坑 D：pyuno ⇄ librelogo 依赖死环 + .pre 不随 mk 重生成

- `scp2/InstallModule_python.mk` 无条件拉 extensions 的 auto_install_libs，
  使 pyuno 包声明 `Conflicts/Replaces: libobasis*-librelogo`，而 librelogo 包
  `Depends: pyuno` → dpkg 安装时 librelogo 被"will remove ... in favour of"
  反杀（30 包只装成 29）。修：该 mk 的 LIBRELOGO 条件对齐
  （`-DENABLE_LIBRELOGO=1` 与 auto_install_libs 同进同退，本单实测改后
  pyuno control 无 Conflicts，30/30 installed ok）。
- **改 `InstallModule_*.mk` 不会触发 `workdir/ScpPreprocessTarget/**/*.pre`
  重生成**（.pre 依赖只挂 .scp）——改完 mk 必须
  `touch scp2/source/**/*.scp && make`，否则旧 .pre 静默生效（实测第一轮
  make8 rc=0 但 control 未变即此）。

## 收尾纪律（本单死因，铁律）

1. 三件套（deb 口径，全部实测通过姿势）：
   ① `dpkg-deb -I` 逐个 valid；`fakeroot dpkg-deb -x` 全解；
      `dpkg --install --force-script-chrootless --root=...` 全 installed ok
      （裸 root 无 /bin/sh 时 postinst 挂，chrootless 即正解，非包装缺陷）；
   ② `soffice --headless --version`（+ ldd soffice.bin 0 not found）；
   ③ 一次最小真实调用：txt→pdf、csv→xlsx、xlsx→csv 回环（内容比对）。
2. **三件套绿 → 立刻 cp 产物进 /work/output、写 BUILD_NOTES、出
   [产物就绪]/[验证通过] 声明**。此后 UNO socket 桥（soffice --accept=
   socket + pyuno connect 报 Binary URP bridge disposed）、Basic 宏
   headless 触发、python script provider 实跑——**全部是容器环境敏感项，
   一律写进 NOTES"建议深挖项"，本轮禁止追**。本单追了 12 分钟没追出来，
   chunk 1001 强停，4 小时全绿工作被记 failed。
3. 若走 verify.sh 脚本口径，务必输出 `RESULT pass=N fail=0` 机读行——
   stage5 收尾预算闸门只认它，绿了不报=闸不存在。

## 与 23.2 姊妹篇的划界速查

| 维度 | 23.2（rpm） | 本篇（deb） |
|---|---|---|
| scripting | 可 --disable（rpm 路线实测通过） | **必开**（坑 B） |
| 打包器 | rpmbuild/宏 | epm+deb 后端（坑 C） |
| chmod 坑 | 未见 | 必撞（坑 A，镜像越新越狠） |
| JDK | 探到即 WARNING 可混 | full jdk 硬需求（jawt） |
| zlib 三补丁 | wpft{draw,calc,impress}.mk +zlib | 同一补丁二次复现（26.2.x 通病，与本版本区间无关则上游 master 已修） |
| tarball | 149 项 | 152 项（+$() 展开坑） |
