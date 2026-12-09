# FW 归档处理服务（薄库打包 + DWARF 拆分/还原）

本服务在原有 GNU ar **薄库打包**能力之上，新增一组面向外部联调的 **DWARF
拆分/还原 API**。固件要交给外部联调时，含源码路径的 DWARF 调试信息必须留在内部；
出故障后，研发再用外部回传的发行库配合内部补充档，逐字节找回原始库。

## 0. DWARF 拆分/还原（本次新增）

### 0.1 输入契约

待拆文件是构建目录内的**普通 GNU `ar` 胖库**（魔数 `!<arch>\n`，成员内联）：

- 使用 **32 位符号索引**（`/`，不接受 `/SYM64/`）；
- 普通成员限 **x86-64 ELF64 小端可重定位对象**（`EM_X86_64`、`ET_REL`）；
- DWARF **未压缩**（出现 `SHF_COMPRESSED` 或 `.zdebug*` 节即明确拒绝）；
- 每个节的 `[sh_offset, sh_offset+sh_size)` 都必须落在成员镜像内——**调试节越过
  成员边界**会带成员名与节号报错。

### 0.2 拆分 `POST /api/v1/dwarf/split`（别名 `/dwarf/split`）

请求体 `{"archive": "lib/libfw_dwarf.a", "output_name": "libfw_release.a"}`，
路径相对 `BUILD_ROOT` 或位于其下，沿用同一套路径禁闭。

成功 `200` 返回一个 POSIX ustar 包（`application/x-tar`），内含：

- `<name>.a`：**无 DWARF 的普通发行库**。保留**全部成员及原顺序**，包括同名成员；
  重新生成 `/` 符号索引与 `//` 长名表，可直接 `gcc 入口.o 发行库.a` 重链；
- `<name>.supplement.tar`：**内部补充档**。只保存**本来就带 DWARF 的成员**的原始
  未剥离字节，外加原库的特殊记录（`/`、`//`）与原 60 字节成员头；**本来就没有
  DWARF 的对象不会被重复保存**；
- `manifest.json`：逐成员的原始/剥离 SHA-256、大小、是否含调试节、补充档载荷名，
  以及发行库与原库整体哈希。

剥离在节级完成：删除所有 `.debug*`/`.zdebug*` 节及其 `.rela.debug*` 重定位节，
重建节头字符串表、重映射 `sh_link/sh_info`、重写 `.symtab` 节号并同步重写存活
重定位节里的符号索引；代码、数据、面向代码的重定位与全局符号集逐字节不变，因此
**用同一入口重链，符号取用与程序输出和原库一致**。

### 0.3 还原 `POST /api/v1/dwarf/restore`（别名 `/dwarf/restore`）

`multipart/form-data` 上传两个文件字段 `release`（发行库）与 `supplement`
（补充档），可选 `output_name`。两件都按不可信数据做结构与哈希校验：

- 回传发行库的字节必须与拆分所得**完全一致**（SHA-256 比对）；
- 每个补充档载荷、特殊记录、成员头都校验 SHA-256；带调试节的成员会被重新剥离一次，
  确认能复现发行库中的对应成员；
- 校验通过后用**原成员头 + 原特殊记录**重组，返回的 `.a` 与原库**逐字节相同**。

### 0.4 故障处理（本次不给下载，下一组合法输入照常处理）

| 触发条件 | 错误码 | 定位信息 |
|---|---|---|
| 归档截断（成员头/数据声明越界） | `archive_truncated` | 归档偏移、所需/可用字节 |
| 调试节越过成员边界 | `object_invalid` | 成员名、节号、节区间、成员大小 |
| 补充档不是合法 tar / 截断 / 清单损坏 | `supplement_corrupt` | 补充档文件名、tar 条目 |
| 补充档载荷或成员头哈希不符 | `supplement_corrupt` | 成员名、实际/期望哈希 |
| 发行库与补充档不匹配（含错配两件、成员被改） | `supplement_mismatch` | 两个文件名、实际/期望哈希 |
| 薄库/64 位索引/非 x86-64/压缩 DWARF | `archive_format_error`/`object_invalid`/`dwarf_format_error` | 归档或成员 |

任何失败都返回结构化 4xx JSON、不产生归档体；服务无状态，随后的合法请求照常成功。

### 0.5 命令行

