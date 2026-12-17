# 模型可用性看板

轻量小服务：定时通过 Cherry Studio 的 API 网关给每个已启用模型发一条 `max_tokens=1` 的最小请求，把结果记录到本地 SQLite，并用网页展示不同时段的可用性；同时采集各平台的余额/剩余额度、实时价格与综合推荐。只依赖 Python 3 标准库。

## 开箱即用（Cherry Studio 用户）

前提：待连接的机器已安装并运行 Cherry Studio，其余配置基本可自动发现。

1. **确认 Cherry Studio 已开启 API 网关**：打开 Cherry Studio 的 API 网关页面（`设置 → API 网关`，路由 `/settings/api-gateway` 或 `/app/api-gateway`）并启用服务。看板会自动读取网关端口和密钥，无需手动填写。
2. **启动看板**：
   ```zsh
   python3 app.py
   ```
   打开 <http://127.0.0.1:8765>（端口可用 `PORT` 环境变量修改）。
3. **按需调整配置**：打开 <http://127.0.0.1:8765/config>，可修改刷新周期、Telegram Bot Token、通知阈值等；保存后立即生效，无需重启。

自动发现能力：

- 自动查找 Cherry Studio 数据库：macOS `~/Library/Application Support/CherryStudio/Data/cherrystudio.sqlite`、Linux `~/.config/CherryStudio/Data/cherrystudio.sqlite`、Windows `%APPDATA%/CherryStudio/Data/cherrystudio.sqlite`；也支持 `CHERRY_SQLITE` 环境变量或在配置页指定路径
- 自动读取 Cherry Studio 中的网关密钥、API 网关端口（默认 23333）、已启用服务商密钥与模型列表
- 看板顶部或配置页会直接提示「Cherry Studio 数据库未找到 / API 网关未开启 / 网关不可达」，并在配置页提供「测试网关连接」「立即探测一轮」

> 仍需手动完成的一步：Cherry Studio 的 API 网关默认可能处于关闭状态，需要先按其界面提示开启（本服务不修改 Cherry Studio 的设置）。

## 访问

- **本机访问**：默认监听 `127.0.0.1:8765`，打开 <http://127.0.0.1:8765>（端口可用 `PORT` 环境变量修改）
- **局域网访问**：启动时设置 `HOST=0.0.0.0`（例如 `HOST=0.0.0.0 PORT=8765 python3 app.py`），其他设备通过 `http://<部署机器IP>:8765` 访问；Docker 部署默认已映射端口
- **域名访问（可选）**：
  - 可使用 Bonjour/mDNS 主机名 `<主机名>.local`（取决于部署机器系统与网络环境）
  - 或在路由器 DNS / 设备 hosts 中把自定义域名解析到部署机器 IP
  - 如需 URL 不带端口，可把 `PORT` 设为 `80`，或通过反向代理转发到服务端口
- **代理例外**：如果浏览器、系统代理或 Cherry Studio 内置浏览器没有绕过 `.local` / 局域网网段，访问时可能失败或返回 502。请将 `localhost,127.0.0.1,*.local,<局域网网段>` 加入系统代理、浏览器、Shell 的 `no_proxy`/`NO_PROXY`（以及 Cherry Studio 的代理绕过设置，部分版本需重启 Cherry Studio 后生效）

## Docker 部署

项目包含 `Dockerfile` 和 `docker-compose.yml`，镜像只打包程序与静态配置（价格表、能力分表等），**不会包含** `telegram.json`、SQLite 数据与日志（见 `.dockerignore`）。

### 使用 docker compose（推荐）

```zsh
cp .env.example .env
# 按需修改 .env：
#   - CHERRY_DATA_DIR 指向宿主机 Cherry Studio 数据目录（默认 macOS 路径，Linux/Windows 请改成对应路径）
#   - DOCKER_HTTP_PROXY 指向宿主机代理（访问 TeamoRouter、Telegram 等需要时）
#   - HOST_PORT 宿主机映射端口，默认 8765

mkdir -p data
docker compose up -d --build
```

