# 地方声音档案馆 · 本地存储柜迁移后端

用 **Python 标准库（`http.server` + `sqlite3`，无第三方依赖）** 实现的本机 HTTP 后端，
配合若干可独立启停、各自持久化字节的**本地柜服务**，模拟录音从将退役存储柜搬走的全过程。

- 管理后端：登记、补存、退架许可、恢复下载、查询，全部状态落 SQLite。
- 本地柜：独立 HTTP 进程 + 独立磁盘目录，只按「档案编号 + 分片种类」存原始字节。
- 三种分片任取两种即可重建原件；退架按严格冗余规则发整柜许可；全流程支持幂等与重启续办。
- 展陈服务：把馆藏录音剪成公开解说节目——权利人/有编号许可管理、按授权视图混音、
  固定版次、字节范围播放与强 ETag；撤权后历史版立即去掉对应贡献，长度与位置不变。
- 永久除藏：按移交约定以办理单永久除藏一份录音——受理即停止下载/入藏/补存/新节目采用，
  逐柜实际核实清除（含未入账分片），柜失联不误报完成，恢复上线后凭原单结案。
- 协作审听：两位剪辑员从同一底稿各自另存、三方合稿（冲突须选边），审听意见只针对剪辑
  编排并沿版本来历传播（挪位置/换来源/叠音即失效，长静音不增加判定工作量），全轴覆盖
  且满足既有发布条件后凭办理单转正为公开版；幂等可重放，撤回不改历史回执，重启可续办。

---

## 1. 目录结构

```
archive/
  shards.py      分片切分 / 校验 / XOR 重建（纯函数，无 IO）
  cabinet.py     本地柜服务（独立进程、独立目录、故障注入接口）
  server.py      管理后端（SQLite、幂等请求、退架冗余核算、恢复下载、展陈服务、协作审听）
  exhibition.py  展陈节目：WAV 解析/生成、区间运算、按授权视图窗口化混音（纯函数）
  collab.py      协作审听：版本 DAG、三方合稿、LCA 校验、审听意见沿来历传播（纯函数）
  client.py      标准库 HTTP 小客户端
tests/
  test_archive.py        15 个端到端测试（迁移与退架）
  test_exhibition.py     10 个端到端测试（展陈服务）
  test_deaccession.py    13 个端到端测试（永久除藏）
  test_collaboration.py  17 个端到端测试（协作审听）
scripts/
  start_all.sh / stop_all.sh   真实进程一键启停
  curl_demo.sh                 curl 走查核心接口
  curl_deaccession.sh          curl 走查永久除藏接口
  curl_collaboration.sh        curl 走查协作审听接口
demo.py             进程内完整剧情演示（停柜/损坏/丢回复/退架/恢复）
demo_exhibition.py  展陈剧情演示（叠放混音/撤权前后/旧 ETag 续传）
demo_deaccession.py 除藏剧情演示（柜失联待确认/恢复上线结案/其他录音仍播）
demo_collaboration.py 协作审听剧情演示（另存/合稿冲突选边/意见传播/转正）
run_tests.py   一键复跑全部测试
```

---

## 2. 分片模型

每份录音登记不可变的**档案编号**、**原始长度**和整体 **SHA-256 校验值**，并切成三种等长分片：

| 分片 | 含义 |
| --- | --- |
| `first`  | 前半；长度为奇数时多出的字节归前半 |
| `second` | 后半；奇数长度时在**尾部补一个 0 字节**，与前半等长 |
| `check`  | `first` 与补零后 `second` 的**逐字节异或** |

三种分片满足 `check = first XOR second`，因此**任取两种**就能推出第三种，
再拼接并按登记的原始长度裁回（去掉补的 0）即得原件。
每种分片在数据库里都登记了独立的 SHA-256 与长度，任何副本都要**实时回读核对**才算数。

---

## 3. 快速开始

要求 Python 3.9+（开发验证于 3.11），无需 `pip install`。

### 3.1 一键复跑测试（推荐先跑这个）

```bash
python3 run_tests.py
# 等价于 python3 -m unittest -v tests.test_archive
```