```bash
PYTHONPATH=service python3 -m app.cli split \
  --build-root samples/build --archive lib/libfw_dwarf.a \
  --release work/release.a --supplement work/supplement.tar
PYTHONPATH=service python3 -m app.cli restore \
  --build-root samples/build --release work/release.a \
  --supplement work/supplement.tar --out work/restored.a
```

---

## 1. 薄库打包服务（既有能力）

固件联调离开 CI 构建目录后重跑已通过链接时，GNU ar **薄库**（thin archive，魔数
`!<thin>\n`）里只保存成员头和外部对象路径，真正的 `.o` 仍留在构建机上。本服务用
FastAPI 提供一个打包接口：

- 请求指定**本地构建目录内**的入口 `.o` 和一个 GNU ar 薄库；
- 分析原链接的符号取用闭包，**只收录原链接实际取用的成员**，输出一个**普通（胖）
  `.a`**；
- 成员顺序**沿用原薄库中的记录顺序**（未取用成员被过滤，其余相对顺序不变）；
- 不同路径下的**同名对象**（如 `obj/d1/util.o` 与 `obj/d2/util.o`）两条记录都保留，
  内容各自入库；
- 把原构建目录整体移走后，用“同一入口对象（新位置）+ 新库”重新链接，样例程序
  输出与原链接**逐字节一致**；
- 遇到**坏魔数、成员记录截断、链接所需对象缺失**等情况，返回带**出错偏移或路径**的
  结构化错误，本次不产出库；服务无状态，随后的正常请求照常成功；
- 用 **Docker Compose** 启动，镜像内带完整 GNU 工具链（gcc / ar / nm / readelf / ld），
  并附带**间接引用、同名对象、截断薄库**等可一键复跑的样例与端到端校验脚本。

---

## 1. 目录结构

```
/workspace
├── Dockerfile                     # debian:bookworm-slim + gcc/binutils + Python 依赖
├── docker-compose.yml             # api 服务 + profile=verify 的一次性样例验证器
├── requirements.txt               # 与本机实测一致的固定版本依赖闭包
├── .dockerignore / .gitignore
├── scripts/
│   ├── verify_host.sh             # 本机起 uvicorn 并跑全套样例（本次实跑用它）
│   └── verify_compose.sh          # docker compose 构建/启动 + 容器内跑验证器
├── service/
│   └── app/
│       ├── main.py                # FastAPI 路由、请求模型、错误处理、/healthz
│       ├── packager.py            # 路径 confinement、符号闭包、编排、manifest
│       ├── splitter.py            # DWARF 拆分/还原编排、补充档 tar 读写与校验
│       ├── dwarf.py               # 严格 x86-64 ELF64 解析 + 节级 DWARF 剥离/重组
│       ├── arfmt.py               # GNU ar 薄/胖库解析器 + .a 写入器 + 精确重组
│       ├── elfread.py             # 纯 stdlib 的 ELF 重定位对象/符号表解析
│       ├── errors.py              # 结构化错误类型与错误码
│       └── cli.py                 # 同一核心的命令行入口（package/split/restore）
├── service/tests/test_core.py     # 薄库打包 8 个 unittest
├── service/tests/test_dwarf_split.py  # DWARF 拆分/还原 23 个 unittest（含负例）
└── samples/
    ├── src/                       # 样例 C 源码（间接链、同名 util、负例入口）
    ├── tools/make_negative_fixtures.py  # 字节级构造坏魔数/截断/非 ELF 负例
    ├── tools/make_dwarf_fixtures.py     # 构造胖库截断/32 位成员/压缩 DWARF 负例
    ├── make_samples.sh            # 编译 + ar 建库 + 原始链接 + 捕获期望输出
    ├── verify_e2e.py              # 对活的 HTTP 服务跑 103 项端到端检查
    ├── expected/                  # 原始链接的标准输出（fw/indirect/...）
    ├── build/                     # 由脚本生成的构建树（gitignore，已在工作区生成）
    └── work/                      # 验证产物、报告、日志（gitignore）
```

## 2. 用 Docker Compose 启动（交付路径）

```bash
# 构建并后台启动 API（容器内即有 GNU 工具链）
docker compose up --build -d api

# 健康检查 / 查看接口文档
curl -s http://localhost:8000/healthz | python3 -m json.tool
# 浏览器打开 http://localhost:8000/docs

# 在容器网络内运行全套样例：重建样例 -> 调 API -> 移走构建目录 -> 重链比对 -> 负例
docker compose --profile verify run --rm verifier
# 或者一条命令完成上面两步：
bash scripts/verify_compose.sh
```