- 访问：<http://localhost:8765>，配置页 <http://localhost:8765/config>（Telegram Bot Token 等直接在配置页填写，无需提前准备文件）
- 数据持久化：宿主机 `./data` 挂载到容器 `/data`（`availability.sqlite3` 内同时保存历史数据与配置页设置）
- 容器通过 `host.docker.internal:23333` 访问宿主机上的 Cherry Studio API 网关（需 Cherry Studio 正在运行并开启 API 网关）
- 若容器无法连接网关：检查 Cherry Studio 的 API 网关是否仅监听 `127.0.0.1`（需允许局域网访问 / 监听 `0.0.0.0`），或在配置页把网关地址改为可访问的宿主机地址；Linux 上使用 `host-gateway` 时尤其需要网关监听非回环地址
- 修改代码或配置后：`docker compose up -d --build`

### 直接使用 docker

```zsh
docker build -t model-availability .
docker run -d --name model-availability --restart unless-stopped \
  -p 8765:8765 \
  --add-host=host.docker.internal:host-gateway \
  -e GATEWAY_BASE=http://host.docker.internal:23333/v1 \
  -v "$PWD/data:/data" \
  -v "<Cherry Studio 数据目录>:/cherrystudio:ro" \
  model-availability
```

说明：

- 挂载 Cherry Studio 数据目录后无需手动提供 `CS_API_KEY`，网关密钥会自动从数据库读取；未挂载时需要在配置页手动填写网关密钥，平台余额等依赖 Cherry Studio 本地数据库的功能会降级为空
- 旧版 `telegram.json` 仍兼容：可放在宿主机 `./data/telegram.json`（即容器内 `/data/telegram.json`），但推荐直接在配置页配置
- 如果容器内访问外网需要走宿主机代理，在 compose `.env` 里设置 `DOCKER_HTTP_PROXY=http://host.docker.internal:<代理端口>` 即可让容器走宿主机代理（代理需监听宿主机可供 Docker 访问的地址）
- 其余环境变量（`PROBE_INTERVAL_SECONDS`、`QUOTA_TTL_SECONDS`、`PRICING_TTL_SECONDS` 等）见下方「数据与配置」

## 局域网部署 / 连接其他机器的 Cherry Studio

可以把本服务部署在局域网内任意一台常开的机器（NAS、小主机、另一台电脑），连接另一台机器上的 Cherry Studio：

1. **在被连接的 Cherry Studio 机器上开启 API 网关并允许局域网访问**：`设置 → API 网关`，启用服务并打开「允许其他设备通过局域网访问」开关（网关运行中且监听 `0.0.0.0`），记下端口（默认 23333）和网关密钥。
   - 该开关对应 Cherry Studio 偏好 `feature.api_gateway.lan_http_enabled`，默认关闭。关闭时从局域网访问模型接口会返回 `HTTP 403: Forbidden: this endpoint is not reachable over the LAN`；看板配置页会读取这个状态并给出提示，需要到 Cherry Studio 界面里手动开启一次
2. **在部署看板的机器上启动服务并开放局域网访问**：
   - 直接运行：`HOST=0.0.0.0 PORT=8765 python3 app.py`
   - 或 Docker：`docker compose up -d --build`（端口映射默认对局域网开放）
3. **在配置页 `/config` 的「Cherry Studio 连接」中填写**：
   - API 网关地址：`http://<Cherry Studio 机器 IP>:23333/v1`（例如 `http://192.168.1.100:23333/v1`）
   - 网关密钥：填写对方 Cherry Studio 的 API 网关密钥（未挂载对方数据库时必填）
   - 点击「测试网关连接」，成功会返回读取到的模型数量
