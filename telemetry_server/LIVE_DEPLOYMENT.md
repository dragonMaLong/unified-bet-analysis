# DragonScience 统计后台：当前部署

部署日期：2026-10-29。以下是当前服务器的实际配置；`DEPLOY.md` 中的新建子域名和 Nginx 步骤是其他环境的示例，不需要在这台服务器重复执行。

## 如何使用

- 统计页面：<https://dragonscience.top/bet-stats/>。
- 浏览器会要求输入独立的统计后台账号、密码。登录信息保存在本机项目的 `outputs/bet-stats-access.txt`，不是宝塔或 WordPress 密码。
- 页面可切换近 30 天、90 天、半年（180 天）、1 年（365 天），显示版本分布、IP、归属地、活跃安装、启动次数、系统与显示环境、导入/导出结果、耗时和分析页面浏览。IP 支持“全部历史 IP”和每页 200 组翻页。
- 刷新页面即可查看最新统计。用户需要使用包含统计功能的新客户端；1.3.0 新安装默认开启，保留此前保存的关闭偏好。
- 1.3.0 的“隐私设置”入口暂时隐藏。测试默认开启时使用独立的临时用户配置，不覆盖真实用户的偏好。禁用方法见项目 README 的“使用统计”。

已接收事件和 IP 长期保存，不再按时间自动删除。统计窗口只改变查询结果，不影响保留数据。页面时间与每日启动分组使用北京时间（UTC+8），数据库及 JSON 原有时间字段仍保留 UTC。IP 是网络出口地址，安装标识是随机 UUID；两者都不能直接当作真实用户身份或人数。测试记录不计入正式统计。

## 现有网站与新增服务

原网站的 WordPress 文件、数据库、主题、文章、导航均未改动。沿用现有 HTTPS 证书，在现有 Apache 站点中加入两个独立路径：

| 公网路径 | 用途 |
| --- | --- |
| `/bet-stats/` | 需要登录的统计页面 |
| `/bet-stats/summary` | 同样需要登录的 JSON 汇总 |
| `/bet-telemetry/api/v1/events` | 客户端上报接口 |
| `/bet-telemetry/healthz` | 健康检查，仅返回 `{"ok":true}` |

服务器为 CentOS 7 / Apache 2.4.46 / systemd 219。统计服务使用独立的 Python 3.12.16、SQLite 3.53.1，不替换系统或宝塔 Python，不改网站的 PHP 环境。Gunicorn 仅监听 `127.0.0.1:8765`，没有新增公网端口。

| 服务器位置 | 内容 |
| --- | --- |
| `/opt/bet-telemetry/python/` | 独立 Python 运行环境 |
| `/opt/bet-telemetry/app/` | 接收服务与白名单协议 |
| `/opt/bet-telemetry/ip-location/` | IPv4 / IPv6 本地归属地库、来源与许可 |
| `/opt/bet-telemetry/apache-routes.conf` | 新路径的代理规则 |
| `/etc/bet-telemetry/telemetry.env` | 服务配置与管理密码，root / 服务账户可读 |
| `/etc/bet-telemetry/access.txt` | 管理员登录信息，只有 root 可读 |
| `/var/lib/bet-telemetry/telemetry.sqlite3` | 统计数据，独立服务账户拥有 |
| `/var/backups/bet-telemetry/` | 旧版可选的有限窗口、无 IP 导出副本 |
| `/opt/bet-telemetry/rollback/original-site.conf` | 部署前的 Apache 站点配置备份 |

新增路径不写入原网站访问日志；应用不记录请求体、原始 IP 或登录密码到进程日志。后台认证经 HTTPS，转发 IP 由 Apache 覆盖，不能用客户端传入的 `X-Forwarded-For` 伪造。公开上报接口有字段校验、请求体限制和应用限流，但不是用户身份认证接口。

