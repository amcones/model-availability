# 模型可用性看板

本地小服务：定时通过 Cherry Studio 的本地 API 网关（`127.0.0.1:23333`）给每个已启用模型发一条 `max_tokens=1` 的最小请求，把结果记录到本机 SQLite，并用网页展示不同时段的可用性；同时采集各平台的余额/剩余额度。只依赖 Python 3 标准库。

## 访问

- 域名访问：<http://Atlas.local>（监听 80 端口，URL 无需带端口；`Atlas.local` 是本机 Bonjour/mDNS 主机名，局域网内同一网段设备可直接解析）
- 服务监听 `0.0.0.0:80`；本机局域网 IP 为 `192.168.88.171` / `192.168.88.176`（仅作兼容，无需输入 IP）
- 对不支持 mDNS 的设备，可在路由器 DNS 或该设备的 hosts 里把任意自定义域名解析到上面的局域网 IP，效果相同
- 如果本机或浏览器的代理没有绕过 `*.local` / `192.168.*`，访问域名可能返回 502；目前已将 `Atlas.local`（及 `*.local`、`192.168.0.0/16`）加入 macOS 系统代理例外（Wi-Fi 与 USB 局域网服务）、shell 的 `proxy()` 函数（`no_proxy`/`NO_PROXY`）、LaunchAgent 的 `NO_PROXY`，以及 Cherry Studio 的 `app.proxy.bypass_rules`（需重启 Cherry Studio 后在内置浏览器生效）

## Docker 部署

项目包含 `Dockerfile` 和 `docker-compose.yml`，镜像只打包程序与静态配置（价格表、能力分表等），**不会包含** `telegram.json`、SQLite 数据与日志（见 `.dockerignore`）。

### 使用 docker compose（推荐）

```zsh
cp .env.example .env
# 按需修改 .env：
#   - CHERRY_DATA_DIR 指向宿主机 Cherry Studio 数据目录（只读挂载用于读取网关密钥 / 服务商密钥）
#   - DOCKER_HTTP_PROXY 指向宿主机代理（访问 TeamoRouter、Telegram 等需要时）
#   - HOST_PORT 宿主机映射端口，默认 8765

mkdir -p data
# 如需 Telegram 通知：把配置放到 data/telegram.json（可从 telegram.example.json 复制后填入 token 与 chat id）
docker compose up -d --build
```

- 访问：<http://localhost:8765>（或 `http://<宿主机IP>:8765`）
- 数据持久化：宿主机 `./data` 挂载到容器 `/data`（`availability.sqlite3`、`telegram.json`）
- 容器通过 `host.docker.internal:23333` 访问宿主机上的 Cherry Studio 本地 API 网关（需 Cherry Studio 正在运行并开启 API 网关）
- 修改代码或配置后：`docker compose up -d --build`

### 直接使用 docker

```zsh
docker build -t model-availability .
docker run -d --name model-availability --restart unless-stopped \
  -p 8765:8765 \
  --add-host=host.docker.internal:host-gateway \
  -e GATEWAY_BASE=http://host.docker.internal:23333/v1 \
  -e CS_API_KEY="你的 Cherry Studio API 网关密钥" \
  -e TELEGRAM_CONFIG=/data/telegram.json \
  -v "$PWD/data:/data" \
  -v "$HOME/Library/Application Support/CherryStudio/Data:/cherrystudio:ro" \
  model-availability
```

说明：

- 不挂载 Cherry Studio 数据目录时，至少需要通过 `CS_API_KEY` 提供网关密钥；各平台余额、模型名称等依赖 Cherry Studio 本地数据库的功能会降级为空
- 容器内不做代理绕过设置时，如果宿主机代理监听 `127.0.0.1:7897`，在 compose `.env` 里设置 `DOCKER_HTTP_PROXY=http://host.docker.internal:7897` 即可让容器走宿主机代理
- 其余环境变量（`PROBE_INTERVAL_SECONDS`、`QUOTA_TTL_SECONDS`、`PRICING_TTL_SECONDS` 等）见下方「数据与配置」

## 开机自启动（LaunchAgent）

