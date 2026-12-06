# Waveform Rescue — 断联双盘独有记录保全

值班员在双机断联后选定保留盘，本服务先把**退役盘独有的 4 KiB 记录槽**写入
限额保全卷，读回逐字节核对后才签发退役许可，并支持源镜像移走后按许可以槽取档。

档案柜里的多块保全盘由**盘册（disk catalogue）**管理：档案员登记盘签和只读挂载
路径，复盘员按任务号、槽号和预期 SHA-256 查询哪一块盘能一次取齐所有槽；没有单盘
可满足时逐槽列出候选盘并标明缺档。查询只使用开查时已生效的目录快照，重扫期间照常
可查，拔盘或服务重启后盘册仍在。

## 规则与实现

| 需求 | 实现 |
| --- | --- |
| 三份镜像等长、每 4 KiB 槽一条独立记录 | `app/layout.py`：按槽流式比较，长度不等/非 4 KiB 整数倍直接拒绝 |
| 退役盘槽 ≠ 断联前快照 **且** ≠ 保留盘同槽字节 | `differing_slot_indexes_file`，两个比较都不同才算应保全 |
| 保存槽号和原字节 | `job.json` 冻结槽号集合与每槽 SHA-256；槽文件按原字节落盘 |
| 保全卷按原记录字节限额 | `quota_bytes` 对每槽 `4096` 字节计费，去重后只计一次 |
| 读写失败/超额保留已存进度 | 每槽提交顺序：先原子写槽文件 → 读回校验 → 原子更新 `manifest.json`；仅在 manifest 落盘后占额 |
| 重启后按原任务续做、已存槽不重复占额 | 所有状态在卷上（`job.json`/`manifest.json`/`slots/`），每次请求新建 `VolumeStore`；`store_slot` 对已存槽幂等 |
| 所有应保槽读回核对后才发许可 | `issue_permit` 先 `verify_all` 全量读回逐字节比对，任一缺失/损坏即返回 409 |
| 移走源镜像后凭许可取档 | 许可与槽字节都在卷上；`GET /jobs/{id}/slots/{i}` 校验许可后返回字节 |
| 登记盘签 + 只读挂载路径，读已签发许可 | `app/catalog.py`：只读扫描 `<mount>/jobs/<task>/permit.json`，登记任务号、槽号、摘要，返回目录版号；挂载不会被写入 |
| 重扫带所见版号，成功后整份换掉该盘目录 | `POST /catalog/disks/{label}/rescan`，版本匹配才原子替换；失败时保留当前版 |
| 读盘失败/许可损坏/版号已更新 → 保留当前版并说明原因 | 分别返回 503 / 409 / 409（版号冲突附带当前目录），目录文件不动 |
| 复盘查询：任务号 + 槽号 + 预期 SHA-256，列出能取齐的盘签和版号 | `POST /catalog/lookup`，`complete_disks` 只含逐槽摘要全部匹配的盘 |
| 无单盘可满足 → 逐槽候选盘并标明缺档 | `per_slot[].candidates` + `missing`；摘要不符的盘只出现在 `mismatched_disks`，绝不算候选 |
| 一次查盘只用开查时已生效的目录 | `CatalogStore.snapshot()` 在请求开始时一次性读取已提交记录 |
| 重扫期间照常查 | 扫描在提交锁之外完成；仅短小的提交/快照读写持锁（有并发测试） |
| 拔盘或服务重启后仍可查 | 目录记录持久化在 `RESCUE_CATALOG_DIR`，每盘一个原子替换的 JSON 文件 |
| FastAPI + Compose + 演示请求 | `app/main.py`、`Dockerfile`、`docker-compose.yml`、`demo/` |

槽判定真值表（R=退役盘，S=快照，K=保留盘）：

- R=S=K → 无独有记录，不保全
- R=S≠K → 保留盘已有新内容，退役盘无独有记录
- R=K≠S → 两侧断联后写了相同内容，保留盘可提供
- R≠S 且 R≠K → **保全**

## 运行

```bash
docker compose up -d --build api          # API 监听 :8000
docker compose run --rm demo              # 原保全流程演示（seed→preserve→verify→permit→移源→取档）
docker compose run --rm catalog-demo      # 盘册演示（登记→查盘→重扫→离线查）
```

不使用 Compose 时：

```bash
pip install -r requirements.txt
RESCUE_VOLUME_DIR=./preserve-volume RESCUE_CATALOG_DIR=./rescue-catalog \
  uvicorn app.main:app --port 8000
API=http://localhost:8000 demo/run_demo.sh
API=http://localhost:8000 demo/run_catalog_demo.sh
```