### 3.2 进程内完整剧情演示

```bash
python3 demo.py
```

会在临时目录真实启动 1 后端 + 5 柜，依次演示登记、停柜、损坏副本、回复丢失、
退架被拒/发证/执行、迟到补存被拒、最终恢复。

### 3.3 展陈服务剧情演示

```bash
python3 demo_exhibition.py
```

演示叠放混音、受访者撤权前后（含历史版）、旧 ETag 续传、迟到许可只用于再发布、
馆员溯源查询。

### 3.4 永久除藏剧情演示

```bash
python3 demo_deaccession.py
```

演示受理除藏（一台旧柜失联，办理单停在「仍待确认」）、受理即刻停止下载/补存/
新节目采用、当前版与历史版同步去掉该档案贡献、柜恢复上线后同号重送结案。

### 3.5 真实进程方式

```bash
# 启动 1 个后端(8080) + 4 个柜(9101-9104)，数据落在 ./run/data
./scripts/start_all.sh

# curl 走查登记/补存/幂等/下载/退架被拒/查询
./scripts/curl_demo.sh

# 停止全部服务（数据保留在 ./run/data，删除该目录即清空）
./scripts/stop_all.sh
```

也可以手工分别启动：

```bash
# 柜（每个柜一个进程、一个目录）
python3 -m archive.cabinet --id cab-1 --dir ./run/data/cab-1 --port 9101
# 后端
python3 -m archive.server --db ./run/data/archive.db --port 8080
# 若后端在容器/代理后，柜回呼核验需要用对外地址，显式指定：
python3 -m archive.server --db ./run/data/archive.db --port 8080 \
    --public-url http://127.0.0.1:8080
```

---

## 4. HTTP 接口（管理后端，默认 8080）

### 柜与录音

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/cabinets` | 登记柜 `{cabinet_id, base_url}`（先做健康检查） |
| `GET`  | `/cabinets` | 列出柜及当前可达性 |
| `POST` | `/recordings` | 登记并初次存放；档案编号放请求头 `X-Recording-Id`，body 为原始字节 |
| `GET`  | `/recordings/{id}` | 元数据（长度、整体校验值） |
| `GET`  | `/recordings/{id}/placement` | 放置明细，每个副本带 `live_verified` 实时校验结果与问题清单 |
| `GET`  | `/recordings/{id}/download` | 恢复下载，响应头带整体校验值与实际取用副本；无法恢复返回 409 |

初次存放时三种分片分别落到三个**不同**的健康柜。

### 补存（稳定编号、幂等）

`POST /supplements`

```json
{
  "request_id": "sup-0001",
  "recording_id": "REC-1",
  "shard_type": "first",
  "target_cabinet": "cab-4",
  "simulate_lost_reply": false
}
```

- 没有原始上传件也能办：优先**复制**同种类的完好副本；否则取另外两种分片 **XOR 重建**。
- 无论复制还是重建都要过校验；写入目的柜后再**回读核对**，通过才计入账面副本。
- `request_id` 稳定：**同号同内容**重发返回原办理结果；**同号改内容**返回 409 拒绝。
- `simulate_lost_reply=true` 让柜「执行写入但不回响应」；后端保留 `in_progress`，
  同号重发时探测到柜上已实存且校验通过，幂等收敛为 `completed`。
- 已持有退架许可的柜永久退架，向其补存一律 409，迟到结果也无法让它重新入账。

### 退架（整柜许可）

`POST /retirements`：`{"request_id":"ret-0001","cabinet_id":"cab-1"}`

发出许可前，对该柜上**每一份受影响录音**做实时核验，规则为：

> 扣除「本次拟退柜」与「所有此前已发有效许可的柜」之后，
> **再任抽掉一个剩余柜**，仍能从经校验的实存副本取得**至少两种不同分片**。

细则落实：

- 无法核实的柜（不可达、读失败、校验不符）**不计入**可用依据；
- 同柜存放多种片不算互相独立的柜——只有当某柜是某分片的**唯一**经校验持有者时，
  再失去它才会让该种类消失，这种情况直接判不达标；
- 许可**一经发出即永久占用**这次退架，柜尚未执行、失联、超时、后端重启都不会把它重新计为可用；
- 并发退架在后端全局锁内**串行核算**，不可能共用同一份冗余；
- 达标返回 `permit_id`；不达标返回 409，`blocked_recordings` 给出每份受阻档案与具体原因。

`POST /retirements/execute`：`{"permit_id":"permit-..."}` 通知持许可柜清除分片。
柜在删除前必须回呼后端 `/permits/verify` 核验「许可属于本柜且含该档案分片」，
伪造许可或他柜许可一律 403。执行成功后后端同步移除账面副本，许可置 `executed`。

### 查询

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/supplements?request_id=...` | 补存办理记录（不带编号则列全部） |
| `GET` | `/retirements?request_id=...` | 退架申请记录，含被拒时的受阻档案明细 |
| `GET` | `/permits` | 全部许可（`issued` / `executed`）及明细 |
| `GET` | `/events` | 最近事件流水 |

