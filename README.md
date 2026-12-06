# Waveform Rescue — 断联双盘独有记录保全

值班员在双机断联后选定保留盘，本服务先把**退役盘独有的 4 KiB 记录槽**写入
限额保全卷，读回逐字节核对后才签发退役许可，并支持源镜像移走后按许可以槽取档。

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
| FastAPI + Compose + 演示请求 | `app/main.py`、`Dockerfile`、`docker-compose.yml`、`demo/` |

槽判定真值表（R=退役盘，S=快照，K=保留盘）：

- R=S=K → 无独有记录，不保全
- R=S≠K → 保留盘已有新内容，退役盘无独有记录
- R=K≠S → 两侧断联后写了相同内容，保留盘可提供
- R≠S 且 R≠K → **保全**

## 运行

```bash
docker compose up -d --build api          # API 监听 :8000
docker compose run --rm demo              # 端到端演示（seed→preserve→verify→permit→移源→取档）
```

不使用 Compose 时：

```bash
pip install -r requirements.txt
RESCUE_VOLUME_DIR=./preserve-volume uvicorn app.main:app --port 8000
API=http://localhost:8000 demo/run_demo.sh
```

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活检查 |
| POST | `/jobs` | 建立任务：三镜像路径 + `quota_bytes`，冻结应保槽集合 |
| GET | `/jobs/{id}` | 进度：应保槽、已存、待存、额度使用/剩余、许可 |
| POST | `/jobs/{id}/preserve` | 续做全部待存槽，超额/读失败时保留已存进度 |
| POST | `/jobs/{id}/slots/{i}/preserve` | 单槽保全（幂等） |
| POST | `/jobs/{id}/verify` | 逐槽从卷读回并比对 |
| POST | `/jobs/{id}/permit` | 全量校验通过才签发退役许可（否则 409） |
| GET | `/jobs/{id}/slots/{i}` | 凭许可读取已归档原字节 |
| POST | `/jobs/{id}/move-sources` | 把三份源镜像移走（卷内数据不受影响） |

演示请求（完整脚本见 `demo/run_demo.sh`）：

```bash
# 建立任务：应保槽 3/4/5，额度正好 3×4096
curl -sS -X POST localhost:8000/jobs -H 'Content-Type: application/json' -d '{
  "job_id":"demo-retired",
  "snapshot_path":"/work/demo/snapshot.bin",
  "retired_path":"/work/demo/retired.bin",
  "kept_path":"/work/demo/kept.bin",
  "quota_bytes":12288}' | jq .
# 保全 -> 校验 -> 许可
curl -sS -X POST localhost:8000/jobs/demo-retired/preserve | jq .
curl -sS -X POST localhost:8000/jobs/demo-retired/verify   | jq '{verified}'
curl -sS -X POST localhost:8000/jobs/demo-retired/permit   | jq .
# 移走源镜像后取档
curl -sS -X POST localhost:8000/jobs/demo-retired/move-sources | jq .
curl -sS localhost:8000/jobs/demo-retired/slots/3 -o slot3.bin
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
```

## 已知边界 / 未完成项

- 单卷单进程内以「卷根路径共享的进程级锁」串行化写；多容器共享同一卷时需要
  外部文件锁或改用数据库，**未实现**。
- 额度不足时不做扩容/换卷迁移，只保留进度并返回可续做的状态；**未实现**配额追加。
- 许可是「一次性全量签发」，未实现按槽分批签发或撤销。
- 演示与测试用规则字节；真实录波格式解析不在范围内。