Compose 布局：

- `api`：构建根目录 `/app`（代码在 `/app/app`），`BUILD_ROOT=/samples/build`，
  把宿主 `./samples` **只读**挂载到 `/samples`，端口 `${API_PORT:-8000}:8000`，
  带 `/healthz` 健康检查；
- `verifier`：同一镜像，`depends_on: api(service_healthy)`，把 `./samples` 读写挂载到
  `/samples`（验证器需要重建样例、重命名 `build/` 目录、写 `work/`），在容器内通过
  `http://api:8000` 访问服务，执行 `samples/verify_e2e.py`。它属于 `verify` profile，
  普通 `docker compose up` 不会启动它，避免与手工调用竞争同一份样例树。

若要接入你自己的构建树：把构建目录挂载到容器内某路径，并设置
`BUILD_ROOT=<该路径>`；请求中的 `entry` / `thin_archive` 用相对于该根的路径（或根内
绝对路径）即可。

## 3. 本机直接运行（本次开发与实测环境）

需要 Python 3.10+ 与 GNU 工具链（`gcc`、`ar`、`nm`，Debian 12 上即 gcc 12.2 /
binutils 2.40，与 Docker 镜像基线一致）。

```bash
python3 -m pip install --user -r requirements.txt   # 或放进 venv
bash samples/make_samples.sh                         # 生成 samples/build 与 expected/

# 终端 A：启动服务
BUILD_ROOT=$PWD/samples/build \
PYTHONPATH=$PWD/service \
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 终端 B：跑全套 77 项检查（会再次重建样例）
python3 samples/verify_e2e.py --base-url http://127.0.0.1:8000

# 一键脚本（自动启停 uvicorn）：
bash scripts/verify_host.sh
```

不经过 HTTP 也可以直接用同一核心：

```bash
PYTHONPATH=service python3 -m app.cli \
  --build-root samples/build \
  --entry main.o \
  --thin lib/libfw_thin.a \
  --out samples/work/packed.a \
  --manifest samples/work/packed.manifest.json
```

## 4. HTTP 接口契约

### `POST /api/v1/package`（兼容别名 `POST /package`）

请求体：

```json
{
  "entry": "main.o",
  "thin_archive": "lib/libfw_thin.a",
  "output_name": "packed.a"
}
```

- `entry`：入口 `.o`，相对 `BUILD_ROOT` 或位于其下的绝对路径；必须是文件且后缀 `.o`；
- `thin_archive`：GNU ar 薄库（本实现同时接受普通胖库输入并按同样规则子集化）；
- `output_name`：可选，仅用于 `Content-Disposition` 文件名，会做消毒。

路径安全：拒绝 NUL；所有路径经 `Path.resolve()` 后必须仍在 `BUILD_ROOT` 内，
`../../etc/passwd` 之类越界返回 `path_outside_build_root`。

**成功响应 `200`**：

- `Content-Type: application/x-gnu-ar`；
- 响应体即普通 GNU ar 胖库字节（魔数 `!<arch>\n`，内含重新生成的 `/` 符号索引与
  `//` 长名表），可直接 `gcc entry.o packed.a -o prog`；
- 响应头：
  - `X-Pack-Member-Count`：收录成员数；
  - `X-Pack-Archive-Sha256`：返回库的 SHA-256；
  - `X-Pack-Manifest-B64`：完整清单 JSON 的 base64url 编码。

Manifest 关键字段：

```json
{
  "input_kind": "thin",
  "entry": {"path": ".../build/main.o", "undefined_symbols": ["fw_run", "printf", ...]},
  "output": {"format": "gnu-ar", "kind": "fat", "member_count": 6, "sha256": "..."},
  "members": [
    {"order": 0, "name": "../obj/d2/util.o",
     "source_path": ".../build/obj/d2/util.o",
     "build_relative_path": "obj/d2/util.o",
     "archive_offset": 372, "sha256": "...",
     "symbols": ["util_d2"], "pulled_by": ["util_d2"], "extraction_pass": 1}
  ],
  "excluded": [{"name": "../obj/extra/unused.o", "reason": "..."}],
  "closure": {"extraction_order": ["..."], "output_order": ["..."]}
}
```