### 永久除藏（办理单制）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/deaccessions` | 受理/继续办理 `{request_id, recording_id}`；同号同档重送继续同一办理单 |
| `GET` | `/deaccessions` | 办理单列表（可按 `?request_id=` / `?recording_id=` 过滤） |
| `GET` | `/deaccessions/{request_id}` | 单查询：状态、仍待确认的柜或素材、逐柜核实明细 |
| `GET` | `/deaccessions/verify` | 柜删除前回呼核验（柜身份 + 删除授权 + 档案范围），柜专用 |

详细语义与 curl 示例见第 9 节。

---

## 5. 柜服务的故障注入接口（仅本机演示用）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| `POST` | `/admin/fail-read` | 整柜读取返回 503（模拟一柜读不出来），进程与磁盘仍在 |
| `POST` | `/admin/ok-read` | 恢复可读 |
| `POST` | `/admin/corrupt` | body `{recording, shard_type}`，把某副本首字节翻转制造损坏 |
| `POST` | `/admin/drop-next` | 下一次写入/删除**执行后不回 HTTP 响应**（模拟回复丢失） |

柜的正常接口：`GET /health`、`GET /shards?recording=`、`GET /shard?recording=&type=`、
`POST /shard?recording=&type=`、`POST /delete?...&verify=<后端核验地址>`。
独立停柜就是直接结束该进程；用同一 `--dir` 重启后字节仍在。

---

## 6. 关键正确性设计

- **不可变登记**：同一档案编号再次上传但长度/校验值不同，返回 409，绝不覆盖。
- **副本只认真实校验**：账面 `copies` 只是索引；退架与下载都以实时回读 + SHA-256/长度核对为准，
  损坏副本会被跳过并在 `problems` 中说明。
- **恢复的两道校验**：先用至少两种分片 XOR 重建并自检三片关系，再核对整体长度与登记校验值，
  全部通过才返回原件；不足两种可用分片时明确 409 失败。
- **许可永久占用**：`permits` 表只增不改状态，退架核算始终把所有持许可柜排除在外，
  与柜是否真的执行、是否在线无关。
- **幂等与续办**：所有补存/退架请求以 `request_id` 为主键、内容哈希防同号改内容；
  办理结果整体落库，后端重启后可继续办理并查清放置、已授权与已执行结果。
- **并发安全**：补存与退架在全局锁内串行完成评估（其间只访问柜、柜不回呼后端，不会自死锁）；
  唯一会触发柜回呼的删除执行放在锁外，回呼走只读连接。
- **持久化**：SQLite 开启 WAL；柜字节以 `tmp + os.replace` 原子落盘，各自目录互不共享。

---

## 7. 测试覆盖（`run_tests.py`，55 项）

迁移与退架（`tests/test_archive.py`，15 项）：
奇数长度补零与三种两两重建、原件下载、停柜+损坏仍恢复、无原件 XOR 重建补存、
回复丢失同号收敛、退架发证与执行、冗余不足被拒且可查、并发退架不共用冗余、
不可达柜不计依据、同柜多片不独立、后端重启续办、无法恢复明确失败、
迟到补存不能让退架柜重新入账、柜拒绝无有效许可的删除、不可变编号冲突。

