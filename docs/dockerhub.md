# Speedo Panel

单服务器 Docker 容器管理面板。为家里一台 NAS / 小主机 / 云服务器设计：
打开网页就能看容器状态、启停重启、查日志、管镜像、检查并一键更新，
手机和电脑都好用。

作者：Speedo

## 界面预览

![概览](https://raw.githubusercontent.com/speedoa/speedo-panel/main/docs/screenshots/overview.png)

![容器](https://raw.githubusercontent.com/speedoa/speedo-panel/main/docs/screenshots/containers.png)

![风格](https://raw.githubusercontent.com/speedoa/speedo-panel/main/docs/screenshots/styles.png)

<p align="center"><img src="https://raw.githubusercontent.com/speedoa/speedo-panel/main/docs/screenshots/mobile.png" width="360" alt="手机端概览"></p>

## 功能

- **概览**：CPU / 内存 / 磁盘 / 实时流量动态指标与曲线，
  常用容器（按 CPU 排序，电脑显示 8 个、手机显示 12 个），待更新列表；
  占用进度条 75% 以上橙色提醒、90% 以上红色预警
- **容器**：状态、CPU、内存、运行时长；搜索与筛选（运行中 / 已停止 / 有更新）；
  启动、停止、重启、日志；批量操作。点容器看详情（端口映射、挂载、
  环境变量、网络、重启策略一页看全），映射到宿主机的端口可直接点开
  打开对应网页（按你打开面板的地址拼链接，443/8443/9443 自动走 HTTPS），
  还能开网页终端在容器里敲命令（一次一条；精简镜像没有 shell 时会报错）
- **一键更新**：面板自己检查镜像更新（对比本地与仓库 digest），
  更新时拉取新镜像并按原参数重建容器（环境变量、挂载、端口、网络、
  重启策略、内存上限全部保留），带进度条，失败自动回滚旧容器。
  面板自身也能在面板里更新：点面板容器的「更新」，临时辅助容器接手
  重建，期间面板短暂断开后自动重连，账号和数据保留，失败自动回滚
  旧版（面板自身不参与一键更新和批量更新，需单独更新；v1.0.8 起支持，
  从更早版本升级到 v1.0.8 仍需手动拉取重建一次）
- **禁更名单**：不想被更新的容器加进名单，批量更新和一键更新全部都会跳过
- **镜像**：上方磁盘卡片（已用 / 总量、镜像占用、可回收空间），
  使用中 / 未使用 / 无 Tag 筛选，单个删除与一键清理（删除前都有确认卡片）；
  点镜像名看详情（创建时间、大小、架构、入口、被哪些容器引用、每层大小）
- **资源**：卷（每个卷占多少、被哪个容器用，无主卷可删、可一键清理
  无主匿名卷）、网络（驱动、子网、挂了哪些容器，空网络可删）
- **操作记录**（在「设置」页底部）：更新、删除、清理、备份、终端、
  登录，带时间与成功 / 失败；默认只显示最近 10 条，可展开看全部（最近 200 条）
- **备份管理**：一键备份全部容器的完整创建参数到面板数据目录，
  列表里可恢复（只重建缺失容器，已存在的跳过）、删除，
  也可导出 YAML（docker-compose）拿去别的机器恢复
- **容器图标**：设置页可切换首字母（默认，轻量）/ 真实图标，
  真实图标按容器 label 与镜像名匹配图标库，匹配不到回退首字母
- **更新日志**：面板更新后首次进入弹出本次更新内容，设置页可随时查看
- **四套界面风格**：海报墙（默认）、指挥舱、极简排版、经典卡片，
  风格页预览手机与电脑统一显示 4 张示例卡片；
  浅色 / 深色 / 跟随系统，自动记住选择
- **手机端**：顶部一个主题图标点按循环切换浅色 / 深色 / 跟随系统
  （图标随当前状态变），底部悬浮毛玻璃胶囊导航，数据自动刷新
- **登录**：账号密码，连续失败 5 次锁定 5 分钟；账号可在面板内修改

## 部署

### Docker Compose（推荐）

```yaml
services:
  speedo-panel:
    image: speedoa/speedo-panel:latest
    container_name: speedo-panel
    pid: host   # 读取宿主机 CPU / 内存 / 网卡流量，缺了概览流量会显示为 0
    restart: unless-stopped
    ports:
      - "18088:18088"
    environment:
      # 首次启动的管理员账号（只在第一次生效，之后在面板「设置」里改）
      PANEL_ADMIN_USER: admin
      PANEL_ADMIN_PASSWORD: "请改成你自己的强密码"
      PANEL_HOST_NAME: "本机"
      TZ: Asia/Shanghai
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./data:/data
```

```bash
docker compose up -d
```

打开 `http://服务器IP:18088`，用上面设置的账号登录。

> ⚠️ `PANEL_ADMIN_PASSWORD` 的示例值必须改成你自己的强密码，不要原样使用。

### Docker Run

```bash
docker run -d \
  --name speedo-panel \
  --restart unless-stopped \
  -p 18088:18088 \
  -e PANEL_ADMIN_USER=admin \
  -e PANEL_ADMIN_PASSWORD="请改成你自己的强密码" \
  -e PANEL_HOST_NAME="本机" \
  -e TZ=Asia/Shanghai \
  -v /var/run/docker.sock:/var/run/docker.sock \
  --pid=host \
  -v "$(pwd)/data:/data" \
  speedoa/speedo-panel:latest
```

### 从源码构建

```bash
git clone https://github.com/speedoa/speedo-panel.git && cd speedo-panel
# 改 docker-compose.yml 里的 PANEL_ADMIN_PASSWORD，
# 并把 image 行换成 build: .（文件里有注释说明）
docker compose up -d --build
```

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `PANEL_ADMIN_USER` | `admin` | 首次启动管理员用户名（仅第一次生效） |
| `PANEL_ADMIN_PASSWORD` | 随机生成 | 首次启动管理员密码；不设置则随机生成并写入 `/data/initial-password.txt` |
| `PANEL_HOST_NAME` | `本机` | 面板里显示的服务器名称 |
| `PANEL_PORT` | `18088` | 容器内监听端口 |
| `PANEL_REGISTRY_MIRRORS` | 空 | 更新检查用的镜像站，逗号分隔，如 `docker.1ms.run` |
| `PANEL_PROXY` | 空 | 更新检查用的 HTTP 代理，如 `http://192.168.1.3:7890` |
| `PANEL_HOST_ROOT` | 空 | 宿主机根目录挂载点（见下） |
| `PANEL_PINNED` | 空 | 常用容器置顶名单，逗号分隔容器名，如 `emby,portainer` |
| `TZ` | `Asia/Shanghai` | 时区 |

国内网络下 Docker Hub 直连不通时，更新检查可能查不到结果（显示未知、
不挂徽标）。配置 `PANEL_REGISTRY_MIRRORS` 或 `PANEL_PROXY` 后即可正常检查；
面板也会自动尝试 Docker Hub 官方 API 兜底。

概览页磁盘占用默认显示容器所在分区。如需显示宿主机根分区，
在 compose 里加只读挂载并设置环境变量：

```yaml
    volumes:
      - /:/host:ro
    environment:
      PANEL_HOST_ROOT: /host
```

## 数据与安全

- 数据保存在 `./data/`（`settings.json` 是账号哈希与禁更名单，
  `backups/` 是容器参数备份，`events.jsonl` 是操作记录，
  `selfcheck-cache.json` 是更新检查缓存），备份这个目录即可。
- 容器参数备份包含环境变量等完整创建参数，请只保存在本机，不要外传分享。
- ⚠️ **公网暴露风险**：面板通过挂载的 `docker.sock` 管理本机容器，
  **等同宿主机 Docker 管理权限**（能启停、删除、重建任意容器，
  还能在容器里执行命令）。登录密码一旦被猜中或会话被劫持，
  攻击者基本等于拿到宿主机。登录没有图形验证码，
  防护靠强密码 + 连续失败 5 次锁定 5 分钟。
  **强烈建议不要把面板直接暴露到公网**：优先只在局域网或
  Tailscale 等组网内使用；确实要在外网访问，必须走 HTTPS 反代、
  设置强密码，并在反代层再加一层认证（如 Basic Auth 或 SSO），
  不要用明文 HTTP 裸奔。
- 更新容器时服务会短暂中断（拉镜像期间不停机，重建时短暂停机）；
  重要服务建议在低峰期更新，或加入禁更名单手动处理。

## 忘记密码怎么办

管理员账号保存在数据目录的 `settings.json` 里（容器内
`/data/settings.json`，即 compose 挂载的 `./data` 目录）。
环境变量 `PANEL_ADMIN_PASSWORD` 只在首次启动时生效，
之后改环境变量不会重置密码。

重置步骤（在 `docker-compose.yml` 所在目录执行）：

1. 先把 compose 里的 `PANEL_ADMIN_PASSWORD` 改成你想要的新密码；
   如果不设置这个变量，启动时会随机生成密码并写入
   `./data/initial-password.txt`。
2. 停容器、删账号文件、再启动：

```bash
docker compose down
rm ./data/settings.json
docker compose up -d
```

3. 用新密码登录（随机生成的看 `./data/initial-password.txt`）。

注意：删除 `settings.json` 会同时清掉更新禁更名单（黑名单），
需要重新添加；容器参数备份（`./data/backups/`）不受影响。
`initial-password.txt` 是明文密码，登录后建议尽快在面板里改密码
（改密后该文件会自动删除），或手动删除它。

## 常见问题

**某个容器一直显示「更新自查：未知」？** 本地构建的镜像没有仓库 digest，
或镜像站查不到该仓库，面板不会瞎猜有更新；这类容器请手动更新。

**更新失败会怎样？** 面板会回滚旧容器并重新启动，服务恢复原状，
页面会提示失败原因。面板自更新失败同样自动回滚旧版并重新启动。

**终端里删了镜像，镜像页还显示？** 点右上角「刷新」会强制重新拉取
镜像列表，外部删除立即反映；不点刷新时后台缓存最长约半分钟自动更新。

## 技术说明

单文件 Python 标准库实现，无第三方依赖；镜像基于 Alpine，
内含 docker-cli。更新检查结果缓存 3 小时、后台刷新，容器在面板外重建后立即失效复查；
容器数据后台每 25 秒刷新，页面打开即显示缓存，不等待。

## 更新日志

见 [CHANGELOG.md](https://github.com/speedoa/speedo-panel/blob/main/CHANGELOG.md)，或 GitHub Releases。