### `POST /api/v1/analyze`（别名 `/analyze`）

与 `/package` 同样的请求，但只返回上述 manifest JSON，不落库、不返回二进制。

### `POST /api/v1/dwarf/split`（别名 `/dwarf/split`）

请求体：

```json
{ "archive": "lib/libfw_dwarf.a", "output_name": "libfw_release.a" }
```

- `archive`：构建根内的**普通胖库**（32 位索引、x86-64 可重定位成员、DWARF 未压缩）；
- 成功 `200`，`Content-Type: application/x-tar`，响应体是 ustar 包，含
  `libfw_release.a`（无 DWARF 发行库）、`libfw_release.supplement.tar`（内部补充档）、
  `manifest.json`；
- 响应头：`X-Split-Member-Count`、`X-Split-Debug-Member-Count`、
  `X-Split-Release-Sha256`、`X-Split-Supplement-Sha256`；
- 失败为结构化 4xx，无 tar 响应体、无 `X-Split-*` 头。

### `POST /api/v1/dwarf/restore`（别名 `/dwarf/restore`）

`multipart/form-data`：文件字段 `release`（发行库 `.a`）、`supplement`（补充档
`.tar`），文本字段 `output_name`（可选）。两件均按不可信数据校验。

- 成功 `200`，`Content-Type: application/x-gnu-ar`，响应体即**与原库逐字节相同**的
  `.a`；响应头 `X-Restore-Member-Count`、`X-Restore-Sha256`（原库哈希）；
- 补充档损坏 → `supplement_corrupt`；两件不匹配或发行库被改 →
  `supplement_mismatch`，错误位置同时给出两个文件名。

### `GET /healthz`（别名 `/health`）

返回 `status`、`build_root`、`build_root_exists` 以及 `ar/gcc/nm/readelf` 路径与版本。

### 错误格式

所有预期失败返回 `4xx` 与统一信封，**响应体不是归档**，并尽量给出位置/路径：

```json
{
  "error": {
    "code": "archive_truncated",
    "message": "member record header truncated at archive offset 68 ... need 60 ... only 30 remain",
    "location": {"type": "archive_offset", "offset": 68, "needed_bytes": 60,
                 "available_bytes": 30, "record_stage": "header"},
    "details": {}
  }
}
```

| `code` | HTTP | 触发条件 | `location` 关键信息 |
|---|---|---|---|
| `bad_request` | 400 | 请求体/字段非法、入口不存在或后缀不对、`BUILD_ROOT` 缺失 | `path` |
| `path_outside_build_root` | 422 | 请求路径或薄库成员解析后逃出构建根 | `path` / `requested` / `archive_offset` |
| `archive_bad_magic` | 422 | 归档前 8 字节既非 `!<arch>\n` 也非 `!<thin>\n`（含文件过短） | `offset=0`、`actual_magic_hex` |
| `archive_truncated` | 422 | 60 字节成员头读不全、头/表/成员数据声明长度超出文件 | `offset`、`needed/available`、`record_stage` |
| `archive_bad_member_record` | 422 | 头结束符不是 `` `\n ``、数值字段不可解析、`/offset` 长名引用越界 | 头内偏移、`actual_*` |
| `archive_format_error` | 422 | 符号表/长名表结构非法、输出超出 32 位索引范围 | `offset` / `field` |
| `object_invalid` | 422 | 成员/入口不是合法 ELF 或 `e_type != ET_REL`，或非 x86-64/ELF64、节越过成员边界（含把文本/归档当对象） | 成员 `path`、`offset`、`section_index`、`actual_magic_hex` |
| `required_object_missing` | 422 | 闭包选中的薄库成员其 backing `.o` 不存在 | `path`（缺失对象路径）、`archive_offset`、`member_name`、`required_symbols` |
| `dwarf_format_error` | 422 | 成员使用压缩 DWARF（`SHF_COMPRESSED`/`.zdebug`），或剥离时遇到无法安全重写的符号/重定位 | 成员 `path`、`section_index`、`symbol_index` |
| `supplement_corrupt` | 422 | 补充档不是合法 tar、清单/载荷缺失或哈希不符、成员头损坏 | 补充档 `path`、`tar_entry`、成员名、实际/期望哈希 |
| `supplement_mismatch` | 422 | 回传发行库与补充档不匹配（错配两件、发行库字节或成员被改、重组哈希不符） | `type=mismatch`、两个文件名、实际/期望哈希 |

服务端只做纯函数式分析、不写临时文件、不保存请求状态；异常被统一处理器转成上述
JSON，因此一次失败不会影响下一次请求（验证器在整批负例后专门做了恢复请求）。

## 5. 实现要点

### 5.1 薄库记录级解析（`service/app/arfmt.py`）

- 严格按 GNU ar 布局走查：8 字节魔数 → 每条记录 60 字节头（`name[16]
  mtime[12] uid[6] gid[6] mode[8] size[10] fmag[2]`，ASCII 左对齐空格填充，末两字节
  必须是 `` `\n ``）；