展陈服务（`tests/test_exhibition.py`，10 项）：
叠放混音与 16 位限幅、空隙填零与同一录音复用、撤权后当前版与历史版同步生效
（重叠许可逐张撤回）、迟到许可只用于再发布、字节范围与旧 ETag 续传
（If-Range 不匹配返回完整响应）、柜全离线后尾部范围按块播放 + 重启续播、
各类发布失败保持原版、名单首次发布后冻结、溯源查询按状态变化分段、重启持久化。

永久除藏（`tests/test_deaccession.py`，13 项）：
受理后停止下载/入藏/补存/新节目采用且其他档案不受影响、当前版与历史版同步
去掉贡献（长度/时间轴/其他录音不变、ETag 失效）、来源查询区分除藏与普通撤回、
柜失联不报完成且恢复上线后凭原单结案、回复丢失未入账分片一并清除、
已获退架许可未清空的柜纳入结案核实且许可事后仍可执行、其他档案退架照常、
同号同档续办与同号改档/重复立单拒绝、迟到补存与重新入藏不能写回、
后端重启后续办、馆内节目片段清除且其他录音素材与版次保留、
删除授权核验（伪造/越范围删除被拒）、受理后发布失败不留未计入素材。

协作审听（`tests/test_collaboration.py`，17 项）：
另存版本与全局片段编号（原稿不变、编号不复用）、单边增删改直接合稿、
同片段不同字段改动同时纳入、同字段冲突与删除/修改冲突的选边消解、
底稿必须是最近共同底稿（LCA）、坐标不合法与长度上限拦截、合稿保留两版来历、
审听意见的来历路径有效性（无来历不借、挪位置/换来源/叠音分段失效、静音须覆盖）、
合稿从不同父稿继承不同区间且不借平行稿意见、旧稿补签流向后代、
按版查有效意见与待审空档、长静音判定耗时与样本数无关、多次分支合回不穷举路径、
全轴覆盖且满足发布条件才转正、转正幂等与同号换稿拒绝、撤回不改历史回执、
转正与撤回并发串行、发布失败不切换公开节目、重启持久化与直接发布入口保留。

---

## 8. 展陈服务：节目发布、授权视图与公众播放

馆员把馆藏录音剪成一段公开解说节目。源文件与节目均为 **8 kHz、单声道、
有符号 16 位 PCM WAV**；样本区间**左闭右开、从零编号**。

### 8.1 授权管理

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/rights/holders` | 登记权利人 `{"recording_id": "...", "holder": "..."}`；首次成功发布后名单固定，再登记返回 409 |
| `GET`  | `/rights?recording_id=...` | 权利人名单（是否已固定）与全部许可 |
| `POST` | `/rights/licenses` | 录入有编号许可 `{"recording_id", "holder", "start", "end"}`，覆盖该录音的一个样本区间；同一人可给多张重叠许可 |
| `POST` | `/rights/licenses/revoke` | 永久撤回 `{"license_id": N}`；重复撤回返回 `already_revoked` |

授权语义：

- 参与发布的录音须**至少登记一位权利人**；名单在首次成功发布后固定（许可仍可随时补录）。
- 某源样本只有在**其所有权利人各自都有许可覆盖**时才参与混音；同一人多张重叠许可取并集。
- 每一版只采用**发布生效时已有且有效**的许可（发布时快照）；之后新增的许可只用于再发布。
- 撤回后，只要其中一位权利人已没有该版可用的其他许可覆盖该样本，就去掉这处贡献；
  该变化对仍可访问的历史版同样生效，节目长度、其他录音与它们的位置保持原样。

### 8.2 发布与播放

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/program/publish` | 发布节目：`{"segments": [{"recording_id", "source_start", "source_end", "program_start"}, ...]}` |
| `GET`  | `/program` | 公众播放入口：当前版 WAV 音频（只提供节目音频） |
| `GET`  | `/program/versions` | 版次列表与当前版次 |
| `GET`  | `/program/versions/{n}` | 固定版次 WAV 音频（按当前授权视图） |
| `GET`  | `/program/versions/{n}/sources?start=&end=` | 馆员溯源查询（缺省为整首节目） |

