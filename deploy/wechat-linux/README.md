# Linux 微信试点

**试点暂停。** 本页保留部署与排障记录。当前生产微信由本机 Windows 通道承载。[当前迁移安排](../../docs/30-交付与运维/微信客户端与Nexus服务迁移至Linux实施方案.md#当前进度与执行顺序)

Ubuntu 24.04 试点使用 `tigervnc-standalone-server`、`tigervnc-tools`、`openbox`、`fonts-noto-cjk`、`dbus`、`dbus-x11`、`python3-pyatspi` 和 `x11-utils`。最小系统还需补齐微信运行库，包括 `libpulse0`、`libatomic1`、`libnss3`、`libegl1`、`libwayland-egl1`、`libwayland-cursor0` 和对应 X11、Mesa 依赖。从腾讯官网选择与主机架构匹配的安装包，记录实际版本和下载摘要。客户端以专用用户 `nexus-wechat` 运行，持久化目录为 `/var/lib/nexus-wechat`。[腾讯官网下载](https://linux.weixin.qq.com/) · [Ubuntu libpulse0](https://packages.ubuntu.com/noble/libpulse0)

将此目录的 shell 脚本安装到 `/opt/nexus-wechat-pilot/`，属主 root，权限 0755。将 service 和 slice 单元安装到 `/etc/systemd/system/`。创建普通服务账号和仅该账号可访问的 home 及 `.vnc` 目录，使用 `tigervncpasswd` 生成该账号的密码文件，权限 0600。执行 `systemctl daemon-reload` 后启动 `nexus-wechat-pilot-client.service`，它会拉起桌面。使用 SSH 转发连接服务器回环端口 5905，测试微信账号通过手机扫码登录。[TigerVNC 说明](https://manpages.ubuntu.com/manpages/noble/man1/tigervncserver.1.html)

开启桌面后，可将 `probe-accessibility.py` 安装到同一部署目录，以 `nexus-wechat` 身份用系统 Python 执行。探针默认统计可访问控件角色，单次最多访问 20 个节点，可通过 `--max-nodes` 调整。登录会话上的探查应事先核对授权，并与账号持有人约定。登录后需单独验证消息和会话字段，以及查看器断开、重新连接和客户端重启时的行为。试点保留人工启动，以便账号持有人决定何时重新登录。该台主机的试点内存软上限为 768 MiB，硬上限为 850 MiB，另有 128 MiB swap、0.8 个 CPU 核和 512 个任务的上限。复核运行状态时记录试点 cgroup 的 `pids.peak` 和 `memory.pressure`，并按客户端退出时间核对内核日志中的 PID 控制器拒绝记录。

探针加上 `--capabilities` 可统计可编辑状态、非空无障碍 ID 数量，以及文本和选择等接口。输出限于角色和计数。无障碍 ID 需要另行验证与真实会话、消息的对应关系。隔离测试可用 `--session-file` 指向自己的图形会话配置。

停止试点时执行 `systemctl stop nexus-wechat-pilot-client.service nexus-wechat-pilot-desktop.service`。试点通过真实消息、确认、去重和回退验收后再部署正式通道。具体切换顺序见 [迁移方案](../../docs/30-交付与运维/微信客户端与Nexus服务迁移至Linux实施方案.md)。