4. **可选：获取远程 Cherry Studio 数据库**（用于平台余额、服务商密钥、AMD 价格、本地用量与离线模型列表），两种方式任选：
   - **内置快照同步（推荐，无需开文件共享）**：在部署了看板且能读取 Cherry Studio 数据库的机器上，看板提供只读精简快照接口 `GET /api/db-snapshot`（使用该机器的网关密钥作为 Bearer 鉴权，只包含 `user_provider`、`user_model`、`ai_usage_record`、API 网关偏好，**不包含聊天记录**）。在另一台看板的配置页「远程数据库快照地址」填写 `http://<源机器IP>/api/db-snapshot`，并确保两边网关密钥一致；服务每 60 秒检查更新并原子替换本地 `cherrystudio-snapshot.sqlite`
   - **共享/挂载数据目录**：把源机器的 Cherry Studio `Data` 目录通过 SMB / NFS 挂载到部署机器，把挂载后的 `Data` 目录或 `cherrystudio.sqlite` 路径填入「Cherry Studio 数据库路径」（SQLite 在网络文件系统上可能有锁与缓存问题，更推荐上面的快照方式）
5. **Cherry Studio 离线时的行为**：
   - 探测结果会记录为网关不可达，页面顶部提示原因，历史时间线/可用率保留
   - 已成功连接过一次后，模型列表与信息会保存在本机 SQLite；即使对方 Cherry Studio 离线、且未挂载远程数据库，看板仍会展示缓存的模型信息与历史数据
   - 价格页独立从各平台公开接口拉取，不受 Cherry Studio 离线影响
   - 重新上线后下一轮探测或点击「立即探测」即可恢复

> 远程 Cherry Studio 的 API 网关若只监听 `127.0.0.1`，其他机器无法连接，需要在 Cherry Studio 中允许局域网访问 / 监听 `0.0.0.0`；同时注意本服务及接口无登录鉴权，只在可信局域网使用。

## 配置页

地址：`/config`（主页右上角「配置」进入）。所有设置保存到本地 SQLite 的 `settings` 表，保存后立即生效、无需重启服务；配置页保存的值优先于环境变量默认值。旧的 `telegram.json` 仍会作为默认值读取，配置页保存后以配置页为准。「恢复默认」会清除配置页保存的设置（不会删除历史探测数据）。

| 配置项 | 说明 |
| --- | --- |
| 自动探测间隔 | 每轮探测所有模型的间隔秒数（默认 600） |
| 单模型请求超时 | 探测请求超时秒数（默认 45） |
| 并发探测数 | 同时探测的模型数量（默认 6） |
| 历史探测保留天数 | 超过天数的探测记录自动清理；0 表示永久保留（默认 0） |
| 平台用量刷新周期 | 各平台余额/额度的缓存刷新间隔秒数（默认 180） |
| 模型价格刷新周期 | 各平台官方价格的缓存刷新间隔秒数（默认 600） |
| 并发请求数 | 外部接口（平台余额、模型价格）的最大并发 HTTP 连接数，默认 8（1–32）；余额/价格内部多个请求也会并发发出并受该上限约束 |
| Telegram 通知 | 启用开关、Bot Token（不回显，留空保持原值，可清除）、Chat ID 列表、恢复通知开关、连续失败通知阈值（默认 2）及 5 个余额/额度预警阈值 |
| Cherry Studio 连接 | Cherry Studio 数据库路径（可填文件或 Data 目录，支持挂载的远程目录）、远程数据库快照地址（如 `http://<源机器IP>/api/db-snapshot`，定时拉取只读快照）、API 网关地址（本机自动检测，可填远程 `http://IP:23333/v1`）、网关密钥手动覆盖（前三项留空均自动检测/自动读取） |

配置页还提供：

- **连接状态面板**：显示 Cherry Studio 数据库是否找到、API 网关开关/端口/监听地址、网关密钥是否可用、实际使用的网关地址、Telegram 是否就绪
- **测试网关连接**：尝试读取本地网关模型列表并返回模型数量或具体错误原因
- **发送测试消息**：按已保存的 Telegram 配置发送测试通知
- **立即探测一轮**：触发一次手动探测

> 配置页与接口与看板一样没有登录鉴权，只应在可信局域网内使用。