- 同一录音可多次使用，也可叠在其他录音上；空隙填零；同一位置把可公开的各段样本相加，
  最后限制到 16 位取值范围；节目长度到最后一段在节目中的结束位置为止。
- 发布时逐件做档案校验（分片重建 + 整体校验）与 WAV 格式检查；
  **无效区间、格式不符或校验不过都发布失败，播放地址仍指向原版**。
- 成功发布产生可独立访问的固定版次，节目地址切到该版；版次的源片段落盘在后端
  `programs/` 目录，**原存储柜离线、服务重启后仍可播放**。

### 8.3 范围请求与强 ETag

- `GET /program` 与 `GET /program/versions/{n}` 支持普通 GET 与单一
  `Range: bytes=a-b`（含 `bytes=a-`、`bytes=-n`），命中返回 `206` 与 `Content-Range`，
  无法满足返回 `416`。
- 每个响应带当前视图的**强 ETag**（形如 `"v1g2"`：版次 + 授权视图代数），
  音频字节变化后旧值失效。
- `If-Range` 携带旧 ETag 时返回**当前视图的完整响应**（`200`），
  避免续传前后两段来自不同授权状态；匹配时正常返回 `206`。
- 一次读请求只使用一个版次和一份授权视图；撤回成功后，选定视图的新请求立即反映撤回，
  已选定视图的读请求可按原视图完成。
- 范围请求**只读取并混合响应涉及的音频块**（按段文件 seek 读取），
  不恢复整份原录音、不重做整首节目再切字节。

### 8.4 溯源查询

`GET /program/versions/1/sources?start=0&end=12000` 按状态发生变化的位置分段返回：
每个区间内重叠的来源分别列出，含来源编号、对应的源区间、发布时覆盖该段的许可编号
（按权利人分组，含之后被撤回的）及当前是否可播。

### 8.5 curl 速查

```bash
# 登记权利人并录入许可（区间左闭右开，样本从零编号）
curl -s -XPOST localhost:8080/rights/holders \
  -d '{"recording_id":"REC-1","holder":"受访者甲"}'
curl -s -XPOST localhost:8080/rights/licenses \
  -d '{"recording_id":"REC-1","holder":"受访者甲","start":0,"end":8000}'

# 发布：REC-1 的 [0,8000) 放到节目 0 处，REC-2 的 [16000,24000) 叠到 4000 处
curl -s -XPOST localhost:8080/program/publish -d '{"segments":[
  {"recording_id":"REC-1","source_start":0,"source_end":8000,"program_start":0},
  {"recording_id":"REC-2","source_start":16000,"source_end":24000,"program_start":4000}]}'

# 公众播放：完整 GET / 尾部范围 / 带 ETag 的续传
curl -s -D- -o program.wav localhost:8080/program          # 响应头里有 ETag
curl -s -H 'Range: bytes=-3200' localhost:8080/program -o tail.bin
curl -s -D- -H 'Range: bytes=44-1043' -H 'If-Range: "v1g0"' \
  localhost:8080/program -o part.bin        # ETag 已过期时返回 200 完整响应

# 撤回许可（永久）：当前版与历史版立即反映
curl -s -XPOST localhost:8080/rights/licenses/revoke -d '{"license_id":1}'

# 馆员溯源
curl -s 'localhost:8080/program/versions/1/sources?start=0&end=12000'
```

---

## 9. 永久除藏：办理单、结案核实与查询

馆员按移交约定提交**档案编号 + 办理单号**，为一份已登记录音办理永久除藏。
办理单全档唯一、可幂等续办；结案以**每个柜的实际回报**为准，柜失联、
删除执行后未回包、服务重启都不会误报完成。

### 9.1 受理即生效的冻结

`POST /deaccessions` 受理成功的同一时刻起，该档案：

- **永久停止原件下载**（`GET /recordings/{id}/download` → 409）；
- **永久停止新的入藏**（同号重新登记 → 409，即使内容一致）；
- **永久停止补存**（`POST /supplements` → 409；受理前正在办理、
  因回复丢失处于 `in_progress` 的补存同号重发同样 409，
  不会让已除藏内容重新可用或写回柜上）；
