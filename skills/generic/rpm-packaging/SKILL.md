---
name: rpm-packaging
type: layer1-infra
description: |
  rpm 系（openEuler/Loongnix Server）打包与验收通用流程，尤其 loongnix-build 系镜像内。
  以下场景读这条：rpmbuild 报 Macro _install_langs has empty body、debug_package 阶段
  gdb command not found、rpm --root 验证报 libc 依赖缺失、spec 的 %changelog 日期被拒、
  CFLAGS 传不进 rpmbuild、产物 release 尾巴(.lns23)与目标系统名不一致；
  rpmbuild 报 "Name field must be present in package"（spec 含中文注释+POSIX locale）、
  --short-circuit 后 %files 报 Could not open filelist、brp-compress 致 man 页 File not
  found、openEuler 找不到 audit-libs-devel、%prep 解包成功但 %install 报 chmod
  cannot access（buildroot 被自动清空）；
  打包带 systemd 服务的守护进程（Type=notify、ExecStartPre 预初始化）、服务启动报
  "Failed to open the bootstrap file"、MY-010455、datadir 半成品死循环、状态目录
  属主问题——一律先看本条"服务包目录属主"节。
allowed-tools: [execute, read_file]
---

# rpm 打包通用坑与验收（龙芯 loongnix-build / openEuler 镜像实测）

## 起手：rpmbuild 两个镜像级必修（任何项目都要）
1. **`_install_langs` 空宏**：症状
   `error: /etc/rpm/macros.image-language-conf: line 1: Macro %_install_langs has empty body`。
   根因是容器镜像里该文件写成了 `%_install_langs `（空值），影响所有 rpm 命令。
   规避：命令行加 `--define "_install_langs %_null"`。
   ⚠ 传 `%{nil}` 无效（11-26 libreoffice 案实测勘误，旧口径纠错）：`%{nil}` 本身
   就展开成空 → rpm 照样报 empty body；`%_null` 才是 rpm 内建的非空"空值宏"。
   ⚠ 别试 spec 里 `%undef _install_langs`——rpm 报 `Unknown tag`，实测无效（lsx 案取证）。
2. **debug_package 缺 gdb**：症状 `gdb-add-index: gdb: command not found`。
   Loongnix/openEuler 镜像默认启用 debuginfo 子包并调 gdb 建索引，构建镜像通常无 gdb。
   规避：spec 首行 `%global debug_package %{nil}`（不装 gdb、不动系统包）。

## spec 写法要点
- `%changelog` 日期**先跑 `date` 再写**（容器年份与记忆年份翻过车： bogus date in %changelog）。
- 上游 Makefile 用普通赋值 `CFLAGS = ...` 时，rpmbuild 环境的 CFLAGS 注入**不生效**；
  spec 不要画蛇添足传 `CFLAGS=`，保持上游编译口径（引入 %optflags 反而可能带来
  -flto 与新架构 flag 交互的未知变量），记入已知限制即可。
- 源码 tarball 名对齐 `Name-Version.tar.gz` 惯例，Source0 指它，rpmbuild -bb 走标准流。
- **解包/生成 buildroot 内容只准放 %install，禁放 %prep**（11-24 nacos 案实测）：
  rpm 4.18 在 `Executing(%install)` 脚本开头自动 `rm -rf %{buildroot}` 重建——
  %prep 里辛苦解进 buildroot 的东西会被整个清空，症状是 %install 报
  `chmod: cannot access '.../*.sh'` 而 %prep 日志明明解压成功。正解：%prep 只留
  空 %setup 或干脆不解，`tar xzf %{SOURCE0} -C %{buildroot}%{destdir} --strip-components=1`
  放 %install 开头自己执行。
- **spec 全文 ASCII-only**（11-24 MySQL 案）：容器 locale 常为 `LC_CTYPE="POSIX"`，
  rpm 4.18 解析器遇中文注释会中断 header 解析——报错极具误导性：
  `Name field must be present in package`（像整个文件没被读）。自检法：
  `grep -vP '[^\x00-\x7F]' spec > /tmp/t.spec` 后 `rpmspec -P` 能过即坐实；
  处置=注释改英文并在文件头留 `NOTE: keep this file ASCII-only`。
  同族：%changelog 正文别出现 `%` 开头的词（被当段/宏，报 `second %install`）。
- man/info 页在 `%files` 必须带通配（`mysql.1*`）：brp-compress 在 %install 后
  把它们就地压成 `.gz` 改名，硬写原名必报 `File not found`。