已安装 `~/Library/LaunchAgents/com.local.model-availability.plist`，用户登录后自动启动，崩溃自动拉起。常用命令：

```zsh
launchctl print  gui/$(id -u)/com.local.model-availability     # 查看状态
launchctl kickstart -k gui/$(id -u)/com.local.model-availability # 重启
launchctl bootout gui/$(id -u)/com.local.model-availability    # 停止并卸载
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.model-availability.plist # 重新加载
./start.sh    # 等价于启动（已安装时走 launchd）
./stop.sh     # 停止并卸载 LaunchAgent
```

- plist 中已设置 `HOST=0.0.0.0`、`PORT=80`、`PROBE_INTERVAL_SECONDS=600`、`QUOTA_TTL_SECONDS=180`
- 采集外部平台余额（如 TeamoRouter）需要走本机代理 `http://127.0.0.1:7897`，plist 的 `EnvironmentVariables` 里已配置 HTTP(S)_PROXY；如果代理端口变了，改 plist 后执行 `launchctl kickstart -k gui/$(id -u)/com.local.model-availability`
- 看板的模型探测依赖 Cherry Studio 正在运行且 API 网关已开启；未运行时会在看板显示网关异常，恢复后自动继续
- 局域网内没有登录鉴权，任何能访问该端口的设备都能查看到平台余额与本地用量，请只在可信局域网使用

## Telegram 通知

配置在 `telegram.json`（权限 600，不要提交或外传），已默认开启：

- **模型不可用**：同一模型**连续两次探测都失败**才进入通知；已通知过的模型在恢复前**不再重复通知**（新模型达到条件时只列出新模型，并附上仍未恢复的已通知模型数量）；同一轮的多个新模型合并成一条消息；需要连续两次探测成功才认定恢复并发送恢复通知（避免在失败/成功间抖动）；本地网关整体不可达时单独提醒
- **账户余额/额度不足**：首次低于 `thresholds` 中对应阈值只通知一次；之后不再重复提醒，直到余额/额度归零时再通知一次；恢复到阈值以上（含 5% 回补缓冲）才认为恢复；同一轮多个平台触发时合并为一条消息
  - `deepseek`: 余额低于 5 CNY
  - `teamorouter`: 余额低于 2 USD
  - `amd`: 今日额度剩余低于 20%
  - `zhipu`: 资源包剩余低于 10%（无资源包时按 `zhipu_balance` 余额低于 5 CNY）
- 测试通知：`python3 app.py notify-test`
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
- 价格从各平台实时拉取，每 10 分钟自动刷新（手动刷新按钮调用 `POST /api/pricing/refresh`）：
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
- 时间范围可切换：6 小时 / 24 小时 / 3 天 / 7 天 / 30 天；右上角可「立即探测」，用量区可「刷新用量」

历史数据从首次启动后开始积累，跑得越久，分时段结论越有意义。

## 数据与配置

- 数据文件：`availability.sqlite3`（同目录）
- 日志：`server.log`
- 常用环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PORT` | `8765` | 网页端口；plist 中设为 `80` 以便域名不带端口访问 |
| `HOST` | `127.0.0.1` | 监听地址；plist 中设为 `0.0.0.0` 供局域网访问 |
| `PROBE_INTERVAL_SECONDS` | `600` | 自动探测间隔（秒） |
| `PROBE_TIMEOUT_SECONDS` | `45` | 单模型请求超时 |
| `PROBE_WORKERS` | `6` | 并发探测数 |
| `QUOTA_TTL_SECONDS` | `180` | 平台余额/用量的缓存时间（秒） |
| `PRICING_TTL_SECONDS` | `600` | 模型价格的缓存时间（秒） |
| `GATEWAY_BASE` | `http://127.0.0.1:23333/v1` | 本地网关地址 |
| `CS_API_KEY` | 自动读取 | 网关密钥；默认从 Cherry Studio 本地数据库读取 |
| `AVAIL_DB` | `availability.sqlite3` | 历史数据文件路径 |

命令行单轮探测：`python3 app.py probe-once`。