- 名字三种形态都支持：内联 GNU 短名 `foo.o/`、特殊成员 `/`（符号索引）与 `//`
  （长名表）、以及长名引用 `/<偏移>`（偏移指向 `//` 载荷中 `name/\n` 条目的起点）；
- **thin 普通成员只有 60 字节头**，`size` 是外部文件大小，后面不跟数据也不做对齐；
  `/`、`//` 等特殊成员的数据仍内联；fat 成员数据按 `size` 读取并跳过奇数字节填充；
- 任何短读/坏标记都在报错里给出**记录起始偏移、头内字段偏移、已有/需要字节数**；
- 解析 GNU 32 位 `/` 符号索引（大端计数、大端成员头偏移数组、NUL 符号名），建立
  “成员头偏移 → 该记录提供的符号名”映射，使**文件已缺失的成员**也能参与链接判断；
- 写入器生成标准胖库：胖魔数 + 自算 `/` 索引（每个符号的偏移指向其成员头）+ `//`
  长名表 + 逐条成员头与内容（奇数补 `\n`）。成员名按原记录原样写回（GNU ar 对薄库
  成员本来就采用 `/offset` 引用，输出同样合法），因此同名不同路径的两条记录天然可区分。

### 5.2 ELF 对象与符号（`service/app/elfread.py`）

纯标准库解析 ELF32/ELF64、小端/大端：校验 `\x7fELF` 与 `e_type == ET_REL`
（普通 C 可重定位对象；`gcc -fPIC -c` 产出的仍是 `ET_REL`，可正常收录）；遍历
`SHT_SYMTAB` 与其关联字符串表，取出 `STB_GLOBAL/STB_WEAK` 且已定义（含
`SHN_COMMON`  tentative）的符号作为“提供集”，以及 `SHN_UNDEF` 的全局符号作为“需求集”。
解析与机器架构无关（x86/ARM/RISC-V 的 `.o` 都能读符号）；另检测 `.llvmbc` 段以便
识别 LLVM 位码对象。非 ELF、共享对象/可执行文件/嵌套归档等都会以成员路径报错。

### 5.3 链接闭包与顺序（`service/app/packager.py`）

复刻静态归档在单次链接中的取用结果：

1. 以入口对象的未定义全局符号为初始需求集；
2. 每轮**按库内记录顺序**扫描尚未选中的成员；其提供集与当前需求集相交即选中，
   并把该成员的未定义符号并入需求；
3. 迭代到不动点——间接引用链、以及“被依赖成员在库中排在前面/后面”的反向引用都能
   覆盖（实测 `main → top(末位) → mid → leaf(首位)` 的乱序链被完整取齐）；
4. 输出时把选中成员**按其在原库中的记录顺序**排列（manifest 另给 `extraction_order`
   供与 `ld --trace` 对照）；
5. 缺失成员若被闭包选中 → `required_object_missing` 并给出解析后的对象路径；
   未被需要的缺失记录不影响打包；现存成员一律先做 ELF 合法性校验（“成员限普通 C
   对象”）。

路径解析照顾 GNU ar 的实际编码规则：`ar rcT lib/t.a obj/x.o`（在构建根执行、归档
在子目录）会把成员名**按归档目录重基**为 `../obj/x.o`（已用受控实验确认；归档参数为
绝对路径时相对成员名则原样保存）。因此成员路径依次尝试
`归档目录/<记录名>`（GNU 薄库规范编码）与 `BUILD_ROOT/<记录名>`（其他工具/手工构造
的回退），绝对名直接使用；最终路径必须仍在 `BUILD_ROOT` 内。