2026-10-30 已上线“归属地（参考）”列，显示国家、省份、城市中可用的部分。使用 `py-ip2region==3.0.6` 和固定来源的本地 IPv4 / IPv6 数据，不向第三方查询服务发送用户 IP。客户端无须更新，原有记录也可查询。归属地是网络出口的大致位置，不代表实际住址，详细数据来源和维护方式见 [IP_LOCATION.md](IP_LOCATION.md)。

此次更新只替换统计服务的四个文件，新增本地地址库并追加其目录配置；部署前后 Apache vhost 配置与网站 `index.php` 摘要一致。更新备份位于 `/opt/bet-telemetry/backups/ip-location-*`，权限 0700，含原服务代码和配置。35 项相关测试通过，公网已验证新列、鉴权、健康检查及无效上报拒绝，未向正式统计添加测试事件。

同日已上线长期保留、四档统计窗口、历史 IP 分页和北京时间显示。39 项相关测试通过，公网四档 HTML / JSON、鉴权和上报校验均正常；实际执行维护任务后事件与 IP 数量未减少，定时器恢复原有启用状态。代码、unit 及完整私有数据库快照保存在 `/opt/bet-telemetry/backups/retention-0zi8bto6`，代码回退不会自动覆盖实时库。网站 vhost 配置和 `index.php` 摘要保持一致。

2026-11-04 已上线使用统计新字段：启动事件的系统语言环境 `locale`、导入事件的仪器型号类别 `instrument`（新增 `asap_2010`、`bsd`），以及 `session_end` 的打开时长 `duration_s` 与活跃时长 `active_s`（窗口在前台且 2 分钟内有键盘或鼠标操作，不超过打开时长）。后台将原“使用时长”拆为“打开时长”“活跃时长”两列。此次只替换 `telemetry_server/app.py`、`telemetry_server/templates/admin.html`、`bet_telemetry/schema.py` 三个文件，未改数据库、环境文件、systemd unit 和网站。更新包 `tmp/telemetry-deploy/usage-update.zip`（SHA-256 `8087a09b…a01c57`）经宝塔文件接口上传、解压到 `/opt/bet-telemetry/usage-update/`，由管理员在宝塔终端以 root 执行 `apply_update.py`：线上代码版本核对、副本加临时库演练、三文件备份、原子替换、重启、健康检查、后台页面与无效上报拒收均通过（`PREFLIGHT_OK`、`REHEARSAL_OK`、`UPDATE_OK`），未向正式统计写入测试事件。原文件备份在 `/opt/bet-telemetry/backups/usage-im2le57s`（含 `restore-manifest.json`）。旧客户端不受影响；发送新字段的客户端须在本次服务端更新之后发布。

同日修正：上次部署的模板取自本地工作副本，其中“每日启动次数”位于“IP 统计”之下，与原线上页面不同（原线上为启动图在上）。已从 `usage-im2le57s` 备份逐行核对：`app.py`、`schema.py` 与原线上的差异仅为本次新增字段；模板除时长列外仅有这一处位置差异。已将启动图移回 IP 统计上方，并在服务器上核对暂存模板相对原线上版本只差时长相关四处修改，再以同一脚本部署（`PREFLIGHT_OK`、`REHEARSAL_OK`、`UPDATE_OK`），本次备份 `/opt/bet-telemetry/backups/usage-fnkdc_sn`。新增测试固定“启动图在 IP 统计之上”的顺序。以后部署前须先与线上文件比对，不能直接以本地工作副本为准。