## 开机自启动（macOS LaunchAgent，可选）

服务不依赖 LaunchAgent；在 Linux 等系统可使用 systemd、supervisor 或 Docker `restart: unless-stopped`。macOS 上如需开机自启，可创建 `~/Library/LaunchAgents/<label>.plist`（`<label>` 可自定义，例如 `com.local.model-availability`），示例模板：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.local.model-availability</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>-u</string>
    <string>/path/to/model-availability/app.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/path/to/model-availability</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOST</key>
    <string>0.0.0.0</string>
    <key>PORT</key>
    <string>8765</string>
    <!-- 如需访问外网代理，可在此添加 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY / NO_PROXY -->
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/path/to/model-availability/server.log</string>
  <key>StandardErrorPath</key>
  <string>/path/to/model-availability/server.log</string>
</dict>
</plist>
```

将示例中的 `Label`、`/path/to/model-availability` 和 Python 路径替换为实际值后，常用命令：

```zsh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.model-availability.plist  # 加载并启动
launchctl print     gui/$(id -u)/com.local.model-availability                               # 查看状态
launchctl kickstart -k gui/$(id -u)/com.local.model-availability                            # 重启
launchctl bootout   gui/$(id -u)/com.local.model-availability                               # 停止并卸载
```

- 环境变量按实际部署修改：局域网访问设置 `HOST=0.0.0.0`；如需免端口域名访问可把 `PORT` 设为 `80`；探测周期、Telegram 等可直接在配置页修改
- 如果采集外部平台余额、价格或发送 Telegram 需要代理，在 `EnvironmentVariables` 中设置 `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`，并把直连地址（如 `127.0.0.1,localhost,.local,<局域网网段>`）加入 `NO_PROXY`
- 看板的模型探测依赖 Cherry Studio 正在运行且 API 网关已开启；未运行时会在看板显示网关异常，恢复后自动继续
- 局域网内没有登录鉴权，任何能访问该端口的设备都能查看到平台余额与本地用量，请只在可信局域网使用
- 仓库还提供 macOS 辅助脚本 `./start.sh` / `./stop.sh`（会优先操作同名 LaunchAgent，否则以普通后台进程启动/停止，可按需修改或忽略）

## Telegram 通知

推荐在配置页 `/config` 中填写并启用（Bot Token 保存后不会回显）；也兼容旧的 `telegram.json`（权限 600，不要提交或外传），配置页未保存 Telegram 项时仍从该文件读取默认值：

- **模型不可用**：同一模型**连续失败达到配置的阈值**（默认 2 次）才进入通知；已通知过的模型在恢复前**不再重复通知**（新模型达到条件时只列出新模型，并附上仍未恢复的已通知模型数量）；同一轮的多个新模型合并成一条消息；需要连续两次探测成功才认定恢复并发送恢复通知（避免在失败/成功间抖动）；本地网关整体不可达时单独提醒
- **账户余额/额度不足**：首次低于对应阈值只通知一次；之后不再重复提醒，直到余额/额度归零时再通知一次；恢复到阈值以上（含 5% 回补缓冲）才认为恢复；同一轮多个平台触发时合并为一条消息
  - `deepseek`: 余额低于 5 CNY
  - `teamorouter`: 余额低于 2 USD
  - `amd`: 今日额度剩余低于 20%
  - `zhipu`: 资源包剩余低于 10%（无资源包时按 `zhipu_balance` 余额低于 5 CNY）
  - 以上阈值均可在配置页修改
- 测试通知：配置页「发送测试消息」，或命令行 `python3 app.py notify-test`
- 首次启动只记录当前状态作为基线，不会立刻把已存在的失败模型全部推送一遍
- 旧配置里的 `repeat_alert_minutes` 已不再使用

### Bot 查询命令

后台会轮询 Telegram Bot 消息，只响应 `chat_ids` 中的会话：

| 命令 | 说明 | 示例 |
| --- | --- | --- |
| `/m 关键词` 或 `/model 关键词` | 查询模型可用性（当前状态、延迟、24h 可用率）和价格 | `/m gemini` |
| `/p 关键词` 或 `/price 关键词` | 只查询价格 | `/p deepseek` |
| `/l` 或 `/list` | 列出全部监控模型及当前可用状态 | `/l` |
| `/h` 或 `/help`（及 `/start`） | 查看命令用法 | `/help` |

关键词会模糊匹配模型名、平台名（不区分大小写），一次匹配多个模型时全部列出。

旧版 `telegram.json` 格式示例（仍兼容；新部署建议直接用配置页）：

```json
{
  "enabled": true,
  "bot_token": "...",
  "chat_ids": ["..."],
  "thresholds": {
    "deepseek": { "min": 5.0 },
    "teamorouter": { "min": 2.0 },
    "amd": { "min": 20.0 },
    "zhipu": { "min": 10.0 },
    "zhipu_balance": { "min": 5.0 }
  },
  "notify_recovery": true
}
```

## 模型价格页

- 地址：`/pricing`（看板右上角「价格页 ↗」进入）
- 价格从各平台实时拉取，默认每 10 分钟自动刷新（刷新周期可在配置页修改；手动刷新按钮调用 `POST /api/pricing/refresh`）：
  - TeamoRouter：公开定价接口 `https://api.teamorouter.com/v1/models/pricing`（含实际计费价与官方标价对比）
  - DeepSeek：官方定价文档 `https://api-docs.deepseek.com/zh-cn/quick_start/pricing.md`（CNY，高峰/空闲时段价）
  - 智谱 ZhiPu：官方定价文档 `https://docs.bigmodel.cn/cn/guide/start/pricing.md`（CNY）
  - AMD GPU Cloud：`https://developer.amd.com.cn/radeon/api/v1/models` 的 `pricing` 字段（USD）