## HTTP 接口

### 保全任务

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查（含卷与盘册根路径） |
| POST | `/jobs` | 建立任务：三镜像路径 + `quota_bytes`，冻结应保槽集合 |
| GET | `/jobs/{id}` | 进度：应保槽、已存、待存、额度使用/剩余、许可 |
| POST | `/jobs/{id}/preserve` | 续做全部待存槽，超额/读失败时保留已存进度 |
| POST | `/jobs/{id}/slots/{i}/preserve` | 单槽保全（幂等） |
| POST | `/jobs/{id}/verify` | 逐槽从卷读回并比对 |
| POST | `/jobs/{id}/permit` | 全量校验通过才签发退役许可（否则 409） |
| GET | `/jobs/{id}/slots/{i}` | 凭许可读取已归档原字节 |
| POST | `/jobs/{id}/move-sources` | 把三份源镜像移走（卷内数据不受影响） |

### 盘册

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/catalog/disks` | 登记盘签 + 只读挂载路径，扫描已签发许可，返回目录版号 1 |
| GET | `/catalog/disks` | 列出全部已登记盘（盘签、版号、任务/槽号/摘要） |
| GET | `/catalog/disks/{label}` | 单盘目录 |
| POST | `/catalog/disks/{label}/rescan` | 带所见版号重扫；版本不符 409，读盘失败 503，许可损坏 409，均保留当前版 |
| POST | `/catalog/lookup` | 任务号 + `[{"index","sha256"}]`，返回能取齐的盘与逐槽候选/缺档 |

盘签用作 URL 路径段，不能包含 `/` 或 `\`；其余字符（含中文）均可，落盘时百分号编码。

演示请求（完整脚本见 `demo/run_catalog_demo.sh`）：

```bash
# 登记（盘 A 只有槽 3、5；盘 B 只有槽 4、5）
curl -sS -X POST localhost:8000/catalog/disks -H 'Content-Type: application/json' \
  -d '{"label":"A-001","mount_path":"/work/demo/disk-a"}' | jq '{"label",version}'
# 查盘：无一块盘能取齐（另请求一个谁也缺的槽 6）
curl -sS -X POST localhost:8000/catalog/lookup -H 'Content-Type: application/json' -d '{
  "task_id":"replay-task-01",
  "slots":[{"index":3,"sha256":"6ccc55c7..."},
           {"index":4,"sha256":"ea78686a..."},
           {"index":6,"sha256":"..."}]}' | jq '{complete,complete_disks,missing_slots}'
# 重扫（必须带登记/上次目录返回的版号）
curl -sS -X POST localhost:8000/catalog/disks/A-001/rescan \
  -H 'Content-Type: application/json' -d '{"version":1}' | jq '{"label",version}'
# 盘拔走之后仍可查
curl -sS -X POST localhost:8000/catalog/lookup -H 'Content-Type: application/json' -d @lookup.json | jq .
```

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest tests -q
```

## 卷布局

```
preserve-volume/jobs/<job_id>/
  job.json       # 冻结的应保槽号、原字节 SHA-256、额度
  manifest.json  # 已存槽（占额依据）、许可
  permit.json    # 退役许可
  slots/<i>.bin  # 原字节

rescue-catalog/disks/<percent-encoded label>.json   # 整盘目录（版号、任务/槽号/摘要）
```

## 已知边界 / 未完成项

- 保全卷与盘册各自使用「根路径共享的进程级锁」串行化提交；多容器/多进程共享同一
  卷或目录时需要外部文件锁或数据库，**未实现**。多个 API 副本同时重扫同一盘签时
  版号检查不跨进程，后写者可能覆盖先写者（单进程内已正确拒绝陈旧版号）。
- 版号只增不减；没有删除盘签或让盘签退役的接口，**未完成**。
- `RESCUE_CATALOG_DIR` 内某个目录文件被手工损坏时，列目录与查询会整体返回 409，
  未做「跳过损坏盘」或「从挂载重建」的自动修复。
- 查询只看许可里签发的槽；任务仍在进行、尚未签发许可的槽无法从盘册看到。
- 额度不足时不做扩容/换卷迁移，只保留进度并返回可续做的状态；**未实现**配额追加。
- 许可是「一次性全量签发」，未实现按槽分批签发或撤销。
- 演示与测试用规则字节；真实录波格式解析不在范围内。
- 本环境没有 Docker，Compose 配置只做了 YAML 结构校验，未实际 `compose up`；
  两个演示脚本均已针对本机 uvicorn 实跑通过。
