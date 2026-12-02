# Life@USTC Static

为 Life@USTC **server** 准备的上游科大数据快照仓库。不面向终端用户；成功构建后发布到
GitHub Pages，由 server 的静态加载流程导入数据库。

站点根：`https://static.life-ustc.tiankaima.dev/`

## 发布什么

| 产物 | 内容 |
|------|------|
| `life-ustc-static.sqlite.gz` | 完整本地 SQLite 压缩包，包含新增目录资料；增量构建优先恢复此文件 |
| `snapshot-manifest.json` | 快照 schema、生成时间、原始/压缩 SHA-256 与大小、来源不可用范围及 `complete` / `degraded` 健康状态；server 先读取它避免重复下载 |
| `life-ustc-static.sqlite` | 兼容下载，包含规范化后的上游响应（课程 / 课表 / Blackboard 公开课程资料索引等） |
| `life-ustc-static-guesses.sqlite` | 无法直接从上游键出的推断关系 |
| `schemas/upstream/*.expected.schema.json` | 从 Pydantic 生成的上游契约 |
| `bus_data*.json` / `geo_data.json` / `building_img_rules.json` / `feed_source.json` / `imgs/` | 校车、地理、建筑图规则、订阅源元数据与图片 |
| `room_maps.json` / `imgs/rooms/` | 由 `room_map_annotations.json` 生成的、按房间高亮的楼层图 |

房间高亮覆盖 `building_img_rules.json` 引用的 40 张楼层图中明确标注房号的 246 个房间；未标注房号的
空间不推测编号，查询时仍返回楼层概览。房间边界保存在 `static/room_map_annotations.json`，
构建时生成完整楼层图，保留周边位置供定位。

更新源图时需同步检查房间编号、边界坐标和图片尺寸。`uv run python -m unittest discover -s tests -q` 检查规则与标注的楼层对应、生成图片和 5201 的高亮位置。

## 代码职责

- `src/platforms/`：按学校平台组织；`catalog/` 按课程、学期和培养方案细分，`jw.py`、`passport.py`、`young.py`、`bb.py` 对应各站点。
- `src/http.py`、`src/batch.py`：共用 HTTP 请求、重试、有界并发和刷新周期。
- `src/sqlite_store.py`、`src/guesses.py`：快照存储及推断关系。
- `tools/`：构建检查、契约导出和 Pages 发布；不负责学校登录。

## 数据从哪来

构建器（`main.py`）按需运行：

- **curriculum** — `catalog.ustc.edu.cn` 与教务课表相关上游 → SQLite
- **公开课程目录** — 课程与教学班详情、课程替代、目录分组、执行计划及公共模块 → SQLite
- **young** — `young.ustc.edu.cn` 智慧团学活动 → 写入同一快照库
- **blackboard** — `www.bb.ustc.edu.cn` 匿名访客会话可见的课程作业 / 实验 / 参考资料
  → 写入同一快照库的 `blackboard_pages` 与 `blackboard_resources`