## 真依赖手工声明（AutoReq:no 的另一半，12-09 BE4E0A 实测）
`AutoReq: no` 挡假依赖（Termux/s6 毒）的同时把**真依赖也静音**
——实测该 rpm 的 Requires 只剩 /bin/sh，dnf install 不会替用户
补任何内嵌库，首跑 ImportError。所以定式必须两步都做：
1. 关自动扫描（AutoReq:no，防假毒）✓ 大家都做了
2. **手工列真 Requires**（多数人漏了）：交付前跑一次全树
   `ldd | grep "not found"` 盘点（口径见 build-notes-standard
   《交付纪律》外依全量扫描条），把由系统提供的缺失库写进
   spec：`Requires: libtiff.so.6()(64bit), libjpeg.so.62()(64bit), …`
   映射查询用 `rpm -qf /usr/lib64/<库>` 现查（龙芯实测：
   libsharpyuv/demux/mux 随 libwebp，openjp2→openjpeg2）。
包内自带的第三方库（bundled libheif 类）不算依赖不声明；
RUN.md 仍保留同款 dnf 命令表（tar.gz 形态用户与 rpm 报错兜底两用）。

## 服务包目录属主（daemon + systemd 预初始化必读，MySQL 9.7.4 案 2026-11-23 容器实锤）
凡打包对象是**降权运行的守护进程**（User=mysql 这类）且带首次启动自初始化
（ExecStartPre=+pre_script → `mysqld --initialize` 这种），必查两件事：

1. **rpm 不会重置装前已存在目录的属主**——目标机若残留过 mariadb/旧版本包，
   `/var/lib/mysql-files` 之类状态目录就是 root:root 750，包装上去纹丝不动。
2. 预初始化脚本常把临时 init-file 写进这类 root-only 目录，再让**降权后的
   daemon 去读** → 静默失败（如 `[ERROR][MY-010455] Failed to open the
   bootstrap file ...`），初始化留下"目录骨架在、系统表没建成"的半成品；
   而 pre 脚本判断是否初始化过只看数据目录存不存在 → **之后每次启动都跳过
   重来，永远卡死**，restart 无解。

修法（spec %post 里，幂等一行专治残留目录）：
```sh
# 对 pre 脚本会用到的每个状态目录，比照 /var/run/mysqld 的既有先例：
install -d -m 0750 -o mysql -g mysql /var/lib/mysql-files   # 例：MySQL
```
`install -d -o -g` 与 rpm 目录落盘不同：**已存在的目录也会把属主掰正**，
正好补上 rpm 那个"既存的不动"行为缺口。

交付前 30 秒冒烟（干净容器）：`mkdir -m750 <状态目录> && chown root:root`
模拟残留 → `rpm -Uvh --force` 重装 → 手跑 pre 脚本 → 断言初始化产物完整
（如 `<datadir>/mysql/user.ibd` 存在）且日志无 bootstrap 失败行。

已中招机器的救法（存量交付附带）：chown 归位 → **清空半成品数据目录**（必须，
否则 pre 永不重来）→ restart → 从 error log 取初始 root 密码。

## 验收口径（薄，rpm --root 隔离装）
裸 `rpm -ivh --root=暂存根` 会报 `libc.so.6()(64bit) is needed`——暂存根里没有
glibc 文件树，依赖探针扫不到，这是夹具局限不是包错。套路（lsx 案实测）：
```sh
# 借宿主 rpm 库做 dbpath（注意宿主路径是 /usr/lib/sysimage/rpm，不是 /var/lib/rpm）
cp -a /usr/lib/sysimage/rpm/. db-$$/
rpm -ivh --nodeps --root=/work/verify/root-$$ --dbpath=db-$$ <pkg>.rpm
rpm -ql --root=... --dbpath=db-... <pkg>          # 确认落点
# 依赖可满足性对宿主库判（不看暂存根）：
rpm -qp --requires <pkg>.rpm
rpm -q --whatprovides 'libc.so.6(GLIBC_2.36)(64bit)'
```

## release 尾巴与目标系统的关系
产物 rpm 的 release/dist 尾巴（如 `.lns23`）**跟随构建镜像**，不跟随任务标注的目标系统名。
用 loongnix-build:23.2 镜像编 openEuler 目标任务，出包就是 `.lns23`——同 glibc 基线（都 2.38）
时可正常安装使用，但验收/上架记录里要如实写构建镜像，别按目标名猜尾巴。

## 快速迭代打包：别信 --short-circuit（11-24 MySQL 案实测）
`rpmbuild --short-circuit -bb` 意图只跑 %files/打包，实测**连 %install 一起跳过**
（与 --help 里 "skip straight to specified stage (only for c,i)" 的预期不符），
症状=`%files` 报 `Could not open %files file .../filelist-*.txt` 且日志无
`Executing(%install)`。正解=派生 smoke spec：脚本把正式 spec 的 %build 段替换成
`ln -sfn <已建树> release`，正常 -bb——%install/%files/打包全部真实执行，只省编译。
正式交付仍用原 spec 完整跑一遍（smoke 通过≠交付路径验证过）。