2026-11-05 已上线多软件统计：同一服务、数据库和页面同时统计 BET 与 MIP（压汞，`app_id=mercury_smp`）。页面标题改为“DragonScience 软件使用统计”，网址仍为 `/bet-stats/`，上报地址不变。每日启动图中 BET 为蓝线、MIP 为黄线；IP 统计在 IP 与版本之间新增“软件”列，筛选新增“软件”；版本选项带软件名（两款软件都有 1.1.2）；文件导入、运行环境表也有软件列。数据库 `events` 新增 `app` 列（默认 `bet`）及索引 `events_app_time`，由新代码启动时添加，原有 1683 条事件均为 BET，未删改。不带 `app_id` 的批次一律视为 BET，已发布的 BET 客户端无须更新；MIP 批次按压汞自己的字段白名单校验。只替换 `app.py`、`admin.html`、`bet_telemetry/schema.py` 三个文件（同时带上 11-04 之后本地的日期筛选小修正）。更新包 `tmp/telemetry-deploy/mip-update.zip`（SHA-256 `7a79ac8a…3c1f`），以 root 执行 `apply_update.py`：线上三文件与 11-04 版本逐字节核对，数据库在线快照，在快照副本上演练新旧代码统计结果一致（全部 123 次打开、616 次导入），`PREFLIGHT_OK`、`BACKUP_OK`、`REHEARSAL_OK`、`UPDATE_OK`。代码与完整数据库快照备份在 `/opt/bet-telemetry/backups/mip-glf7vy65`（0700，含 `restore-manifest.json` 和 `telemetry-before-mip.sqlite3`）。回退代码时必须同时删除 `events_app_time` 索引和 `app` 列（旧代码按 15 列插入），且仅在没有 MIP 记录时可这样回退。注意：宝塔终端默认可能不是 root，需先确认 `whoami`。

2026-11-30 已上线“用户ID”列与筛选：每次打开的表格在 IP 之后显示安装标识（随机 UUID）的前 8 位，点击或在筛选栏输入前缀即可只看该安装的全部打开记录，可与软件、地域、IP、版本、日期叠加；页面不显示完整标识。数据库、协议和客户端均未改动。只替换 `telemetry_server/app.py`、`telemetry_server/templates/admin.html` 两个文件。更新包 `tmp/telemetry-deploy/userid-update.zip`（SHA-256 `c7412beb…7037840`），以 root 执行 `apply_update.py`：线上两文件与 11-05 版本逐字节核对，在数据库快照副本上演练新旧代码统计结果一致（全部 253 次打开、1336 次导入），`PREFLIGHT_OK`、`BACKUP_OK`、`REHEARSAL_OK`、`UPDATE_OK`，事件数 3544 前后一致。原文件与数据库快照备份在 `/opt/bet-telemetry/backups/userid-bmouxrh8`（0700，含 `restore-manifest.json`）；回退只需还原两个文件并重启服务。

2026-12-11 已上线“导入失败结构指纹”：导入失败事件可带可选字段 `fingerprint`（出错的程序位置和异常类型、文件大小与文件头标识、厂家型号和版本字样、Excel 工作表名与数据表表头、文本文件关键词），其中的文字只接受 `bet_telemetry/fingerprint.py` 固定词表内的词，服务端逐项校验，含自由文本的批次整批拒收；后台新增“导入失败明细”表（最近 100 条，旧客户端的失败显示“未上报文件结构”）。数据库结构未改动，指纹保存在已有的事件 JSON 中。替换 `telemetry_server/app.py`、`telemetry_server/templates/admin.html`、`bet_telemetry/schema.py` 三个文件，新增 `bet_telemetry/fingerprint.py`。更新包 `tmp/telemetry-deploy/fingerprint-update.zip`（SHA-256 `69fcaaf9…e0bfb175`），由管理员在宝塔终端以 root 执行 `apply_update.py`：`PREFLIGHT_OK`、`BACKUP_OK`、`REHEARSAL_OK`（全部 324 次打开、1678 次导入，新旧代码一致）、`UPDATE_OK`，事件数 4521 前后一致。原文件与数据库快照备份在 `/opt/bet-telemetry/backups/fingerprint-5jrd3iue`（0700，含 `restore-manifest.json`）；回退需还原三个文件、删除新增的 `fingerprint.py` 并重启服务。部署后公网健康检查返回 200，后台未登录返回 401。带指纹的客户端尚未发布；词表有增补时客户端与服务端需一起更新。

