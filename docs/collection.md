# 采集和维护校园数据

如果只需要最新数据库，直接[下载快照](../README.md#下载最新快照)。下面的步骤适用于需要重新采集数据或修改采集器的开发者。

## 准备环境

安装 uv 和 Go 1.26 或更高版本。在仓库根目录同步 Python 环境，再安装本项目指定版本的校方登录助手。

```sh
uv sync --frozen --group dev
go install "github.com/Life-USTC/core-sdk/cmd/ustc-passport@$(cat .core-sdk-version)"
```

确保终端能找到 `ustc-passport`。如果找不到，检查 `go env GOBIN`。该值为空时，Go 默认把程序安装到 `$(go env GOPATH)/bin`。

## 选择身份

采集需要登录的数据前，为当前进程设置两个环境变量。`USTC_PORTAL_TOKEN` 填已有的门户令牌 `d.token`，`USTC_IDENTITY` 填 `undergraduate`（本科生）或 `graduate`（研究生）。GitHub Actions 分别从同名密钥和变量读取它们。

Python 负责采集批次、请求、Cookie 和数据库，通过本地管道把令牌交给 Go 助手。助手只使用已有令牌。身份不匹配、切换失败或令牌过期时会停止。不要在日志里打印令牌、Cookie、身份列表或带认证参数的网址。

- **身份不对。** 先核对所选学号、身份 ID 和 `SOURCEID_TGC`，再到教务系统实际读一次数据。门户的 `getUser` 只能确认门户身份。
- **登录超时。** 并发采集时，CAS 回调可能超过 5 秒。先看报错指向哪个阶段。认证时限由 `USTC_TIMEOUT_MS` 设置，默认 60,000 毫秒，上限 180,000 毫秒。
- **令牌失效。** 更新令牌再运行。助手不会改用密码或动态口令。

## 运行采集器

运行 `uv run python main.py` 采集全部数据，或选一个来源单独运行。各来源写入同一个 `build/life-ustc-static.sqlite`。

| 要更新的内容 | 命令 |
| --- | --- |
| 课程目录、教学班、考试和培养方案 | `uv run python main.py --platform catalog` |
| 教务系统（JW）的课表和教室资料 | `uv run python main.py --platform jw` |
| 智慧团学的第二课堂活动 | `uv run python main.py --platform young` |
| Blackboard 访客可读的作业、实验和参考资料 | `uv run python main.py --platform blackboard` |

运行后先看 `build/build-status.json`，确认每个采集器是否成功。保留了旧数据的学期会单独列出。可以用 `uv run python -m tools.snapshot_health --build-status build/build-status.json` 在本地做发布前检查。

### 课程和教学班

`uv run python main.py --course-catalog` 更新全部目录资料。用 `--section-semester ID` 限定学期，用 `--catalog-relationships` 只更新分组和执行计划。具体字段见[课程目录接口](school-catalog-interfaces.md)。

| 数据 | 什么时候重新查询 |
| --- | --- |
| 课程详情和培养方案 | 每 14 天复核，摘要有变化时立即刷新 |
| 本学期和下一学期 | 每天 |
| 更远的未开始学期 | 每周 |
| 已结束的学期 | 完整课表、考试和教学班详情长期复用，保留原采集时间 |
| 缺失或失败的记录 | 课程和考试下次补采，教学班详情每 7 天重试 |

教学班会按学期、班号和课程 ID 核对。历史开课名单有分歧时回查学校目录。若已结束学期的考试缺失，先从近期成功发布的快照恢复。备份的数据库版本、学期 ID 和起止日期都要一致，且考试数据完整。恢复时只补失败项，保留原采集时间。找不到合适的备份再向学校查询。

课程和教学班详情分别在 `catalog_teach_course_infos` 和 `catalog_teach_lesson_infos`。要按课程代码查分组，用 `catalog_teach_course_group_members`。培养方案、模块路径、必修属性和建议学期在 `catalog_teach_program_courses`，整组课程替代规则和方向在 `catalog_teach_course_substitute_pool_list`。

### 教务系统（JW）

JW 从「全校开课查询」读取学期列表。第一次采集所有学期，之后按上表更新。每个学期单独提交，某个学期失败时保留该学期旧数据。

`jw_catalog_course_infos` 和 `jw_catalog_lesson_infos` 沿用目录字段。`jw` 子对象补充学时、先修关系、评分、授课周次、选课条件和学期附件，不保存完整教师或账号对象。服务端先用课程目录，再用 JW 补缺。来源标识冲突时分开处理。

### 智慧团学

每次刷新进行中和已结束的活动。若任何一页缺失或请求失败，保留上一次完整结果。活动列表、系列场次和标题检索记录使用本批采集完成时间 `young_events_synced_at`。单位名称使用获取部门树的时间。沿用旧记录时不改时间。

`young_referenced_organization_names` 只保存活动实际引用的主办方和承办方 ID 及名称。数组中的 ID 原样保留，仅对上游用逗号拼接的字符串按 CSV 规则拆分。不会按名字合并同名单位，也不发布上级单位、指导教师或创建者。

每条名称记录都通过 `upstream_fetches` 保存来源地址、响应 SHA-256、读取时间和可见范围，排除令牌和加密查询参数。`young_names_*` 单独记录名称刷新情况，不能用来推断活动更新时间。

- 活动数据完整、部门树失败时，仍可更新活动。清理已不再引用的名称，仍在引用但未匹配的旧名称保留原值和 `fetch_id`。空树或没有命中都不能证明某个单位已经撤销。
- 引用字段不完整时，只更新确定匹配的名称，保留其余缓存，并标记 `partial`。完全没有明确引用时跳过部门树查询，状态标为未知。
- 名称写入失败时回滚本次名称更新，已清理的无关名称不会恢复。数据库写入、回滚或最终提交失败时停止发布。服务端的历史活动可能还引用本次快照之外的单位。

### Blackboard

在 `blackboard-config.yaml` 里添加课程 ID，并设置请求间隔和资源大小上限。采集器以匿名访客身份访问课程，`access_mode` 固定为 `guest_session`。即使已经通过校外网络网关，也只读取访客可见内容。遇到 HTTP 401、403、登录跳转或登录表单时，标记 `auth_required` 并跳过。

- `blackboard_pages` 记录页面。只有含条目的 `listContent` 页面会进入正文索引。登录页、重复页、导航页和缺失资源都保留状态。
- `blackboard_contents` 保存标题、纯文本说明、类型和来源页面。
- `blackboard_resources` 保存原始与最终 URL、响应状态、文件类型、名称、大小、摘要、路径、来源和分类。文件按 SHA-256 去重，保存在本地 `.artifacts/blackboard/files/`。公开快照只含索引。再次请求时带上已有的 `ETag` 和 `Last-Modified`，收到 HTTP 304 就沿用原记录。

## 维护静态资源

**校车。** [更新班车](../README.md#更新班车)时按站序填写时刻，未公布的时间写 `-`。生效日期包含首尾两天。`windows` 指定自然星期、特殊日期或停运安排，`tables` 保存来源、乘车点和加班车信息。没有覆盖的日期表示尚未核实。旧版文件的 `slotDates` 标明各类班次对应的实际日期。

每次修订都要更换发布标识。发布后核对生效日前后和未公布日期的班次。服务端刷新缓存时直接校验新日历，若失败则沿用上一份有效日历。

**教室地图。** 在 `static/room_map_annotations.json` 标注房号和边界。更新底图时核对编号、坐标和图片尺寸。构建时保留完整楼层图并高亮房间。没有房号的空间只显示概览。

**订阅源。** 修改[订阅源目录](../static/feed_source.json)时保留已有 ID 和中文名。iOS 按地址保存来源，按中文名保存显示偏好。换地址前核对频道、文章、缓存和偏好。来源暂时不可用时先保留原条目。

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

## 验证和发布

提交前运行 `uv run ruff check .`、`uv run ruff format --check .`、`uv run ty check .` 和 `uv run python -m unittest discover -s tests -q`。如果怀疑校方接口字段有变化，可以运行 `uv run python main.py --verify-upstream-contract` 核对响应。

[快照工作流](../.github/workflows/build.yml)将压缩数据库和清单发布为 `snapshot-<Unix 秒数>`。恢复缓存时会校验文件大小、SHA-256、生成时间和数据库结构版本。遇到损坏的文件，可尝试上一次成功发布的版本。旧版课表 JSON 和上游响应缓存已停止发布。

发布后，`Import` 使用 `STATIC_IMPORT_WEBHOOK_URL` 和 `STATIC_IMPORT_WEBHOOK_SECRET` 通知导入服务。该步骤成功只说明请求已入队。接着核对服务端回执中的数据库哈希和生成时间，最后单独确认缓存刷新。

[每小时监控](../.github/workflows/snapshot-monitor.yml)会检查快照和各采集器最近一次成功时间是否超过 36 小时。新发布的快照留出 30 分钟供导入。检查失败时，先看 Actions 摘要和投递编号，再查队列、导入回执和缓存。`python3 -m tools.monitor_snapshot` 只读取状态，不会重新触发导入。