- 价格接口 `/api/pricing`；任一平台拉取失败时仅该平台卡片显示「获取失败」，不影响其他平台
- 综合推荐评分使用的静态价格表仍是 `pricing.json`（如需可用实时价格计算可再调整）

## 网页内容

- **综合推荐**：按近 24 小时可用率、探测中位延迟、价格和能力分评分，分别给出「快速 / 通用 / 攻坚」推荐及备选（仅统计当前可用的模型）
  - 能力分来自 `capability.json` 中的 Artificial Analysis Intelligence Index 分数（0-100，越高越强；未收录模型按 20 分兜底）
  - 权重：快速 = 速度 45% / 可用率 30% / 价格 20% / 能力 5%；通用 = 25% / 30% / 20% / 25%；攻坚 = 能力 65% / 可用率 20% / 速度 10% / 价格 5%
  - 评分价格表在 `pricing.json`，可按需修改
- **平台剩余用量**：读取各已启用平台的余额/额度接口，展示账户余额或剩余额度；无余额接口的平台显示今日本地记录的用量；卡片右上角带对应平台的充值/控制台入口
  - 服务商列表实时读取 Cherry Studio 数据库；新增、删除、启用/停用、修改密钥或接口地址后，刷新看板即可看到对应卡片（指纹变化会立即触发重新采集）
  - 未特殊适配的平台会自动尝试 One-API / New-API 风格的通用余额接口：`/v1/user/balance`、`/user/balance`，并用 `/api/user/self` 补充已用/总额；都不支持时显示「该平台未提供余额查询接口」
  - DeepSeek：`GET https://api.deepseek.com/user/balance`（账户余额） · 充值：<https://platform.deepseek.com/top_up>
  - TeamoRouter：`GET /v1/billing/balance`（余额）+ 今日用量与花费 · 充值/控制台：<https://teamorouter.com/dashboard>
  - AMD GPU Cloud：`GET /v1/usage`（每日消费额度剩余/上限、今日请求与 token） · 积分与用量：<https://developer.amd.com.cn/radeon/activity>
  - 智谱 ZhiPu：账户余额接口 + 资源包列表（token 资源包剩余、按次资源包剩余次数） · 充值：<https://open.bigmodel.cn/finance-center/finance/pay>
  - Jina：<https://jina.ai/zh-CN/api-dashboard/pricing/>；Jina、CherryAI、Local Models 等未提供余额接口的平台只显示本地记录
