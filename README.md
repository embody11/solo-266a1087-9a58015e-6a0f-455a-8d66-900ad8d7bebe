# OCR 评测清单 API

同一页手稿补扫会产生多个扫描件号。本服务用于管理 OCR 评测清单，确保评测件号
不与训练用过的原页（直接或间接同页）重复：登记训练件号与同页判定，提交评测
清单时校验冲突，已发布清单出现冲突即暂停供数，消除后按原编号恢复。

技术栈：FastAPI + SQLite（WAL），docker compose 一键启动。

## 快速开始

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，文档见 http://localhost:8000/docs
```

本地开发：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload          # 数据库默认 ./ocr_eval.db，可用 DB_PATH 覆盖
python -m pytest tests/                # 运行测试（需额外安装 pytest httpx）
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/training-scans` | 登记曾用于训练的扫描件号（幂等） |
| DELETE | `/training-scans/{scan_id}` | 注销训练件登记，相关冲突随之消除 |
| GET | `/training-scans` | 列出已登记训练件号 |
| POST | `/same-page-links` | 按证据号登记两件同页的判定（间接相连也算同页） |
| DELETE | `/same-page-links/{evidence_id}` | 按证据号撤回同页判定（幂等） |
| GET | `/same-page-links` | 列出全部同页判定（含已撤回） |
| POST | `/manifests` | 提交评测件号清单：有冲突退回（409），无冲突发布并发清单号（201） |
| GET | `/manifests/{manifest_id}` | 凭清单号查询：无冲突供出原清单；有冲突只返回冲突的评测件号与训练件号 |
| POST | `/reviews` | 按清单号 + 清单内件号提交人工原文及识别稿，保存后发复核号（201） |
| GET | `/reviews/{review_id}` | 凭复核号查询全文、最少编辑距离与已确认选择 |
| GET | `/reviews/{review_id}/positions/{position}` | 凭复核号查原文某位置：已确认选择 + 全部可行识别稿位置 |
| PUT | `/reviews/{review_id}/positions/{position}` | 确认或改判某位置（`draft_position` 为 null 即判为漏识） |
| POST | `/reviews/{review_id}/confirmations` | 确认的等价写法：位置放在请求体的 `position` 中 |

### 典型流程

```bash
# 1. 登记训练件号
curl -X POST localhost:8000/training-scans -H 'Content-Type: application/json' \
     -d '{"scan_id": "T-001"}'

# 2. 按证据号登记同页判定（同一页手稿的多个补扫件号）
curl -X POST localhost:8000/same-page-links -H 'Content-Type: application/json' \
     -d '{"evidence_id": "E-1", "scan_a": "T-001", "scan_b": "P-100"}'

# 3. 提交清单：含同页件号即退回，返回冲突明细
curl -X POST localhost:8000/manifests -H 'Content-Type: application/json' \
     -d '{"items": ["P-100", "P-200"]}'
# 409 {"detail": "...已退回", "conflicts": [{"eval_scan_id": "P-100", "training_scan_id": "T-001"}]}

# 4. 无冲突则发布并发清单号
curl -X POST localhost:8000/manifests -H 'Content-Type: application/json' \
     -d '{"items": ["P-300"]}'
# 201 {"manifest_id": "MFT-XXXXXXXXXXXX", "status": "published", "items": ["P-300"]}

# 5. 凭清单号查询
curl localhost:8000/manifests/MFT-XXXXXXXXXXXX
# 无冲突: {"status": "published", "items": [...]}
# 有冲突: {"status": "suspended", "conflicts": [{"eval_scan_id": ..., "training_scan_id": ...}]}

# 6. 撤回误判的同页判定 / 注销训练登记后，清单自动按原编号恢复供数
curl -X DELETE localhost:8000/same-page-links/E-1
```

### 逐字对齐复核

人工原文与 OCR 识别稿存在重复字时，某个漏识位置往往有多种解释。复核 API
给出「与全稿最少编辑对齐相容」的全部候选，复核员逐位确认：

```bash
# 1. 按清单号与件号保存两份文本，发复核号（每稿最多 500 个 Unicode 码点）
curl -X POST localhost:8000/reviews -H 'Content-Type: application/json' \
     -d '{"manifest_id": "MFT-...", "scan_id": "P-300",
          "source_text": "啊啊啊", "draft_text": "啊啊"}'
# 201 {"review_id": "REV-XXXXXXXXXXXX", "created": true}

# 2. 查原文第 2 个码点：本处已确认的选择，以及别处确认不变时仍可能的
#    全部识别稿位置（1 基，null 表示判为漏识）；每个选项都出现在某种
#    全稿最少编辑对齐中
curl localhost:8000/reviews/REV-XXXXXXXXXXXX/positions/2
# {"position": 2, "source_char": "啊", "confirmed": null,
#  "option_positions": [1, 2, null],
#  "options": [{"draft_position": 1, "kind": "match"},
#              {"draft_position": 2, "kind": "match"},
#              {"draft_position": null, "kind": "omission"}],
#  "omission_possible": true, ...}

# 3. 确认 / 改判。新选择必须与当时别处确认同处一种最少编辑对齐，
#    否则 409 退回且不改变已有确认
curl -X PUT localhost:8000/reviews/REV-XXXXXXXXXXXX/positions/2 \
     -H 'Content-Type: application/json' -d '{"draft_position": null}'
```

设计要点：

- **不枚举对齐方案**：先用前向 / 后向距离矩阵求最少编辑距离 `d`；一条边
  落在某个最优对齐上当且仅当 `前向[起点] + 边权 + 后向[终点] == d`。据此
  在最优对齐 DAG 上做一次 O(m·n) 约束可达性推进，即得选项全集，或判定新
  选择能否与别处确认共存。
- **同一份确认快照**：一次查询只用一条 SELECT 取回该复核号的全部确认，排除
  本位置自身后作为约束，因此返回的选项与「保留别处确认」严格一致。
- **原子写入**：确认与查询状态在同一事务内；不一致（409）或写入失败整体回滚，
  已有确认保持不变。同一（清单号, 件号）只发一个复核号，文本不同拒绝覆盖。
- 插入、删除、替换各计一步；位置一律 1 基；码点计数用 Python `len(str)`
  （非 BMP 字符也按一个码点计）。

## 设计说明

- **同页关系增量物化**：`scan_components` 表维护每个件号所属的连通分量。
  登记判定时合并分量；撤回判定时仅在受影响分量内做 BFS 判断是否分裂。
  按清单号查询只做 SELECT，无需重新串联同页判定。
- **冲突增量物化**：`conflicts` 表维护 `(清单号, 评测件号, 训练件号)` 三元组，
  始终精确等于「清单内评测件所在分量含训练件」的全部组合。清单供数状态由
  该表派生：有冲突即暂停供数，只返回冲突对；冲突清空即按原编号供出原清单。
- **事务原子性**：训练登记、同页判定的变动与供数结论（conflicts 表）在同一
  SQLite 事务（`BEGIN IMMEDIATE`）内提交；任一步失败整体回滚，沿用原状态。
- **幂等性**：重复登记训练件 / 同一判定返回 200 不产生副作用；重复撤回判定
  幂等；已撤回的证据号可重新登记同一对件号；证据号不得改指其他件号对（409）。

## 目录结构

```
app/
  main.py       # FastAPI 路由
  store.py      # 领域逻辑：分量维护、冲突物化、清单发布、逐字复核确认
  alignment.py  # 逐字对齐：距离矩阵、最优边判定、约束可达选项
  db.py         # SQLite 连接、schema、写事务
tests/test_api.py
Dockerfile / docker-compose.yml
```
