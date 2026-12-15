# Life@USTC Static

为 Life@USTC **server** 准备的上游科大数据快照仓库。不面向终端用户；成功构建后发布到
GitHub Pages，由 [Static Import Bridge](https://github.com/Life-USTC/static-import-bridge) 导入数据库。

站点根：`https://static.life-ustc.tiankaima.dev/`

## 发布什么

| 产物 | 内容 |
|------|------|
| `life-ustc-static.sqlite.gz` | 完整本地 SQLite 压缩包，包含新增目录资料；增量构建优先恢复此文件 |
| `snapshot-manifest.json` | 快照 schema、生成时间、原始/压缩 SHA-256 与大小、来源不可用范围及 `complete` / `degraded` 健康状态；Bridge 先读取它避免重复下载 |
| `build-status.json` | 各采集器本次结果、最近一次成功时间及沿用旧课表的学期 |
| `life-ustc-static.sqlite` | 兼容下载，包含规范化后的上游响应（课程 / 课表 / Blackboard 公开课程资料索引等） |
| `life-ustc-static-guesses.sqlite` | 无法直接从上游键出的推断关系 |
| `schemas/upstream/*.expected.schema.json` | 从 Pydantic 生成的上游契约 |
| `bus_data*.json` / `geo_data.json` / `building_img_rules.json` / `feed_source.json` / `imgs/` | 校车、地理、建筑图规则、订阅源元数据与图片 |
| `room_maps.json` / `imgs/rooms/` | 由 `room_map_annotations.json` 生成的、按房间高亮的楼层图 |

构建环境可用 `pigz` 时，完整 SQLite 快照最多用四个线程压缩。其他环境使用 Python gzip。
manifest 记录实际发布的压缩包及解压后的快照校验值。
从发布产物恢复采集缓存时，含 manifest 的产物必须提供完整压缩包。恢复会校验压缩前后的
大小和 SHA-256，并核对 SQLite 的生成时间及 schema 版本。校验失败时可尝试上一份成功产物。
发布 manifest 之前的产物仍沿用旧格式恢复。

房间高亮覆盖 `building_img_rules.json` 引用的 40 张楼层图中明确标注房号的 246 个房间；未标注房号的
空间不推测编号，查询时仍返回楼层概览。房间边界保存在 `static/room_map_annotations.json`，
构建时生成完整楼层图，保留周边位置供定位。

更新源图时需同步检查房间编号、边界坐标和图片尺寸。

## 维护订阅源

[订阅源目录](static/feed_source.json) 随站点发布，客户端按目录中的 URL 读取文章。
[应用通知](https://github.com/Life-USTC/rss) 和各校内订阅源独立更新。
[crawler](https://github.com/Life-USTC/crawler) 可从 RSS 发现公开页面，供新闻归档使用。
快照采集成功并不保证这些订阅源可用。

每个来源都需要唯一的 `id`、HTTP 或 HTTPS 地址和中文名 `locales.zh`。iOS 按 URL
保存来源，按中文名保存用户的显示偏好。请保持已有标识和名称稳定。换地址前，逐个核对
频道与文章链接，检查已有缓存和用户偏好能否沿用。上游暂时不可用时保留原条目。

在仓库根目录运行离线检查，验证目录格式和唯一性。此命令只读取本地文件。

```sh
python3 -m unittest discover -s tests -p test_feed_catalog.py
```

需要确认线上订阅源是否恢复时，在仓库根目录手动运行以下检查。

```sh
uv run --frozen python -m tests.check_published_feeds
```

线上目录与本地文件逐字节一致时，检查才会逐个读取目录中的地址。每个来源只请求一次，
不跟随重定向，不打开文章页，最多读取 2 MiB。输出按来源标识列出 HTTP 状态或失败原因，
并统计 RSS 或 Atom 中有标题和 HTTP(S) 链接的文章数，同一来源的重复链接只计一次。
目录不一致、请求失败或任一来源没有可用文章时，命令返回非零退出码。
该检查不判断文章是否最新或频道是否对应，换源前仍需人工核对。

### 核对微信公众号

`uv run python -m tools.wechat_sources` 离线列出目录里的公众号编号和原标签。
可选输入有重复的 `--id`、每行一条微信公开长链接的 UTF-8 文件 `--links`，
以及 [crawler 目录](https://github.com/Life-USTC/crawler/blob/main/config/wechat.csv)
格式的 `--registry`。给出任一输入后只核对指定账号。程序从长链接的 `__biz` 读取
账号编号，不访问文章页。短链接无法直接确认归属，请提供已核实的编号。

```sh
uv run python -m tools.wechat_sources --id wechat-3013577784 --coverage
uv run python -m tools.wechat_sources --links links.txt --weread --output new-accounts.csv
```

`--coverage` 从平台公开目录读取名称、收录篇数和最近发布时间。成功时 `server`
为空表示该编号尚未出现在公开目录。`--weread` 通过
[微信读书官方接口](https://github.com/Tencent/WeChatReading/blob/main/skills/book.md)
核对名称和编号。仅此选项需要环境变量 `WEREAD_API_KEY` 或本地 `.env` 中的同名配置，
可用 `--env-file` 指定文件。密钥只发送给微信读书，不要把它加入站点或构建任务。
账号名称可查，仍可能没有可读的文章列表。以上命令都无法证明历史收录完整。

`--output` 只新建 CSV，写入微信读书核验通过的编号和名称。别名和校内站点留空，
请核查归属后合并到 crawler 目录，并保留既有别名和站点。结果不修改 iOS 订阅配置。
返回码 1 表示核验不完整或公开目录不可用，可能已有部分核验结果。返回码 2 表示
输入、配置或文件写入失败。

### 订阅公众号归档

用 RSS 阅读器导入[全部公众号的 OPML](https://life-ustc.tiankaima.dev/news/sources/wechat.opml)，
或单独添加[中科大LUG 的 RSS](https://life-ustc.tiankaima.dev/news/sources/wechat-3013577784/feed.xml)。
每个账号有独立频道，按文章日期从新到旧展示已收录的前 20 篇，缺少日期的排在最后。
[历史列表](https://life-ustc.tiankaima.dev/news?organizationLevel=wechat)保留更早的记录。
归档可能缺少部分历史文章和新推送。

用 `--opml` 只导出需要的公众号。可沿用上面的 `--id`、`--links` 和 `--registry`。
不指定账号时，使用本仓库订阅源目录中的公众号。命令自动执行 `--coverage`，
根据平台公开名称和账号编号生成订阅地址，无需微信读书密钥。

```sh
uv run python -m tools.wechat_sources --id wechat-3013577784 --id wechat-2392717874 --opml campus.opml
```

已登记但暂无文章的公众号也会写入文件。公开目录不可用或任何账号未登记时，
命令返回 1，不生成缺少账号的文件。目标文件已存在时返回 2，原文件保持不变。
导出不会改动 `static/feed_source.json` 或 iOS 的已保存选择。

## 数据从哪来

采集任务通过锁定版本的 Go 助手使用 Client Core 的 Passport、Catalog、JW、Young 和 Blackboard
协议。Python 管理 HTTP、Cookie、采集批次和快照。认证配置为：

- `USTC_PORTAL_TOKEN`：已有的 `d.token`，通过本地管道传给 Go helper。
- `USTC_IDENTITY`：明确选择 `graduate` 或 `undergraduate`，不根据 token 默认身份推断。

流程全程使用 HTTP，不依赖 Chromium / Patchright。先建立门户和 CAS 会话，再通过身份切换接口
及一次性凭据切换到对应学号；核对身份 ID、学号和
`SOURCEID_TGC` 后才为 Catalog / JW 获取业务会话。没有匹配身份、切换失败或 token 失效时
会停止认证，不会回退到密码或 TOTP。token 失效需要更新配置；此实现不负责签发或续期 token。
`USTC_TIMEOUT_MS` 控制认证时限（默认 60000，最大 180000 毫秒）。
认证 HTTP 请求遵守该时限，不使用 HTTPX 默认的 5 秒单次请求时限。
并发采集时 CAS 回调可能超过 5 秒；超时会标明认证阶段，而不会误报 token 失效。
身份切换使用所选身份的学号作为 CAS 用户名、一次性 CT 凭据作为密码；
验收必须包含 JW 等业务端读取，因为仅检查 `getUser` 不能证明业务端收到正确的学号。

构建工作流读取同名 token Secret 和身份 Variable。切换生产配置前，需完成真实身份切换和
业务端读取验收；离线夹具不证明当前上游协议可用。测试和开发期间不要输出 token、Cookie、
身份列表或带认证参数的 URL。

正式工作流的 `Collector completeness` 独立检查所有选中采集器的本次结果。
失败时仍可发布带 `health: degraded` 的缓存快照，但工作流不会因此显示整体成功；
完整验收要求各采集器均为 `ok`，且线上快照为 `health: complete`。

读取 [采集状态](https://static.life-ustc.tiankaima.dev/build-status.json) 时，先核对
`snapshotSha256` 和 `generatedAt` 是否与 manifest 的 `snapshot.sha256` 和 `generatedAt`
一致，以免在发布切换期间混用两次构建的结果。`builders.<名称>.status` 表示本次采集是否成功。
`lastSuccessfulAt` 是该采集器上一次完整成功的 UTC 时间。失败时沿用恢复的 SQLite 中的记录，
无法确认时为 `null`。采集器可以按缓存策略跳过历史数据，部分学期也可能回退到上次发布的
课程和课表组合，具体学期见 `retainedCurriculumSemesterJwIds`。

在仓库根目录检查线上发布的新鲜度，只读取两份公开 JSON，不下载 SQLite 或触发采集。
第二条命令额外要求快照和每个采集器的成功时间距现在都不超过 24 小时。

```sh
python3 -m tools.snapshot_health --published
python3 -m tools.snapshot_health --published --max-age-hours 24
```

工具先核对两份文件记录的快照 SHA-256、生成时间和健康状态。若发布切换期间不一致，稍后重试。
表中第一行是快照生成时间，其余行是各采集器最近一次成功时间，均以 UTC 显示。
`failed` 行可同时显示上次成功时间。缺失或晚于本次快照的时间标为 `unknown`。

- 退出码 0 表示本次发布完整，来源可用，所有时间均可确认且符合指定的时限。
  `--max-age-hours` 只接受正整数，省略时仍检查时间是否可确认，但不限制数据的年龄。
  沿用历史课程组合的学期数单独显示。
- 退出码 1 表示读取失败、文件不一致、采集降级、来源不可用、时间未知或超过时限。
- 退出码 2 表示参数错误。`--platform` 用于本地采集结果检查。

另外核对 Server 实际导入的快照时，可显式读取 Server 的公开回执。

```sh
python3 -m tools.snapshot_health --published \
  --applied-url https://life-ustc.tiankaima.dev/api/catalog/snapshot
```

工具要求原始 SQLite 的 SHA-256 和 PostgreSQL 毫秒精度的生成时间都一致，
并单独显示 Server 记录的 Young 来源同步时间。回执较旧、不一致、尚无导入记录或无法读取时，
命令返回 1。缓存是否已清除需要另行核对。

```sh
go install "github.com/Life-USTC/client-core/cmd/ustc-passport@$(cat .client-core-version)"
```

构建器（`main.py`）按需运行：

- **catalog** — `catalog.ustc.edu.cn` 的课程目录、教学班、考试和培养方案
- **jw** — `jw.ustc.edu.cn` 的全校开课查询、课表和教室资料
- **young** — `young.ustc.edu.cn` 智慧团学活动 → 写入同一快照库
- **blackboard** — `www.bb.ustc.edu.cn` 匿名访客会话可见的课程作业 / 实验 / 参考资料
  → 写入同一快照库的 `blackboard_pages` 与 `blackboard_resources`

Young 每次构建都会完整刷新进行中和已结束活动列表，并在分页不完整或上游请求失败时保留上一份可用快照。
活动列表、系列场次和标题检索记录的 `upstream_fetches.fetched_at` 使用本批采集完成时间
`young_events_synced_at`。单位名称使用部门树响应的观察时间。沿用的记录保留原时间，
合并快照时不会把它们标记为新采集的数据。

可选表 `young_referenced_organization_names` 只保存活动记录实际引用的 `organizer` / `sponsor` 源 ID
及其对应的部门树名称，不发布父链、未引用单位、指导教师、创建者等附加字段。真实数组中的 ID 保持
原始边界；只有上游以逗号拼接的 ID 字符串按其 CSV 约定解析，不拆分名称、不按名称配对或归并同名 ID。

每行通过独立的 `upstream_fetches` 记录保留来源：固定端点、原 HTTP 响应 SHA-256、采集器观察时间和
会话可见范围，不保存令牌或加密查询参数。`young_names_*` 元数据区分当前引用范围、最近尝试状态和
最近成功响应的来源；这些时间不代表上游事件时间，也不会推进或替代 `young_events_synced_at`。
名称仅为这一来源的观察值，不是全校完整组织身份目录，也不改变 server 的主承办方标量、关注或通知。

活动数据健康而部门树失败时，仍可更新活动：当前完整引用范围之外的名称缓存会被移除，范围内未匹配的
旧名称保留原值和原 `fetch_id`，新未知 ID 保持未解析。空树或未命中不是组织删除依据；引用字段本身
部分异常时，仅补充本次明确引用且树中精确命中的名称，不清理旧缓存。元数据中的
`young_names_reference_complete` 和尝试状态明确标记 partial，不声称整个缓存已刷新；新命中行使用新
真实来源，其他行仍保留旧来源。完全没有明确引用时不请求树，保留旧范围并标记未知。
可选名称写入失败时回滚名称更新，已排除的无关名称仍保持清理状态。存储、回滚或最终提交失败会阻止发布。
此表覆盖本次采集记录的引用范围，server 保留的历史活动可能引用其他组织。

构建器失败时保留原有产物。教学班按学期提交，一个学期失败仍可使用其他学期已验证的更新。`build-status.json` 记录各构建器状态。
旧的 curriculum JSON 端点与 upstream response cache **已停发**。

## 学校课程目录

`uv run python main.py --course-catalog` 更新全部目录资料。可用 `--section-semester ID` 指定一个或多个学期，用 `--catalog-relationships` 只更新分组和执行计划。完整构建自动采集这些数据。[官网接口与字段](docs/school-catalog-interfaces.md)

课程与教学班详情分别保存在 `catalog_teach_course_infos` 和 `catalog_teach_lesson_infos`。课程详情和培养方案每 14 天复核，摘要变化时立即刷新。教学班按学期、班号及课程 ID 校验；历史学期复用可信开课索引，名单出现分歧时回查官网。完整历史资料最多缓存 30 天，缺项每 7 天重试。

`catalog_teach_course_group_members` 支持按课程代码反查目录归属。`catalog_teach_program_courses` 保留每次出现的方案、模块路径、必修属性和建议学期。`catalog_teach_course_substitute_pool_list` 保留整组替代规则及方向。

## JW 补充资料

JW 任务直接读取「全校开课查询」的学期列表，核对数据完整性后按学期提交。
首次获取全部学期；活跃学期每天更新，已结束学期按 14 天分散复查。
`jw_catalog_course_infos`、`jw_catalog_lesson_infos` 复用课程/教学班资料的字段格式，
按课程 ID 去重；`jw` 子对象保留学时分项、先修关系、评分规则、授课周次、选课条件和学期日历附件等补充字段，不保存完整教师或账号对象。
server 以 catalog 为优先来源，用 JW 补缺；来源之间的身份冲突仍会隔离。
首次历史回填会比后续日更慢，每个学期独立提交，失败保留该学期旧数据。

## Blackboard 公开课程资料

在 `blackboard-config.yaml` 添加 course id 即可增加抓取课程。

会话用的是站点自己的匿名入口
`GET /webapps/login?action=guest_login&new_loc=%2Fwebapps%2Fblackboard%2Fexecute%2Flauncher%3Ftype%3DCourse%26id%3D<course_id>`，
`access_mode` 恒为 `guest_session`。校外网络网关要求认证时，先完成网关认证，再通过 Blackboard 访客入口访问。

`blackboard_contents` 保存访客可读条目的标题、纯文本说明、类型和来源页面。

`blackboard_resources` 每行记录请求 URL、最终 URL、状态码、MIME、文件名、字节数、
SHA-256、本地路径、来源页面和分类（`homework` / `lab` / `answer` / `report` /
`slides` / `reference` / `other`）。文件本体只落在 git 忽略、**不发布**到 Pages 的
`.artifacts/blackboard/files/<sha256>` 下（按内容寻址去重）；快照里发布的是元数据索引，
不转载课程文件。带上一次的 `ETag` / `Last-Modified` 做条件请求，304 时沿用已记录的
SHA-256 与大小，不重复下载。

`blackboard_pages` 只把有条目的 listContent 页标成 `indexed = 1`。登录壳页
（`page_kind = login`）、正文哈希重复的页面（`duplicate`）、无条目的导航页
（`navigation`）和「找不到资源」（`not_found`）都记录但不进正文索引。

### 边界

只抓匿名访客可见的内容。返回 401/403、跳到 `/webapps/login`、或正文是登录表单
的资源一律记为 `access_state = "auth_required"` 并跳过。请求间隔和资源大小上限见
`blackboard-config.yaml`。

## 给贡献者

本地完整构建运行 `uv run python main.py`。单独采集可加
`--platform catalog`、`--platform jw`、`--platform young` 或 `--platform blackboard`。
需要观察上游契约时运行 `uv run python main.py --verify-upstream-contract`。

Pages 发布成功后，`request-import` 通过 webhook 触发服务端导入。配置项为
`STATIC_IMPORT_WEBHOOK_URL` 和 `STATIC_IMPORT_WEBHOOK_SECRET`。即使 workflow 成功，
也应检查 manifest 中的 `health` 和不可用来源。通知携带本次 Pages 构建的原始 SQLite SHA-256 和生成时间。
`Import` 步骤成功表示通知已入队；数据库提交与缓存刷新结果由 [Bridge worker](https://github.com/Life-USTC/static-import-bridge) 记录。

本地检查使用 `uv run ruff check .`、`uv run ruff format --check .` 和
`uv run ty check .`。离线测试使用 `uv run python -m unittest discover -s tests -q`。

## License & Warranty

WE PROVIDE ABSOLUTELY NO WARRANTY. USE THIS SOFTWARE AT YOUR OWN RISK.