新闻与 RSS 抓取由独立的 [crawler](https://github.com/Life-USTC/crawler) 仓库维护；本仓库不再生成 RSS。

Young 每次构建都会完整刷新进行中和已结束活动列表，并在分页不完整或上游请求失败时保留上一份可用快照。

在同一个 Young 会话中，采集器还会读取一次应用自身的部门树，仅将这两份已验证活动记录实际引用的
`organizer` / `sponsor` 源 ID 对应的精确名称写入可选表 `young_referenced_organization_names`。
完整树只在内存中校验，不发布父链、未引用单位、指导教师、创建者等附加字段。真实数组中的 ID 保持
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
可选新名称写入失败会回滚其 savepoint，不能恢复已清理的无关名称；真正的存储、回滚或最终提交失败
仍会阻止不安全快照发布。此表只覆盖采集记录引用范围，不声称覆盖 server 保留的所有历史活动。

构建器失败时保留原有产物。教学班按学期提交，一个学期失败仍可使用其他学期已验证的更新。`build-status.json` 记录各构建器状态。
旧的 curriculum JSON 端点与 upstream response cache **已停发**。

## 学校课程目录

`uv run python main.py --course-catalog` 更新全部目录资料。配置学校账号时，目录采集器共用一次登录；校内允许匿名访问时也可直接运行；也可用 `--section-semester ID` 指定一个或多个学期，用 `--catalog-relationships` 只更新分组和执行计划。完整构建自动采集这些数据。[官网接口与字段](docs/school-catalog-interfaces.md)

课程与教学班详情分别保存在 `catalog_teach_course_infos` 和 `catalog_teach_lesson_infos`。课程摘要变化时立即刷新，其他课程详情每 14 天复核。教学班按学期、班号及课程 ID 校验；历史学期复用可信开课索引，名单出现分歧时回查官网。完整历史资料最多缓存 30 天，缺项每 7 天重试。

`catalog_teach_course_group_members` 支持按课程代码反查目录归属。`catalog_teach_program_courses` 保留每次出现的方案、模块路径、必修属性和建议学期。`catalog_teach_course_substitute_pool_list` 保留整组替代规则及方向。

## JW 补充资料

JW 任务直接读取“全校开课查询”的学期列表，不依赖 catalog 登录或列表请求。
每页 200 个教学班、最多两页并发，核对分页总数及唯一 ID 后，才提交该学期。
首次获取全部学期；活跃学期每天更新，已结束学期按 14 天分散复查。
`jw_catalog_course_infos`、`jw_catalog_lesson_infos` 复用课程/教学班资料的字段格式，
按课程 ID 去重；`jw` 子对象保留学时分项、先修关系、评分规则、授课周次、选课条件和学期日历附件等补充字段，不保存完整教师或账号对象。
server 以 catalog 为优先来源，用 JW 补缺；来源之间的身份冲突仍会隔离。
首次历史回填会比后续日更慢，每个学期独立提交，失败保留该学期旧数据。

## Blackboard 公开课程资料

抓取范围写在 `blackboard-config.yaml`；每门课程从 `launcher` 页读出课程菜单，再按
content area 递归 listContent，因此新增课程只需写一个 course id。

会话用的是站点自己的匿名入口
`GET /webapps/login?action=guest_login&new_loc=%2Fwebapps%2Fblackboard%2Fexecute%2Flauncher%3Ftype%3DCourse%26id%3D<course_id>`，
全程同一个 HTTP 客户端、跟随跳转、保留 cookie。不向 Blackboard 提交账号密码，
`access_mode` 恒为 `guest_session`。校外网络网关要求认证时，复用 Patchright/CAS 完成网关认证，然后继续使用 Blackboard 访客入口。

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

只抓匿名访客本来就能看到的内容。返回 401/403、跳到 `/webapps/login`、或正文是登录表单
的资源一律记为 `access_state = "auth_required"` 并跳过，不重试、不提交凭据、不绕过任何
权限控制。礼貌性约束同样写在配置里：单连接、请求间隔 1.5 秒、遵守 `Retry-After`、
User-Agent 标明项目地址，并有每课程页数 / 资源数 / 单文件大小上限。

## 给贡献者

日更 CD 使用 academic、jw、young、blackboard 四个 matrix 任务，各自恢复上次可用快照并独立采集。
academic 采集 Catalog 的课程目录、考试、开课名单和培养方案，也读取 JW 课表与教室资料。
jw 独立从教务系统的全校开课查询补充课程与教学班资料。
汇总任务只替换对应平台的数据、重映射抓取记录 ID，统一检查 SQLite、契约与静态资源后才发布。
`python main.py --platform academic` 可单独运行课程/教务任务，`--platform jw` 独立补充 JW 资料；省略该参数仍可本地完整构建。

日更由 GitHub Actions（`build.yml`）驱动。Pages 发布成功后 `request-import` 通过 webhook
触发服务端导入。跨仓触发需要在 static 仓库配置 `STATIC_IMPORT_WEBHOOK_URL` 和独立的
`STATIC_IMPORT_WEBHOOK_SECRET`，不需要 GitHub token。发布器使用带时间戳和 delivery UUID
的 HMAC 签名；接收端校验后持久化队列并返回 202。
`build-status.json` 和 manifest 中的 `degraded` 表示至少一个 builder 复用了旧快照，并不阻止
具有明确来源可用性边界的发布；应监控该状态，而不能只看 workflow 绿色。
本地用 `uv run ruff check .`、`uv run ruff format --check .` 和
`uv run ty check src tools main.py` 检查采集代码；smoke 与纯逻辑测试见 `tests/`；本 README 只描述产物语义。

课程采集覆盖学校学期列表中的全部学期，不按年份截断课程或考试。已结束学期的
课程与课表、考试分别缓存，只有对应来源完整、每份响应未满 30 天时才复用；未结束
学期每次刷新。缺少考试缓存的旧学期会补抓考试，无需重复抓取仍新鲜的课程和课表。
每次最多并行抓取三个学期。课程列表限时 60 秒，超时、连接/读写或远程协议错误、502/504 时，将该学期声明为
`curriculum_unavailable_semester_ids`，移除其课程、课表和猜测的局部数据，并仅保留真实
失败来源的 `ok=0` 记录；教务课表在既有有限重试耗尽后采用同样规则。服务端应保留这些
学期的生产数据，下一次构建重新尝试。类型校验失败、空响应或返回教学班 ID 与请求
不一致仍会中止整个更新，保留此前产物。

考试接口每学期限时 60 秒。超时、连接/读写或远程协议错误、502/504 会记录失败的 `upstream_fetches`（`ok=0`），
并在 `catalog_exam_unavailable_semester_ids` 中列出，下次运行继续重试。这些学期的考试
不可用于覆盖或删除生产记录；只有成功响应（包括空列表）才有权威性。其他 HTTP 错误、本地请求协议错误、
非 JSON 或类型校验失败仍中止更新。`curriculum_fetch_status=partial_sources_unavailable` 明确表示
部分来源不可用，不等同于全部来源成功。成功与不可用的学期范围必须完整覆盖学校列表，
每个不可用声明必须对应明确失败记录。

`upstream_fetches.fetched_at` 保留每个来源的实际抓取时间。metadata 的
`selected_semester_ids`、`refreshed_semester_ids`、`cached_ended_semester_ids` 描述课程与
课表范围；`catalog_exam_refreshed_semester_ids`、`catalog_exam_cached_semester_ids` 与
`catalog_exam_successful_semester_ids` 分别描述考试请求、缓存和可用范围。
`curriculum_successful_semester_ids` 列出课程与课表都完整的范围。
课程与考试的最小学期 ID 均为 1，`generated_at` 为此次产物完成组装的时间。

SQLite schema 6 始终包含 `jw_room_types`（可为空）。课表中的教室对象提供常见类型，
教学班仅提供 `roomTypeId`；缺少描述的引用从教务 lesson-search 的真实 `roomType` 对象
补齐，保留学期和 fetch provenance。补充字典每次构建重新抓取，只访问仍缺类型的学期；
分页不完整、类型冲突或仍有未解析引用会阻止发布。该表只存类型描述，不保存查询账号路径。

本地执行 `uv run python main.py --curriculum` 会在 Pydantic validation 前累计原始
JSON，并在替换 SQLite 和 expected schema 前完成契约检查。Observed schemas 与 report
只写入被 git 忽略、不会发布到 Pages 的 `.artifacts/upstream-contracts/`。使用
`uv run python main.py --verify-upstream-contract` 可强制刷新学校列出的所有学期，
获得完整的本地 fetch-context coverage。

上游新增字段、缺失 required 字段和类型不兼容会使 builder 失败。有完整 context
coverage 或至少两个独立 fetch 的多余 optional 才会失败；incremental 单 context 仅提示。
单次抓取也不足以证明长期 nullability；未出现的 nullable / union 分支、始终为 null 的值
和空数组元素类型会明确写入 report 作为 warning，并保留计数供后续人工判断。

课程详情和培养方案按稳定标识分散到 14 天内复查；目录新增或摘要变化仍立即获取。
课程详情每批 100 门、最多两批并行；教务课表按教学班分块并行，认证 HTTP 连接池最多 3 条连接。
所有批量采集共用有界任务池，按输入顺序汇总，
失败时取消并等待其余请求退出，再由原有逻辑回滚。课程、教务和目录采集共用一次登录，
Young 的令牌会话与 Blackboard 的匿名访客会话独立。采集器之间仍顺序提交 SQLite。
HTTPX 负责连接与 Cookie，Tenacity 负责有界重试；Patchright 通过元素、URL 和令牌就绪
条件推进登录，避免固定睡眠与 `networkidle` 轮询。日志使用标准 `logging` 与 Rich，
在 GitHub Actions 中按采集器分组，输出耗时与精简异常栈，不输出异常局部变量。
培养方案复查结果没有内容变化时，不重建展开的课程成员表。

## License & Warranty

WE PROVIDE ABSOLUTELY NO WARRANTY. USE THIS SOFTWARE AT YOUR OWN RISK.
