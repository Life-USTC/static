# Life@USTC Static

下载中国科大的课程、教学班、考试和第二课堂数据。只查[校车时刻](https://static.life-ustc.tiankaima.dev/bus_calendar_v1.json)、[教室地图](https://static.life-ustc.tiankaima.dev/room_maps.json)或[订阅源](https://static.life-ustc.tiankaima.dev/feed_source.json)时，直接读对应的 JSON 即可。

## 下载最新快照

打开[最新发布页](https://github.com/Life-USTC/static/releases/latest)，下载 `data.sqlite.gz` 和 `manifest.json`。解压后可以直接用 SQLite 打开数据库。

<details>
<summary>发布文件和本地构建文件有什么区别？</summary>

发布页只提供数据库和清单。采集时还会在本地生成一个单独的数据库，保存校方没有直接提供、由程序推断的关联。

| 产物 | 内容 |
|------|------|
| `data.sqlite.gz` | 完整 SQLite 快照，供 Bridge 导入及增量构建恢复 |
| `manifest.json` | 快照 schema、生成时间、原始/压缩 SHA-256 与大小、健康状态、各采集器结果及沿用旧课表的学期；Bridge 先读取它避免重复下载 |
| `life-ustc-static-guesses.sqlite` | 无法直接从上游键出的推断关系 |

</details>

```sh
gzip -dk data.sqlite.gz
sqlite3 data.sqlite '.tables'
```

写脚本时先读清单，再按 `compressedSnapshot.url` 下载同一版本的压缩包。下载后用 `compressedSnapshot.sha256` 校验压缩包，解压后再对照 `snapshot.sha256` 校验数据库。

## 更新班车

学校发布新时刻表后，在[线路表](tools/bus_timetables.py)中填写原文、起止日期和各站的发车时间，再在[日历生成器](tools/bus_data_gen.py)中调整假期和调休安排。保留旧表并补上截止日期，方便核对新旧时刻表交接的那一天。

在仓库根目录运行 `uv run python -m tools.bus_data_gen`。按具体日期查班车时使用 `bus_calendar_v1.json`，旧版客户端使用 `bus_data_v3.json`。这两个文件随静态站点发布。

## 本地开发

在仓库根目录运行 `uv run python -m unittest discover -s tests -q` 即可做离线检查。要重新采集校方数据，请先[安装采集工具并配置身份](docs/collection.md)。

<details>
<summary>如何检查快照是否过期、服务端是否已经导入？</summary>

检查发布状态只需要读取公开文件。开发和测试时，日志里不要出现令牌、Cookie、
身份列表或带认证参数的 URL。

正式工作流在打包前检查本地 `build-status.json`。采集失败会停止本次发布，
线上继续提供上一份 Release。完整验收要求各采集器均为 `ok`，且线上快照为 `health: complete`。

读取 [Release 清单](https://github.com/Life-USTC/static/releases/latest/download/manifest.json)
可核对同一份发布的哈希、生成时间和采集状态。`builders.<名称>.status` 表示本次采集是否成功。
`lastSuccessfulAt` 是该采集器上一次完整成功的 UTC 时间。失败时沿用恢复的 SQLite 中的记录，
无法确认时为 `null`。采集器可以按缓存策略跳过历史数据，部分学期也可能回退到上次发布的
课程和课表组合，具体学期见 `retainedCurriculumSemesterJwIds`。

在仓库根目录运行以下命令，从公开清单检查线上发布的新鲜度，无需下载 SQLite 或触发采集。
第二条命令额外要求快照和每个采集器的成功时间距现在都不超过 24 小时。

```sh
python3 -m tools.snapshot_health --published
python3 -m tools.snapshot_health --published --max-age-hours 24
```

表中第一行是快照生成时间，其余行是各采集器最近一次成功时间，均以 UTC 显示。

返回码 `0` 表示检查通过，`1` 表示快照不满足要求或暂时无法读取，`2` 表示参数错误。

加上 `--applied-url` 可核对服务端实际导入的快照。只有数据库的哈希和生成时间都匹配才算成功。

```sh
python3 -m tools.snapshot_health --published \
  --applied-url https://life-ustc.tiankaima.dev/api/catalog/snapshot
```

### 自动监控

- [Static Snapshot](.github/workflows/build.yml) 的 `Verify Release and Server receipt` 在通知入队后每分钟读取公开回执，
  只接受本次构建的哈希和生成时间。摘要显示从生成到首次确认的秒数，包括 Release 发布、排队和采样等待。
  超过 10 分钟会标记警告，监测 30 分钟仍未确认则任务失败。重跑历史任务时，旧快照可能已被后续发布替代。

</details>

<a id="license--warranty"></a>

本项目不提供任何保证，使用风险由使用者自行承担。
