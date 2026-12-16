---
name: nginx-1262-abi10-lns84-build
type: layer2-build
allowed-tools: [execute, read_file]
description: |
  nginx 1.26.2 源码构建与 RPM 打包：Loongnix Server 8.4 / ABI1.0 / loongarch64 /
  系统 GCC 8.3。触发词：nginx abi1.0、lns8 nginx、nginx configure 不存在、
  nginx invalid option --host、nginx spec %configure 宏、%%PREFIX%% 占位符。
  手写 configure（非 autoconf）工程旧世界案例。
---

> 通用件指针：环境普查见 `generic/abi10-toolchain`；spec 宏展开坑见
> `generic/rpm-packaging-abi10`。本篇只留 nginx 特有配方。
> 案源：T-20261216044939-FAB571（success，阶段5=1610s，rpm+src.rpm+tar.gz 7 件）。

## 关键结论

1. 系统 gcc 8.3 足够，产物不链 libstdc++（objdump NEEDED 实证）→ 无 GLIBCXX 携带作业
2. **nginx 的 configure 是手写的**（auto/options 对未知选项 exit 1，不像 GNU 忽略）
   → **绝对不能用 RPM %configure 宏**（会注入 --host/--build/--mandir 等 GNU 参数直接炸）
3. configure 参数基线：`./configure --prefix=/usr --sbin-path=/usr/sbin/nginx
   --conf-path=/etc/nginx/nginx.conf --with-http_ssl_module --with-http_v2_module
   --with-cc-opt="-O2" --with-ld-opt="-Wl,-z,relro"`（只传 nginx 认识的）

## 踩坑速查（5 坑全修）

| 坑 | 症状 | 修法 |
|---|---|---|
| **git 仓库缺根级文件** | /work/src/configure 不存在（rc=127）；git ls-files 仅 504 项，根级 configure/html/man/CHANGES/LICENSE 均不在 index | nginx 的 git 镜像把根级 configure 落进 auto/（字节一致 cmp 实证）；构建树=仓库+cp auto/configure ./configure+上游 tarball 补 html/man 等。**先 diff -rq 证明 src/+auto/ 与上游同源再补** |
| **spec 注释 %configure 被真展开** | ./configure: error: invalid option "--host=..."（我没写的参数） | RPM 宏展开不区分注释行！注释里写"configure 宏"别写 %configure 字面量 |
| man 页压缩 | %files %{_mandir}/man8/nginx.8 File not found（%install 却 rc=0） | brp-compress 压成 .8.gz；%files 用通配 nginx.8* |
| **%%PREFIX%% 静默不替换** | sed 's\|%PREFIX%\|...\|' 单 % 与源码 %%PREFIX%% 不匹配，打包"成功"但 man 残留占位符 | spec 中 %% 是转义；占位符写 **%%%%PREFIX%%%%**（四个%）。复核：rpm2cpio 解包 zcat grep %% 零残留 |
| dnf repolist 挂死 | 某仓库连接失败反复重试 >180s 被 SIGTERM | 别跑 repolist；直接 dnf -y install 具体包+后台化+rc marker |

## 验证口径

rpm 实装 → nginx -t（自写最小 nginx.conf 含 events 块）→ 起服务 curl 200 →
man 页占位符零残留 → 干净关停。夹具注意：heredoc 写 nginx.conf 时 $nginx_version
要转义 \$（set -u 下 bash 抢先展开会 unbound variable）。