- **不能再被新节目采用**（`POST /program/publish` 含该档案 → 409；
  发布在锁内事务里复查，受理后失败的发布整体回滚，
  不会在 `programs/` 留下未计入素材）。

已发布的当前版与历史版**继续可访问**：自受理时刻起所有版次去掉该档案的
声音贡献，各版时间轴、节目长度与其他录音的位置保持原样，仍按现有规则混音；
音频变化使原 ETag 失效（授权视图代数把除藏计入）。已选定旧视图且取得响应
内容的请求可按原视图传完。来源查询保留档案编号与坐标，并以
`deaccessioned: true` 与普通许可撤回区分。

### 9.2 结案核实（可重入的一轮）

受理时即跑一轮结案核实；未结案的办理单在**同号同档重送**时再跑一轮：

1. **逐柜核实**：受理时已登记的每个柜（快照留存）都要确认已无该档案分片，
   受理后新登记的柜一并核实。包括**已获退架许可但尚未清空**的柜。
2. **以柜的实际列表为准**：先 `GET /shards?recording=` 列出实存分片——
   实际写入却因回复丢失**未记入放置账**的分片也在清除范围——逐片删除后
   再列表复核，**只有柜明确回报为空才计为已确认**；
   账上无副本、柜超时都**不能**记为已清除。
3. **删除授权**：每办理单每柜一张删除授权（`deaccession_permits`），
   柜删除前回呼 `GET /deaccessions/verify` 核验柜身份、授权与档案范围；
   授权只覆盖本单档案，**删除范围只到这份档案**，伪造或越范围一律 403。
4. **馆内素材**：清除服务保存的该录音节目片段（`programs/` 下对应 pcm 文件）
   及办理中产生的副本（`.tmp` 残留）；其他录音的素材与可播放版次保留。
   这里的清除指服务所管理文件中的可读内容，不含外部备份与磁盘残留。
5. 全部柜确认 **且** 馆内素材清除 → 状态置 `completed`（实际结案）；
   否则保持 `accepted`，`pending` 明确列出仍待确认的柜或素材。

结案核实分「锁内备单 → 锁外柜通讯 → 锁内回写」三段，柜的核验回呼只读，
不会与结案线程互锁；后端重启后凭同一办理单继续核实。

### 9.3 幂等规则

- **同号同档重送**：继续同一办理单（已结案则直接返回结案结果）；
- **同号改档**：409 拒绝；
- **同一档案已有办理单**：409 拒绝重复立单，响应指明已有办理单号。

### 9.4 办理单查询

`GET /deaccessions/{request_id}` 返回示例：

```json
{
  "request_id": "DAC-0001",
  "recording_id": "REC-1",
  "status": "accepted",                  // accepted=已受理 | completed=实际结案
  "accepted_at": "2026-12-06T09:00:00+00:00",
  "completed_at": null,
  "cabinets_at_acceptance": ["cab-1", "cab-2", "cab-3", "cab-4"],
  "pending": {"cabinets": ["cab-3"], "program_assets": false},
  "cabinets": [
    {"cabinet_id": "cab-1", "permit_id": "dpermit-...", "confirmed": true,
     "found": ["first"], "deleted": ["first"], "remaining": []},
    {"cabinet_id": "cab-3", "permit_id": "dpermit-...", "confirmed": false,
     "note": "柜不可达，无法核实: ..."}
  ],
  "assets": {"cleared": true, "files": ["v1_seg0.pcm"],
             "removed": ["v1_seg0.pcm"], "errors": []}
}
```

### 9.5 curl 速查

