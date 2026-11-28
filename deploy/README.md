# Nexus 发布操作

Jenkins 控制器与 Linux agent 部署在现有 Ubuntu 主机。控制器只发布回环端口 18080。运维通过 SSH 本地转发访问登录页，首次登录使用 Jenkins 卷中 `secrets/initialAdminPassword`，完成管理员账号设置后妥善保存恢复信息。Jenkins 的运行和升级使用 [Compose 配置](jenkins/compose.yaml)。服务端持久卷包含凭据，备份按敏感数据保管。

Linux 作业只构建维护者控制的分支。控制器执行槽为零，独占 agent 使用普通用户、专用 rootless Docker 和 systemd 资源限制。接入新主机时准备 Java 21、Python 3.12、venv、uidmap 和 Docker rootless extras，安装 Pipeline、Git、JUnit 与 Gitee 插件。在控制器就绪后，从部署目录以 root 运行 [agent 安装脚本](jenkins/setup-agent.sh)，参数为应从 CI 屏蔽的本机公网地址。业务网段、云元数据和宿主 Docker 权限隔离后再启用任务。构建时观察 `memory.events`、可用内存、swap 和业务延迟。将任意外部 PR 接入同机执行器前，须另提供可销毁的隔离节点。Windows 通道用干净检出和 Docker 运行 `uv run --locked python scripts/ci_integration.py --channel`。

首轮作业轮询维护者功能分支。合入后将 Compose 的 `NEXUS_CI_BRANCH` 设为 `main`，重建控制器并停用旧分支作业。轮询通路适合内网控制器；启用 Gitee Webhook 与 PR 状态回写时，在 Gitee 配置仅用于本仓库的凭据和可达的 HTTPS Webhook 路径，保持 Jenkins 管理入口只对运维开放。

## 预发布验收

隔离环境使用 [staging 数据服务](staging/compose.yaml)、回环端口 18101 上的[模型替身](staging/model_stub.py)及独立的测试凭据。`nexus-ci-runner` 的 rootless 网络使用 198.18/15 中的专用子网。若云端无法访问镜像源，运维可将 CI 指定版本的 PG、Redis 和 Ryuk 镜像导入这个 daemon，再验证实际运行的镜像摘要。

首轮演练的主机工作目录为 `/opt/nexus-ci/staging`。其中的发布和验收脚本由 root 管理。已有成功构建后，由发布负责人运行 [promote.sh](staging/promote.sh)，传入作业名、成功的构建号、完整 Git SHA 与预期当前版本。脚本从该 Jenkins 构建取归档，使用仅限 staging 的密钥签名并离线安装，验证系统服务和带令牌的 API，然后重复投递同一合成消息并核对数据库、Outbox、Redis ACK。[消息验收脚本](staging/smoke.py)

## 制品晋级

1. 从通过 CI 的构建下载归档，核对 Git SHA、JUnit 报告和 Jenkins 构建号。发布负责人在受信任环境用 `ssh-keygen -Y sign -f <签名私钥> -n nexus-release <归档>` 签名，记下 `sha256sum` 输出。私钥保存在构建用户权限范围以外。目标机的 `release-signers` 采用 OpenSSH allowed_signers 格式，每行以 `nexus-release` 和公钥开头。
2. 每个环境设独立服务账号（生产 `nexus`，演练 `nexus-staging`）。准备 Python 3.12、venv、OpenSSH、systemd 与 root 管理的 [发布入口](release.sh)。配置分别在 `/etc/nexus` 和 `/etc/nexus-staging`，包含签名公钥清单和 `releases/<sha>.env`。环境文件权限 0600，按[模板](platform.env.example)填入该环境的实际值。staging 使用独立 PG、Redis、内部令牌和模型替身。
3. 在目标机执行 `release.sh --staging prepare <归档> <签名> <SHA256>`，验签后离线安装。维护窗口执行 `release.sh --staging activate <新提交> <当前提交或none>`。API 监听回环 18000，探针核对数据认证和内部接口。保留上版，演练 `release.sh --staging rollback <上个提交> <当前提交>`。相同操作去掉 `--staging` 即为生产操作，端口为 8000。
4. 生产激活前完成兼容性、备份恢复、Windows 双向隧道和通道交接。首次切换须停止 Windows 平台和后台任务。迁移中途失败时记录实际 revision，再按演练结果恢复。回退命令只切换应用、服务定义和相应配置，数据库保留当前进度，须事先用上版验证 schema 兼容。线上样例回执和队列水位随发布记录保存。[切换与恢复手册](../docs/30-交付与运维/微信客户端与Nexus服务迁移至Linux实施方案.md)