## 6. 附带样例（`samples/`）

`bash samples/make_samples.sh` 会用本机 `gcc/ar` 从零生成全部样例（脚本可重复执行，
先清空 `samples/build` 与 `samples/expected`）。

| 样例 | 入口 | 薄库与记录顺序（⇒ 实际收录） | 原始程序输出 |
|---|---|---|---|
| 间接引用 | `main_indirect.o` | `lib/lib_indirect_thin.a`：`chain/top`、`extra/unused`、`chain/leaf`、`chain/mid` ⇒ 收录 `top→mid→leaf` 链 3 个，丢弃 `unused` | `INDIRECT result=111` |
| 同名对象 | `main_samename.o` | `lib/lib_samename_thin.a`：`obj/d2/util.o`、`obj/d1/util.o`（两个文件 basename 都是 `util.o`，分别定义 `util_d2=2000`、`util_d1=1000`）⇒ 两条都收 | `SAMENAME result=1000 2000` |
| 综合旗舰（移动目录验证） | `main.o` | `lib/libfw_thin.a` 共 7 条记录，交错放置同名对、三级链、枢纽 `fw_indirect` 与一个位于中间的未用成员 ⇒ 收录 6 个、按原序输出 | `FW_DEMO result=3111` |
| 坏魔数（负例） | `main.o` | `lib/bad_magic.a`（首 8 字节 `BADMAGIC`） | API `archive_bad_magic @offset 0` |
| 截断薄库（负例） | `main.o` | `lib/truncated_thin.a`（第二条 60 字节头只写了 30 字节）；验证器还对真库每个记录头生成 36 个切点 | `archive_truncated` 带偏移 |
| 所需对象缺失（负例） | `main_missing.o` | `lib/libmissing_thin.a` 由真实 `obj/ghost/ghost.o` 建库后**删除该对象**，库内 `/` 索引仍有 `ghost_fn` | `required_object_missing`，路径含 `obj/ghost/ghost.o` |
| 成员坏魔数（负例） | `main.o` | `lib/libbadobj_thin.a` 指向内容为纯文本的 `obj/bad/bad.o` | `object_invalid`，路径含 `obj/bad/bad.o` |
| DWARF 胖库（拆分/还原旗舰） | `main.o` | `lib/libfw_dwarf.a`：普通胖库 7 成员（含同名 `util.o` 两条、三级链、枢纽），其中 6 个 `-g` 编译、1 个 `unused_nodbg.o` 无 DWARF | 拆分后重链 `FW_DEMO result=3111`；还原与原库逐字节相同 |
| 胖库截断（负例） | — | `lib/truncated_dwarf.a` 在某成员数据中途截断；`lib/dwarf_cuts/` 另含 32 个系统切点 | `archive_truncated` 带偏移 |
| 32 位成员（负例） | — | `lib/libelf32.a` 第二个成员是 `-m32` 的 ELF32 对象 | `object_invalid`，定位到 `elf32_demo.o` |
| 压缩 DWARF（负例） | — | `lib/libcompressed_dwarf.a` 成员用 `-gz=zlib-gnu`（`.zdebug`） | `dwarf_format_error` |

端到端验证器 `samples/verify_e2e.py`（仅用标准库 + 系统 `gcc/ar/nm`）对**活的
HTTP 服务**执行：重建样例 → 三个薄库场景的请求/清单/逐成员 SHA-256/`ar t`/`nm -s`/
原地重链比对 → 用 `gcc -Wl,--trace` 的真实取用记录作为 ground truth 比对收录集合 →
把 `samples/build` 重命名为 `samples/build_moved_<pid>` 后，用移动后的 `main.o` 与
`work/packed_fw.a` 分别以直接路径和 `-L... -lpacked` 两种方式重链并比对输出 →
**DWARF 拆分（成员/顺序/同名、发行库零调试节、补充档不重复无调试对象、同入口重链
输出一致）→ multipart 还原逐字节相同 → 补充档损坏/截断/两件不匹配等负例与 32 个
切点 → 错误批后的恢复请求** → 薄库全部负例与 36 个切点；最后把目录名改回。报告写
`samples/work/e2e_report.json`，当前共 **103 项检查**。

## 7. 完工前实跑结果（本环境真实执行）

