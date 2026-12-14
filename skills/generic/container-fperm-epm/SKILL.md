---
name: container-fperm-epm
type: layer1-infra
allowed-tools: [execute, read_file]
description: |
  龙芯容器构建两大通用坑：① root 身份 chmod -R / tar 解包目录报
  "Cannot change mode / changing permissions ...: Operation not permitted"
  （fchmodat2 新 syscall × 老 docker seccomp）——fakeroot / 非递归改写 /
  GNUTAR 包装件三条解法；② epm 出 deb 的 Depends 双版本约束
  "(>= a, <= b)" 被现代 dpkg 拒收。以下场景读这条：tar/dpkg-deb -x/bsdtar
  随机 EPERM、构建脚本 chmod -R 挂、epm -f deb 后 dpkg-deb 报
  "version contains '<'"。与具体软件无关，新镜像 × 老 docker 组合必撞。
---

# 容器文件权限假象（fchmodat2）与 epm-deb 双版本死穴

> 引擎分界（12-12）：docker ≥29（seccomp 新档认 fchmodat2）上
> **本坑不存在**——先跑下方三步鉴别（2 秒）再决定绕路，别按
> 惯性上 fakeroot。老引擎（18.09 级 seccomp 旧档）才需要本节
> 解法。判别以执行机现场 `docker version` 为准，勿凭记忆。

## 症状指纹（先对表再怀疑权限）

loongnix 25.1-rc1 类新容器（glibc 2.41、tar 1.35、dpkg 1.22）跑在老 docker
（18.09 seccomp 默认档）里，root（uid=0，CapEff 完整）仍会出现：

```text
tar: <dir>: Cannot change mode to rwxrwxr-x: Operation not permitted
chmod: changing permissions of '<dir>': Operation not permitted
dpkg-deb -x 部分包失败（凡包内有 0770/0775 模式目录即中）
```

与真权限不足的分野：**单条 `chmod 755 <dir>` 全成功，`chmod -R` 必挂**。

## 机理与三步鉴别（2AED0F 实测路径，每步有判别力）

新 tar/glibc 对目录批量改模式走 `fchmodat2`（内核 6.6 引入）等新 syscall；
老 docker seccomp 白名单不认 → 直接 EPERM，与文件属主/能力无关。

```bash
mkdir -p /tmp/fp/sub && touch /tmp/fp/sub/f
chmod -R g-w /tmp/fp; echo rc=$?        # ① EPERM → 不是属主问题（root 新建自己的树也挂）
chmod g-w /tmp/fp/sub; echo rc=$?       # ② 成功 → 单条与递归路径不同 = syscall 指纹
fakeroot chmod -R g-w /tmp/fp; echo rc=$?  # ③ 成功 → 定案（fakeroot 拦下调用记账不落）
```

三测各花 2 秒，比对着 tar 源码瞎调参数省一小时。

## 解法（按场景选）

1. 解包/安装侧：`fakeroot tar -x ...`、`fakeroot dpkg-deb -x ...`（实测
   ok=30/fail=0；lintian/mono 专篇的 fakeroot 孤例即此坑的局部记录）。
2. 构建系统注入点：configure/autogen 传 `GNUTAR=<包装件>`，包装件内部
   走 python tarfile（实测可行）或 `tar --no-same-permissions`+事后单条补
   chmod；LO 的 config_host.mk `GNUTAR=` 直接生效，上游脚本零改动。
3. 上游脚本里的 chmod -R（自己可改时）：改
   `find <dir> \( -type f -o -type d \) -exec chmod <mode> {} +`
   ——非递归单条路径合法；必须排除 `-type l`（dangling symlink 会让
   chmod 以"cannot operate on dangling symlink"报错拖挂 recipe）。

## 雷中雷

`-exec chmod` 跟随符号链接：解包产物里凡有悬空 .desktop 符号链接，chmod 会
先报 cannot operate on dangling symlink——先剔 `-type l` 再谈其它失败。

## epm 出 deb：Depends 双版本死穴

epm 4.2（2007 年代 ESP Package Manager）把 `%requires 名字 ver rel` 渲染成

```text
Depends: x (>= 26.2.7.3, <= 26.2.7.3-3)
```

现代 dpkg/dpkg-deb 直接拒收：

```text
dpkg-deb: error: ... 'Depends' field, reference to 'x':
version contains '<' instead of ')'
```

实测各形式（loongnix 25.1 容器，epm 4.2-12）：

| %requires 形式 | 渲染结果 | dpkg 判定 |
|---|---|---|
| name ver rel（三 token，生态惯例） | (>= ver, <= rel) | 拒收 |
| name ver（两 token） | (>= ver) | 合法 |
| name（单 token） | 裸名 | 合法 |
| name >= ver 等带操作符 | EPM-FAIL 不出包 | 不可用 |

处置：出包前把多 token 约束降为「名 + 单一版本约束」（丢上限；
精确版本场景可退成 `= ver` 形态自行实测）。项目内改法=在生成
%requires 行之前做重写（LO 的位置：solenv/bin/modules/installer/epmfile.pm
的 debian_rewrite，见姊妹专篇 libreoffice-262-loongnix-251-deb）。
判定命令一行：`/usr/bin/epm -f deb <pkg> <lst> -vv 2>&1 | grep dpkg-deb`。

## 触发面

不止 LibreOffice——凡构建链含 tar 解包批量目录、dpkg-deb -x、chmod -R
收尾、epm 出包的项目都会撞（CUPS 系等 epm 用户同理）。新执行机/新镜像
进池时，先跑上面三步鉴别 2 分钟，能把这类坑从"玄学 debug"变成已知指纹。