- **当前状态**：各模型最近一次探测是否可用、耗时、所选区间可用率、最近错误；每轮探测会按网关最新模型列表自动清理 Cherry Studio 中已删除/停用的模型（状态表、小时矩阵、时间线同步移除）
- **分时段可用率（按小时）**：所选区间内按本地小时聚合的成功率矩阵
- **可用性时间线**：按 5 分钟 / 10 分钟 / 30 分钟 / 1 小时等粒度展示每次探测结果
- **配置页**：右上角「配置」进入 `/config`，可修改刷新周期、Telegram 配置与通知阈值、Cherry Studio 数据库/网关地址等，并测试网关连接与通知
- 时间范围可切换：6 小时 / 24 小时 / 3 天 / 7 天 / 30 天；右上角可「立即探测」，用量区可「刷新用量」
- 主页描述会提示探测周期与通知可在配置页调整；网关异常时会显示原因与「打开配置页」入口
- 页面导航采用简洁文字链接；明暗主题切换按钮悬浮在右下角（默认跟随系统，点击按 跟随系统 → 浅色 → 深色 循环），滚动一定距离后同位置显示「回到顶部」按钮（看板、价格页、配置页均有）

历史数据从首次启动后开始积累，跑得越久，分时段结论越有意义。

## 数据与配置

- 数据文件：`availability.sqlite3`（同目录；包含 `probes` / `models` / `notify_state` / `settings` 表）
- 日志：`server.log`
- 配置优先级：配置页保存值（SQLite `settings` 表） > 旧 `telegram.json`（仅 Telegram 项） > 环境变量默认值
- 常用环境变量（均可被配置页覆盖）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PORT` | `8765` | 网页端口；如需域名/URL 免端口访问可设为 `80` |
| `HOST` | `127.0.0.1` | 监听地址；局域网访问时设为 `0.0.0.0` |
| `PROBE_INTERVAL_SECONDS` | `600` | 自动探测间隔（秒） |
| `PROBE_TIMEOUT_SECONDS` | `45` | 单模型请求超时 |
| `PROBE_WORKERS` | `6` | 并发探测数（模型探测线程数，1–32） |
| `FETCH_WORKERS` | `8` | 平台余额/价格等外部 HTTP 请求最大并发连接数（1–32） |
| `QUOTA_TTL_SECONDS` | `180` | 平台余额/用量的缓存时间（秒） |
| `PRICING_TTL_SECONDS` | `600` | 模型价格的缓存时间（秒） |
| `RETENTION_DAYS` | `0` | 历史探测保留天数；0 表示永久保留 |
| `MODEL_FAIL_THRESHOLD` | `2` | 模型连续失败多少次触发通知 |
| `GATEWAY_BASE` | 自动读取端口 | 本地网关地址；留空时读取 Cherry Studio 的网关端口生成 `http://127.0.0.1:<port>/v1` |
| `CHERRY_SQLITE` | 自动检测 | Cherry Studio 数据库路径（或 Data 目录）；未设置时自动查找各系统默认位置 |
| `CS_API_KEY` | 自动读取 | 网关密钥；默认从 Cherry Studio 本地数据库读取 |
| `AVAIL_DB` | `availability.sqlite3` | 历史数据文件路径 |
| `TELEGRAM_CONFIG` | `telegram.json` | 旧版 Telegram 配置文件路径（兼容） |

- 配置相关接口：`GET /api/config`、`POST /api/config`、`POST /api/config/reset`、`POST /api/config/test-gateway`、`POST /api/config/test-telegram`、`GET /api/db-snapshot`（需 `Authorization: Bearer <网关密钥>`）

命令行单轮探测：`python3 app.py probe-once`。