执行环境：Linux x86_64（Debian 12 基线），gcc 12.2.0、GNU ar/binutils 2.40、
Python 3.11.2；Web 栈固定为 FastAPI 0.115.6 / Starlette 0.41.3 / Pydantic 2.14.4 /
Uvicorn 0.34.0（与 `requirements.txt`、`Dockerfile` 一致）。

1. **单元测试**：`PYTHONPATH=service python3 -m unittest discover -s service/tests`
   → `Ran 31 tests ... OK`。其中既有薄库打包 8 项（最小薄库解析、坏魔数偏移、
   截断头偏移、坏结束符、写入器往返与重复 basename/符号索引、奇数填充、真实 gcc/ar
   集成与重符号去重）；新增 DWARF 拆分/还原 23 项，覆盖：ELF 魔数/类别/端序/节表
   越界校验、剥离后无任何 `.debug*`/`.rela.debug*` 且全局符号不变、无调试对象原样
   返回、剥离后重链输出一致、压缩 DWARF 拒绝、调试节越界定位、全成员保序含同名、
   补充档跳过无调试对象、**还原与原库逐字节相同**、发行库重链（含 `-l` 形式）输出
   一致、薄库/32 位成员/截断/补充档损坏与截断/两件错配/发行库被改等负例，以及错误
   批后恢复与全无调试库的往返。
2. **主机全量端到端**：`bash scripts/verify_host.sh`（脚本自行启动 uvicorn 并在退出时
   清理）→ **`E2E RESULT: ALL 103 CHECKS PASSED`**，退出码 0。关键结果：
   - 三个薄库好场景均 `200`、返回胖 ar 魔数；manifest 顺序等于“薄库原记录过滤未用项”
     的顺序；输出库中每个成员字节 SHA-256 与对应源 `.o` 完全一致；`ar t`、
     `nm -s` 正常；用新库原地重链的程序输出分别等于 `INDIRECT result=111`、
     `SAMENAME result=1000 2000`、`FW_DEMO result=3111`；
   - 旗舰场景与 `gcc -Wl,--trace` ground truth 完全吻合：6 个被取成员全部在 trace
     中、`obj/extra/unused.o` 未被取；
   - **移动证明**：`mv samples/build samples/build_moved_<pid>` 后旧路径不存在，
     `gcc build_moved_*/main.o samples/work/packed_fw.a -o ...` 与
     `gcc build_moved_*/main.o -L samples/work/libdir -lpacked ...` 两种链接均成功，
     运行输出均为 `FW_DEMO result=3111`；测试结束目录已恢复；
   - **DWARF 拆分**：7 成员全保留、原顺序、同名 `util.o` 两条俱在；发行库所有成员
     零调试节且 `nm -s` 可读；补充档仅含 6 个调试成员、跳过 `unused_nodbg.o`；用同一
     `main.o` 链接发行库输出 `FW_DEMO result=3111`，与原胖库链接逐字节相同；
   - **DWARF 还原**：multipart 上传两件，返回库与 `libfw_dwarf.a` **逐字节相同**，
     还原库重新带 DWARF 且仍可链接、输出一致；
   - 负例：坏魔数（`archive_bad_magic`，offset 0）、截断薄库（`archive_truncated`）、
     缺失 ghost（`required_object_missing`）、非 ELF 成员（`object_invalid`）、
     路径穿越（`path_outside_build_root`）、畸形 JSON、薄库/32 位成员/压缩 DWARF/
     胖库截断与 32 个 DWARF 切点、补充档损坏与截断（`supplement_corrupt`）、两件错配
     （`supplement_mismatch`，位置含两个文件名）全部被拒且带文件/成员/偏移；所有错误
     响应都没有归档体与哈希头；
   - 错误批次之后再次请求拆分与还原 → 均 `200` 且还原仍逐字节相同，服务全程无
     traceback。
3. **容器依赖闭包模拟**：用 `pip install --target /tmp/docker-sim -r requirements.txt`
   全新安装固定依赖（安装成功、版本与实测一致），以该闭包启动 uvicorn（应用代码仍
   取工作区 `service/app`，等价于镜像里“site-packages + `/app/app`”布局），再跑
   `verify_e2e.py --skip-build` → **`ALL 76 CHECKS PASSED`**（比 77 少的 1 项是
   `--skip-build` 跳过了 `make_samples.sh` 步骤本身）。