```bash
# 受理（或同号同档重送以继续办理）
curl -s -XPOST localhost:8080/deaccessions \
  -d '{"request_id":"DAC-0001","recording_id":"REC-1"}'

# 办理单查询：状态 / 仍待确认的柜或素材 / 逐柜明细
curl -s localhost:8080/deaccessions/DAC-0001
curl -s 'localhost:8080/deaccessions?recording_id=REC-1'

# 受理后的冻结效果（均为 409）
curl -s localhost:8080/recordings/REC-1/download
curl -s -XPOST localhost:8080/supplements \
  -d '{"request_id":"sup-9","recording_id":"REC-1","shard_type":"first","target_cabinet":"cab-4"}'

# 已发布版本仍可访问，贡献已去掉；溯源可区分除藏
curl -s localhost:8080/program/versions/1 -o v1.wav
curl -s 'localhost:8080/program/versions/1/sources?start=0&end=12000'
```

一键走查：`./scripts/start_all.sh` 之后执行 `./scripts/curl_deaccession.sh`。

---

## 10. 协作审听：稿件版本、三方合稿、审听意见与转正

两位剪辑员从同一份存稿各自修改。系统把每份剪辑编排存为**不可变的稿件版本**，
另存产生单父版本、合稿产生双父版本，整体构成一张版本 DAG；片段编号 `seg_id`
在整份稿的修订历史中**全局唯一、不重复分配、永不复用**（删除只是新版本不再引用）。

### 10.1 数据模型与坐标

- 片段沿用节目坐标：`recording_id`（馆藏编号）、`source_start/source_end`
  （源样本区间，左闭右开）、`program_start`（节目起点）。
- 版本只增不改：`POST /scripts` 从任一存稿增、删、改片段后另存为新版，原稿不变；
  新增片段不带 `seg_id`，由后端分配全局编号；旧片段带原编号表示改字段或保留，
  不出现在片段表里即视为删除。
- 结构校验（整数、左闭右开、非负起点、节目长度不超过
  `MAX_PROGRAM_SAMPLES`）在另存与合稿时执行；源区间是否超出原录音样本数在
  转正随既有发布的档案校验 + WAV 检查完成。

### 10.2 合稿（三方合并）

`POST /scripts/merge`：`{left_version, right_version, merge_base, choices, request_id?}`

- `merge_base` 必须是两版的**最近共同底稿**：是共同祖先，且不存在比它更新的
  共同后代（DAG 有多个 LCA 时必须落在 LCA 集合内），否则 409。
- 单边增、删、改直接纳入；同一旧片段两边的**不同字段**改动同时纳入。
- 两边给**同一字段不同新值**，或一边删除另一边修改时，返回 `409` 与完整
  `conflicts` 清单（指出 `seg_id`、字段/删除侧、两边的值），**不产生合稿版**；
  编辑在 `choices` 里给 `seg_id -> "left"/"right"` 选边后重发即可合。
- 冲突未解决、坐标不合法或结果超长度上限时都不落版；成功时合稿版保留
  `parents=[left,right]` 与 `merge_base` 来历。带 `request_id` 的合稿幂等，
  同号重放返回原合稿版（`already_merged`）。

### 10.3 审听意见与来历传播

审听员对某版节目长度内的样本区间签署意见，可按编号撤回；签审**只针对剪辑编排**，
不看混音结果、不读存储柜。一条意见在目标版有效，当且仅当：

> 从签署版到目标版存在一条来历路径，且沿途每版在该位置都保留相同的
> 「片段编号、馆藏编号、源样本位置」组合。

- 挪节目位置：意见跟随片段，只在源样本位置仍落在签署区间的部分有效；
- 换来源（源区间变）或添一层叠音：相应位置组合改变，意见在该位置失效，
  即使混音结果相同也算改动；
- 合稿可从不同父稿继承不同区间，但平行稿（非祖先）的意见永远借不进来；
- 允许给已有后代的旧稿补签，意见随后自然流向后代；
- 静音处（无片段覆盖）也是节目轴的一部分，必须被意见覆盖才算审完。

实现上按拓扑序逐版计算「子版相对父版编排稳定的区间」，切分点只来自片段边界：
**判定工作量与静音样本数无关，多次分支合回也不需要枚举来历路径**。
`GET /scripts/{id}/review-status` 只查 SQLite 坐标，返回有效意见编号及其区间、
待审空档 `gaps` 与 `fully_covered`，全程不读柜、不混音。

### 10.4 转正（办理单制）