同日（2026-12-11）已上线“发送失败文件”：客户端导入失败弹窗中的按钮在用户点击后，把未加载的文件原样上传到 `/bet-telemetry/api/v1/failed-files`（正文为文件内容，可 deflate 压缩；查询参数为版本、扩展名、错误码、文件名和可选的安装/会话标识）。单个文件上限 8 MiB，每个 IP 每天 40 个、全站每天 200 MiB、总量 1 GiB，相同内容只存一份。文件保存在 `/var/lib/bet-telemetry/failed-files/<上传ID>.bin`，记录在新表 `failed_files`；后台新增“用户发送的失败文件”表，登录后经 `/bet-stats/?download=<上传ID>` 下载（始终作为附件）。这些是用户原始文件，含样品名称和测量数据。代码替换 `telemetry_server/app.py`、`telemetry_server/templates/admin.html`，新增 `bet_telemetry/upload.py`；统计接口仍限 64 KiB。Apache：在 `/opt/bet-telemetry/apache-routes.conf` 末尾追加一段带 `# BEGIN failed-files upload (2026-12-11)` 标记的规则（转发该路径、超过 8389632 字节直接 413、仅对该路径把 `LimitRequestBody` 放宽到 8389632），原有内容和站点 vhost 文件未改，`httpd -t` 后 graceful 重载。更新包 `tmp/telemetry-deploy/failedfiles-update.zip`（SHA-256 `c43627cc…be2eb7d1`）。第一次执行在公网路由验证处失败并自动回滚（`ROLLBACK_OK`，备份 `failedfiles-vuyh4c1s`，留下空表 `failed_files`）；当时脚本未打印返回内容，原因未能确认，推测是接口在读完请求体之前就回复、Apache 报网关错误。改为先读完请求体再回复后第二次执行通过：`PREFLIGHT_OK`、`BACKUP_OK`、`REHEARSAL_OK`（全部 327 次打开、1680 次导入，新旧代码一致）、`SERVICE_OK`、`ROUTES_OK public_check=passed`、`UPDATE_OK`，事件数 4530 前后一致。备份在 `/opt/bet-telemetry/backups/failedfiles-xztwla9l`（含原代码、原 `apache-routes.conf`、数据库快照和 `restore-manifest.json`）；回退需还原两个代码文件和规则文件、删除 `upload.py`、重启服务并 `httpd -t`、graceful 重载，已上传的文件保留在 `failed-files` 目录。部署后公网验证：健康检查 200；后台和下载链接未登录 401；300 KB 的无效上传返回 400 `invalid_upload`（未存入文件）；统计接口超 64 KiB 返回 413。未向线上写入测试文件。带该按钮的客户端尚未发布。

同日（2026-12-11）“导入失败明细”改为默认折叠：页面上只显示一行标题，点击展开（`<details class="fold">`，不使用脚本）。只替换 `telemetry_server/templates/admin.html`。部署前线上模板已在 16:17 被直接在服务器上改过（整段包在 `{% if false %}` 中，未重启服务所以未生效），与上次部署的版本不一致，脚本第一次在 `PREFLIGHT` 拒绝执行；按管理员提供的 diff 在本地重建该版本（26859 字节，SHA-256 `d7cb4182…5b73b27e3`）并加入允许的线上版本后再次执行：`PREFLIGHT_OK`、`BACKUP_OK`、`REHEARSAL_OK`（全部 329 次打开、1684 次导入）、`UPDATE_OK`，事件数 4543 前后一致。更新包 `tmp/telemetry-deploy/failurefold-update.zip`（SHA-256 `46195b11…c0f78cf88f`），备份 `/opt/bet-telemetry/backups/failurefold-arif5v1p`（其中保存的是被手工改过的那个模板）。部署后公网健康检查 200、后台未登录 401。直接在服务器上改文件后须告知改动内容，否则后续脚本会因版本不符而停止。

## 日常管理

服务和维护定时器均已设置开机启动。现有 `purge` 命令及 unit 名称保留，但任务只维护 WAL 和轮换旧脱敏导出副本，不删除实时库的事件或 IP。当前旧版 systemd 每小时执行，启动后约 5 分钟也执行一次；不要照通用文档换成其他环境的 unit。