4. 证据文件：`samples/work_final_run.log`（77 项完整日志）、
   `samples/work/e2e_report.json`（结构化检查报告）、`samples/expected/*.out`
   （原始输出）、`samples/work/uvicorn.log`（服务访问日志）。

## 8. 未完成 / 限制（如实说明）

- **本沙箱内没有 Docker / Podman / containerd 二进制，也没有 `/var/run/docker.sock`**，
  因此无法在当前环境实际执行 `docker compose build/up` 与 `verify_compose.sh`。
  已做的替代验证：`docker-compose.yml` 通过 YAML 解析与结构检查；Dockerfile 所用
  基础镜像（debian:bookworm-slim）、gcc/binutils/Python 版本与本机实测环境一致；
  `requirements.txt` 的固定闭包（含 multipart 上传所需的 `python-multipart`）已全新
  安装并承载全套 103 项检查。在带 Docker 的环境中执行 `bash scripts/verify_compose.sh`
  即可得到容器内的一手结果；若构建或运行有差异，需要根据该脚本输出的日志再修。
- DWARF 拆分按契约**只接受 x86-64 ELF64 小端、未压缩 DWARF 的普通胖库**；32 位对象、
  大端、非 ET_REL、压缩 DWARF、薄库与 64 位索引都会被明确拒绝并指出成员，而不是猜测
  处理。未做 ARM/RISC-V 等交叉架构的剥离样例（剥离器本身按 ELF64 小端实现，跨架构
  需另行扩展与对拍）。
- 接口面向可信 CI/内网，**未加鉴权、限流与多租户隔离**；路径被单一 `BUILD_ROOT`
  约束，容器内也以只读挂载 API 的样例目录。还原接口的两个上传文件完全在内存中校验、
  不落盘、不执行任何外部程序。
- 写入器目前只生成 GNU 32 位符号表（成员头偏移需 `< 2^32`）；超大归档会得到明确的
  `archive_format_error` 而非静默错误（解析侧已能读取 `/SYM64/`）。样例规模远小于
  该上限。
- 闭包针对“一个入口对象 + 一个薄库”的经典静态归档语义；若原链接还包含本接口之外
  的归档、链接脚本、`--start-group/--end-group`、 whole-archive 或特殊链接选项，
  不在本次契约范围内（验证器用真实 `ld --trace` 对拍保证了样例图的一致性）。
- `samples/build/`、`samples/work/`、`samples/expected/` 为生成物，已写入
  `.gitignore`；工作区中保留了本次实跑产物以便检查，任何人都可用
  `bash samples/make_samples.sh` 重建。

## 9. 一键复现清单

```bash
# 方式 A：本机（已验证）
bash scripts/verify_host.sh
python3 -m unittest discover -s service/tests -v

# 方式 B：Docker Compose（在有 Docker 的环境）
bash scripts/verify_compose.sh

# 方式 C：手工单请求
bash samples/make_samples.sh
BUILD_ROOT=$PWD/samples/build PYTHONPATH=service \
  python3 -m uvicorn app.main:app --port 8000 &
curl -sS -X POST http://127.0.0.1:8000/api/v1/package \
  -H 'Content-Type: application/json' \
  -d '{"entry":"main.o","thin_archive":"lib/libfw_thin.a"}' \
  -D /tmp/headers.txt -o /tmp/packed.a
grep -i x-pack /tmp/headers.txt
gcc samples/build/main.o /tmp/packed.a -o /tmp/fw && /tmp/fw   # 期望 FW_DEMO result=3111

# 方式 D：手工 DWARF 拆分/还原
curl -sS -X POST http://127.0.0.1:8000/api/v1/dwarf/split \
  -H 'Content-Type: application/json' \
  -d '{"archive":"lib/libfw_dwarf.a","output_name":"libfw_release.a"}' -o /tmp/split.tar
mkdir -p /tmp/split && tar -xf /tmp/split.tar -C /tmp/split
gcc samples/build/main.o /tmp/split/libfw_release.a -o /tmp/fw_rel && /tmp/fw_rel
curl -sS -X POST http://127.0.0.1:8000/api/v1/dwarf/restore \
  -F "release=@/tmp/split/libfw_release.a" \
  -F "supplement=@/tmp/split/libfw_release.supplement.tar" \
  -o /tmp/restored.a
cmp /tmp/restored.a samples/build/lib/libfw_dwarf.a && echo "byte-identical restore"
```