## rpmbuild 禁并发（12-09 hermes 19B611 案：墙钟前最后 8 分钟白烧）
同容器**同时跑两个 rpmbuild（哪怕 spec 不同）会互踩默认
buildroot**（~/rpmbuild/BUILD、SOURCES 共享）：症状是离奇的
%install 半途失败/文件消失/build 目录内容互串，报错指向的
spec 往往无辜。处置：同一时刻只许一个 rpmbuild——后台化模板
里串行进队（前一个 rc 文件出现才发下一个），确需并行用
`--define '_topdir /work/build/rpm-<tag>'` 给每个实例独立
树（%install 大树项目注意 _topdir 隔离还省重复解包）。
教训形态：该单 17:21 双发互踩双双失败，清账重跑单发时
距墙钟只剩不到一轮 rpmbuild 的时间——19B611 就此死在
verify 已见 PASS 的门口。

## 发行版包名差异速查
- openEuler 24.03 系：`audit-libs-devel` 不存在，包名 **`audit-devel`**
  （Loongnix Server 23.x 用 audit-libs-devel）；dnf 报 No match 先互为镜像找一遍。

## Loongnix BRP 双雷：shebang 改写与自构建解释器（12-01 两单 CPython 对照实锤）

自构建新版语言运行时（python/node/go 类）进 loongnix rpm，`brp-mangle-shebangs`
必撞两件事（openEuler 无此 BRP，别白防）：
1. **abort**：stdlib/test/pip vendor 里天然有 `#!/usr/bin/env python` 裸
   shebang（rot_13.py、test_lib2to3/data/*、distro.py 等），BRP 判
   `*** ERROR: ambiguous python shebang` 直接 abort %install。
2. **改写反而造毒**（12-01 python-3.13 单实锤）：BRP 把 `env python3`
   改写成 `#!/usr/bin/python3` = 指向**宿主系统解释器**（如 3.11），
   对自构建运行时是破坏动作；且 findrequires 会把这些 shebang 抽成
   `Requires: /usr/local/bin/python`（包内不提供裸名，PEP 394）——
   出包后 `rpm -qp --requires` 见不可满足依赖，根源就是它。

策略两案（12-01 F9F337 vs 0F81A1 同雷不同拆，均有实测背书）：
- **首选（新证据）**：整条关死 `%global __brp_mangle_shebangs %{nil}`——
  shebang 保持 env 形态后 requires 毒也自然消失，0F81A1 的
  smoke spec（+1430s 90 秒验通 %install/%files/BRP 链）+ 正式 spec
  双份交付，requires 干净。
- 保守：`%global __brp_mangle_shebangs_exclude '(路径正则)'` 点名放行
  （F9F337 用此法出包成功，但 requires_exclude + 自声明 Provides
  还得配套补）。
- 通用前置动作：改完 spec 先跑 **smoke spec 快验**（%build 换 ln -s
  已建树，见"快速迭代打包"节），90 秒验 BRP 链，别拿 40 分钟全量
  rpmbuild 试错。

## Loongnix 特有 BRP：check-desktop-files（11-26 libreoffice 案实测）
Loongnix 的 `/usr/lib/rpm/loongnix/macros` 在 `%__os_install_post` 挂了自家
`check-desktop-files`（Fedora/openEuler 没有这条），对 buildroot 里的 .desktop 直接跑
desktop-file-validate——**不认 `dont_check_desktop_files` 宏**（上游想靠它跳过，实测无效）。
症状：`file does not exist → Validating <...> failed! → Bad exit status (%install)`，
多发于 spec 只放"指向 /opt 的符号链接 .desktop"的包（LO freedesktop-menus 即此）。
正解：rpmbuild 追加 `--define "__brp_check_desktop_files %nil"`——只关这一条 BRP，
strip/压缩/rpath 全保留。⚠ 别抄 `--define "__spec_install_post %nil"`：那是全关，
debuginfo/strip 一起没，产物失真。验证姿势：先写最小 spec（一个悬空 .desktop 链接）
rpmbuild 复现失败/加 define 成功，再落到构建系统调用处。
openEuler 上无此坑，别白加。

## 别做的事
- 不为消 debuginfo 报错去装 gdb（改 spec 一行 vs 动镜像）；
- 不手改 /etc/rpm/macros.* 系统文件（--define 传参即可，改镜像会漂）；
- 不在 rpmbuild 前省 `make clean`（残留 .o 会混进 debug 列表报怪错）。
- ⚠ 12-01 复核勘误：loongnix 镜像 `/etc/rpm/macros.image-language-conf`
  的 `Macro %_install_langs has empty body` 是**固有伴随噪音**——rc=0
  的成功构建日志里照样每次 rpm 子进程刷一遍（F9F337 成功轮实证）。
  `%global`/`--define` 都消不干净、也不拦构建，别为它调试、别动 /etc；
  %install 真死因去看它旁边的 BRP ERROR 行（shebang 双雷/桌面检查）。

## 12-15 夜 MySQL 9.7.4 ABI1.0 复编实证补充（4 轮 rpmbuild 教训）

### spec 注释里的 %section 名仍被识别为段头（rpm 4.14）
症状：`error: line 33: second %install`——注释行写了"%install 段 cp"被当第二个段头
处置：注释里避免写 %install/%build/%files 等段名，改用"install 段"等纯文字

### BuildRequires 中文值被当包名
症状：`Failed build dependencies: 无 is needed by ...`
处置：无构建依赖时整行注释掉 `# BuildRequires`，别写"无"

### %files 必核 staged 实际布局（别按 RPM 布局猜）
症状：File not found: usr/lib64/mysqlrouter、usr/share/mysql*、unitdir/*.service
根因：cmake INSTALL_LAYOUT 默认 TARGZ（lib/ 非 lib64/，plugin 在 lib/plugin/，
private 在 lib/private/，无 systemd unit 生成）；spec 按 RPM 布局假设写全落空
处置：**先 ls staged 实际目录再写 %files**；systemd unit staged 无则手写最小版
通用：凡 cmake/make install DESTDIR 产物打包，%files 必核实际路径

### build-id 与 devtoolset 包冲突
症状：rpm -ivh 报 file /usr/lib/.build-id/... conflicts with devtoolset-10-libstdc++
处置：rpm -ivh --replacefiles（或 spec %exclude .build-id 目录）

### %changelog 星期要对
2026-12-15 是周二（Tue）非周一（Mon），rpm 校验星期与日期匹配

## 12-16 四经典项目实证增补（redis/nginx/leveldb/ripgrep，rpm 4.14 / lns8）

### spec 宏展开不区分注释（nginx 案，比 %install 段头坑更隐蔽）
注释里写 %configure 被真展开成整套 GNU 安装参数注入 shell → nginx 手写 configure
对未知选项 exit 1。**spec 注释中绝对不要出现任何宏名**（%configure/%install/%build 同理）

### %% 转义与占位符（nginx man 页静默错）
源码占位符 %%PREFIX%% 在 spec 里要写 **%%%%PREFIX%%%%**（%% 是 RPM 转义%）；
写 %%PREFIX%% 展开成单 %PREFIX% 与源码不匹配 → sed 静默不替换，打包"成功"但 man 残留。
复核：rpm2cpio 解包 zcat grep %% 零残留

### brp-compress 压 man 页
%files 精确名 nginx.8 必 File not found（%install 却 rc=0）→ 通配 nginx.8*

### %license/%doc 规矩（rpm 4.14，ripgrep 案）
- %license 一行一文件（一行多文件报 More than one file on a line）
- %doc 整目录与逐条 %license 重叠报 File listed twice → 逐文件列不整目录

### debugsourcefiles.list 空（leveldb/ripgrep 两案同坑）
已 strip 产物或相对路径构建 → find-debuginfo 收集不到源 → Empty %files file 报错。
`%global debug_package %{nil}`（代价：无 debuginfo 子包，记已知限制）

### 上游 install 目标缺陷两型（leveldb 案）
- 从不 install 的工具（leveldbutil）→ spec 手工 install -m 0755
- cmake 构建目录 RPATH 污染 → configure 加 -DCMAKE_SKIP_RPATH=ON，objdump 复核

### 无 DESTDIR 的上游（redis 案）
make install DESTDIR=... rc=0 但目录空（上游只认 PREFIX）→
spec 用 make install PREFIX=%{buildroot}%{prefix}（无运行时路径依赖的工程安全）

### Requires 包名跨发行版张冠李戴（redis 案）
openssl1-libs 是 fedora/rhel9 命名；lns8 的 1.1.1g 由 openssl-libs 提供。
**Requires 写前 rpm -qf 实际 .so 反查包名**，别凭 RHEL 习惯写

### 验证夹具三坑（redis/nginx 案，非产品缺陷）
- rpm -ivh --test 已装包报 already installed ≠ 依赖失败 → 改 rpm -qp --requires 反查
- rpm -q --whatprovides 不解析带版本约束的依赖串 → 自写 name op ver 拆解+sort -V
- objdump -f 架构名带尾逗号（Loongarch64,）→ awk -F'[:,]' 切分