`POST /promotions`：`{request_id, draft_version}`

- 只有目标稿**从开头到结尾（含静音处）都被有效意见覆盖**，且满足既有发布条件
  （权利人名单、许可快照、档案校验、WAV 格式、长度上限、未被除藏）才切换公开节目。
- 成功回执可查：原稿版本 `draft_version`、公开版号 `public_version`、转正当时
  采用的审听依据 `review_basis`（意见编号与有效区间的快照）。
- 之后撤回审听意见**不改变历史回执**，也不替代既有的许可撤回或永久除藏流程。
- 转正与意见撤回共用后端全局锁，以一个完整的办理先后串行；同一转正单号重送
  同一稿返回原结果，同号换稿 409；任何失败都不改变当前公开节目，也不留转正单。
- 既有 `POST /program/publish` 直接发布入口继续可用，与稿件/审听流程并存。
- 全部状态落 SQLite，重启后仍可继续编辑、审听或转正。

### 10.5 HTTP 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/scripts` | 另存稿件 `{based_on(首版null), segments, note?}`，返回新版与片段编号 |
| `GET`  | `/scripts` | 全部稿件版本（含来历、片段、节目长度） |
| `GET`  | `/scripts/{id}` | 单个稿件版本详情 |
| `POST` | `/scripts/merge` | 三方合稿；冲突返回 409 + `conflicts`，选边后重发 |
| `POST` | `/reviews` | 签署意见 `{version_id, start, end}`，返回 `review_id` |
| `POST` | `/reviews/revoke` | 按编号撤回（重复撤回 `already_revoked`） |
| `GET`  | `/reviews` | 意见列表（可按 `version_id` 过滤、`include_revoked=1` 含已撤回） |
| `GET`  | `/scripts/{id}/review-status` | 有效意见编号及区间、待审空档、是否全覆盖 |
| `GET`  | `/scripts/{id}/reviews` | 该版直接签署的意见 |
| `POST` | `/promotions` | 转正办理（幂等单号；成功 200，覆盖不足/换稿 409，发布条件不符 400） |
| `GET`  | `/promotions` | 转正回执列表（可按 `request_id` 过滤） |

### 10.6 curl 速查

```bash
# 首版稿件（片段不带 seg_id，后端分配全局编号）
curl -s -XPOST localhost:8080/scripts -H 'Content-Type: application/json' -d '{
  "based_on": null,
  "segments": [{"recording_id":"REC-1","source_start":0,"source_end":8000,"program_start":0}]}'

# 从 v1 另存：旧片段带 seg_id 改字段，新片段不带 seg_id
curl -s -XPOST localhost:8080/scripts -H 'Content-Type: application/json' -d '{
  "based_on": 1,
  "segments": [{"seg_id":1,"recording_id":"REC-1","source_start":0,
                "source_end":8000,"program_start":2000}]}'

# 合稿（冲突时先得 409 冲突清单，再带 choices 选边）
curl -s -XPOST localhost:8080/scripts/merge -H 'Content-Type: application/json' -d '{
  "left_version":2,"right_version":3,"merge_base":1,
  "choices":{"1":"left"},"request_id":"mrg-0001"}'

# 签署 / 查审听状态 / 撤回
curl -s -XPOST localhost:8080/reviews -H 'Content-Type: application/json' \
  -d '{"version_id":4,"start":0,"end":10000}'
curl -s localhost:8080/scripts/4/review-status
curl -s -XPOST localhost:8080/reviews/revoke -d '{"review_id":1}'

# 全轴覆盖后转正；同号重送得原回执，同号换稿 409
curl -s -XPOST localhost:8080/promotions -H 'Content-Type: application/json' \
  -d '{"request_id":"PROMO-0001","draft_version":4}'
curl -s 'localhost:8080/promotions?request_id=PROMO-0001'
```

一键走查：`./scripts/start_all.sh` 之后执行 `./scripts/curl_collaboration.sh`；
进程内剧情演示：`python3 demo_collaboration.py`。

一键走查：`./scripts/start_all.sh` 之后执行 `./scripts/curl_deaccession.sh`。