在宝塔终端或 SSH 执行：

```bash
systemctl status bet-telemetry.service --no-pager
systemctl status bet-telemetry-purge.timer --no-pager
systemctl list-timers bet-telemetry-purge.timer --all
journalctl -u bet-telemetry-purge.service -n 20 --no-pager
curl --fail --silent --show-error http://127.0.0.1:8765/healthz
```

手动执行 WAL 维护：

```bash
systemctl start bet-telemetry-purge.service
systemctl status bet-telemetry-purge.service --no-pager
```

需要更新统计程序时，替换 `/opt/bet-telemetry/app/` 中的两个包并更新独立运行环境，保留配置与数据库，然后 `systemctl restart bet-telemetry.service`。检查公开健康接口和后台登录。管理密码如需修改，编辑 `/etc/bet-telemetry/telemetry.env` 并重启该服务，同时更新私有登录记录；密码不要放到网站目录、客户端或版本库。

旧版可选导出命令（仅最近 80 天的非 IP 事件，副本保留 7 天，**不能作为长期完整备份**）：

```bash
runuser -u bet-telemetry -- /opt/bet-telemetry/python/bin/python3 \
  /opt/bet-telemetry/app/telemetry_server/deploy/backup_redacted.py create \
  --db /var/lib/bet-telemetry/telemetry.sqlite3 \
  --directory /var/backups/bet-telemetry
```

完整历史备份应使用 SQLite 在线 backup API，包含全部事件和 IP，并保存在专用 0700 目录中、文件权限 0600。本次保留期变更前已创建这样的私有快照；普通代码回退不会覆盖实时数据库。原有脱敏副本不足以完整恢复历史数据。详见 `DEPLOY.md` 的备份与恢复说明。

数据库主文件有 512 MiB 上限，后台展示用量，达到 80% 时提示扩容；WAL、地址库和备份另占磁盘空间。达到上限时新上报可能无法保存，已有记录不会自动删除。仍需定期关注磁盘、服务状态及证书续期。独立运行环境和现有操作系统的后续维护分开进行。

## 客户端与发布

1.4.1 客户端发版审查补充（2026-12-11）：导入失败的自动结构指纹仅记录已识别容器的固定签名（OLE、ZIP、QBINa、MIC），未知二进制头和签名旁的可变字节不上传，避免文件开头的样品内容被当成格式标识。此调整只涉及客户端，不要求再次部署服务端。只读公网复核：`healthz` 返回 200，失败文件接口 `OPTIONS` 返回 200 且允许 `POST`，未登录的后台下载返回 401；未发送样品或写入测试事件。该上传接口只支持 `POST`，当前前端会把 `GET`/`HEAD` 的不支持方法响应显示成站点 404，不能仅凭该 404 判断接口未部署。

本机 `telemetry_config.json` 已配置验证过的地址：

```json
{"endpoint":"https://dragonscience.top/bet-telemetry/api/v1/events"}
```

`BET.spec` 会将该公开地址打入单文件 EXE。配置文件不含管理密码；默认开启及保存偏好的规则见项目 README。此文件被 Git 忽略，因此在其他机器打包前，需要从 `telemetry_config.example.json` 复制它；Windows 发布工作流已包含该步骤。

1.3.0 正式包位于 `dist_v1.3.0/BET-DragonScience.exe`；`dist_telemetry_trial/` 是此前的试用包。旧版 EXE 不会因为服务器上线自动增加统计功能，需要安装新版本。

## 回退新路径

部署脚本保留了原站点配置。需要撤销新路径时：

```bash
/opt/bet-telemetry/python/bin/python3 /opt/bet-telemetry/activate_routes.py --rollback
```

脚本会先核对当前站点配置是否仍与本次部署一致；若之后通过宝塔改过配置，它会拒绝覆盖，应由管理员保留后来修改、仅移除统计 Include 和对应日志过滤。回退路径或停止统计服务不会自动删除历史记录；退役时由管理员决定保留、备份或删除数据，不将停用服务视为删除数据。
