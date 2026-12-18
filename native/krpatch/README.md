# krpatch — 鸣潮增量补丁的原生应用器（Linux / Windows x86_64）

替代仓库里 `hpatchz.exe + wine` 那条路径：同样的 `.krpdiff` 容器，同样的输出，但走原生二进制、多分组并发、无 wine 开销。Windows 上直接替换旧流程里的 `hpatchz.exe`（省掉旧文件复制与事后 md5 重读）。

## 为什么

原来的增量更新是把官方启动器里的 `hpatchz.exe` 丢进 wine 执行：单进程、单线程，实测一个 CPU 核都吃不满 10%，一次大更新要串行啃几十个分组。差分本身其实不慢（单个几 GB 的分组在现代机器上也就几秒），慢的是“串行 + wine + 每步几次进程往返”。

`krpatch` 把这件事收进一个二进制：

- **差分核心不改写**：直接编译上游 HDiffPatch v4.8.0 的 `patch.c`（原封不动地 vendor 在 `c/hdiffpatch/`），zstd 解压走上游 `decompress_plugin_demo.h` 里的官方插件，所以差分语义与官方 exe 同源，不存在“重新实现一遍算法”的偏差风险。
- **Rust 只做外围**：容器头解析、虚拟 old/new 流、写文件 + 独立 md5 线程、分组线程池、进度与 JSON 结果。
- **分组级并发**：一次调用传入多个 `.krpdiff`，二进制内部起线程池，每个分组一条独立流水线（每组每线程持有自己的 zstd 插件实例）。
- **openat + 相对路径**：路径转换（容器里的 `\` 与大小写）和目录创建在 Rust 侧完成，不依赖 wine 的路径模拟。

## 构建

```bash
cd native/krpatch
cargo build --release      # 产物：target/release/krpatch（Windows 为 krpatch.exe）
```

需要 C 编译器和 `cc` crate；zstd 由 `zstd-sys` 从源码编成静态库（`c/zstd/zstd.h` 是配套的头文件，因为 `zstd-sys` 不导出 include 目录），所以最终二进制不依赖系统 libzstd（Linux 只依赖 libc/libgcc_s；Windows 为 MSVC 运行时）。

## 用法

```bash
# 应用一组补丁（推荐一次传全部，让线程池自己调度）
krpatch apply --old-root /path/to/旧版本 --out-root /path/to/输出 \
    --workers 8 patch/group_01.krpdiff patch/group_02.krpdiff ...

# 只看容器结构，不写任何文件
krpatch info patch/group_38.krpdiff

krpatch version
```

`apply` 选项：

| 选项 | 说明 |
| --- | --- |
| `--old-root DIR` | 旧版本根目录，容器里 `oldRefs` 的相对路径在这里解析。可以直接指向游戏目录，不必先把旧文件复制出来 |
| `--out-root DIR` | 输出根目录，按容器内相对路径写出（目录自动创建） |
| `--workers N` | 并发分组数，默认 `min(CPU 核数, 分组数)` |
| `--cache-mb N` | 每组交给 `patch_decompress_with_cache()` 的临时缓存 MiB，默认 8（实测 1–32MB 都在噪声内，≥64MB 反而更慢，不必调） |
| `--fsync` | 每个输出文件写完 fsync（默认关；断电即毁的场景再开） |
| `--no-verify` | 不计算输出 md5（大组从 ~3.1 s 降到 ~1.2 s，JSON 里 `md5` 为 `null`；调用方就拿不到自证依据）。写入字节数不符仍按错误报，不会静默放过 |
| `--expect FILE` | 期望值表，逐文件比对厂商真值（见下），不一致即判该分组失败 |
| `--json FILE` | 结果 JSON 写入文件，默认打到 stdout |
| `--quiet` | 不打印进度和分组合计 |

进度走 stderr（`45.3%  1.2 GiB / 2.6 GiB  530 MiB/s`），约每 0.5 s 刷新一次；结果 JSON 走 stdout，方便 Python 侧直接 `json.loads(stdout)`。管道被提前关闭（如 `| head`）时安静退出，不报 panic。

退出码：

| 码 | 含义 |
| --- | --- |
| 0 | 全部成功；给了 `--expect` 时全部对得上 |
| 1 | 有分组应用失败（旧文件缺失、磁盘写坏、差分损坏……看 `groups[].error`） |
| 2 | 参数或环境错误（补丁读不开、路径重复、`--expect` 文件有问题） |
| 3 | 应用本身成功，但输出与 `--expect` 不符（不该发生；发生了说明上游补丁或本工具出了问题） |

`--expect` 表是纯文本，每行 `相对路径<TAB>字节数<TAB>md5`，通常从官方 index.json 的落地清单直接生成：

```bash
python3 - <<'PY' > /tmp/expect.tsv
import json
d = json.load(open('index.json'))          # 官服启动器下发的清单
for g in d['groups'].values():
    for f in g['dstFiles']:
        print(f"{f['dest']}\t{f['size']}\t{f['md5']}")
PY
```

没出现在输出里的条目会被忽略（一个表可以覆盖多组补丁）；路径里的 `\` 会被当成 `/`。这是应用完成后**唯一能证明“和官方客户端逐字节一致”** 的依据，所以校验成本（约 1 GiB/s 的单流 md5）值得付；要快就 `--no-verify`，但别再同时给 `--expect`（没 md5 就没得比，会直接报错）。

反过来，有输出但期望值表里没条目时会记进该分组的 `expect_missing`——调用方可以据此自己补校验，而不用担心“看上去 ok、其实没被检查”。

结果 JSON：

```json
{
  "ok": true,
  "workers": 8,
  "cache_mb": 8,
  "verify": true,
  "expect_checked": true,
  "total_secs": 4.312,
  "groups": [
    {
      "group": "group_16",
      "patch": "/path/group_16.krpdiff",
      "ok": true,
      "status": "ok",
      "old_size": 97716450,
      "new_size": 105844690,
      "secs": 0.246,
      "mismatch": [],
      "expect_missing": [],
      "files": [
        {"path": "Client/Content/Paks/pakchunk42-WindowsNoEditor.pak",
         "size": 105844690, "md5": "37cb7a62c6b2548c43083d079454aaa5",
         "expected_size": 105844690,
         "expected_md5": "37cb7a62c6b2548c43083d079454aaa5",
         "matched": true}
      ]
    }
  ]
}
```

`ok` 全局字段在“有分组失败”或“有 mismatch”时都是 `false`；`status` 取 `ok` / `mismatch` / `failed`。没有给 `--expect` 时 `expect_checked` 为 `false`、每个文件的 `expected_*` 与 `matched` 为 `null`。

失败时该分组变成 `{"group": "group_16", "patch": "/path/...", "ok": false, "status": "failed", "error": "..."}`，其余分组照常完成——调用方可以按分组回退（比如用户目录里旧文件缺失、或者补丁没下完）。错误文本优先报**根因**：写盘失败会带具体路径与系统错误，而不是笼统的“校验失败”。

## 容器格式（`apply` 实际依赖的部分）

一个 `.krpdiff` = 两段：

1. **head data**（zstd 压缩的 JSON + 一段二进制附录）：`oldRefs[]` / `newRefs[]`（相对路径 + 字节数，拼接顺序有意义）、`oldDataSize` / `newDataSize`、`headChecksums`、hdiff 段起点与长度。
2. **hdiff 段**：`HDIFF13&zstd\0` 的压缩差分。`oldRefs` 与 `newRefs` 是“虚拟连续文件”——把它们按顺序首尾相接，hdiff 就作用在这两条虚拟流上；应用完成后按 `newRefSizes` 切回一个个真实文件。

所以 `krpatch` 里没有“逐文件 patch”的概念，只有两条虚拟流 + 一次 `patch_decompress_with_cache()`。切分和 md5 都在写的时候顺手做，不再读回来。

## 已验证

样本是从官服 index 借来的 3.7.1 → 3.8.0 真实分组（旧版本文件本机已不可得，用朋友提供的同版本文件）。输出与官方索引里的 md5 逐字节一致：

| 分组 | 输入 → 输出 | 差分段 | 输出 md5 |
| --- | --- | --- | --- |
| `group_16` | 97,716,450 → 105,844,690 | 40 MB | `37cb7a62c6b2548c43083d079454aaa5` ✓ |
| `group_38` | 2,351,195,631 + 144,036 → 2,513,149,583 + 153,920 | 520 MB | `3f2dc3c20392c6b4991fb0b972f24e96` / `dcbdcb1389813e972a426a0c54f4d02e` ✓ |
| `group_25` | 108 refs（715 MiB）→ 109 个文件（730 MiB） | 52 MB | 旧文件 CDN 已 404，用同尺寸稀疏文件跑通：109 个输出全写出、尺寸全对；因输入是空洞文件，md5 不可比 |

另外验证过的失败路径：旧文件缺失、补丁被截断、hdiff 段长度与头部不符、输出路径重复（并发写冲突）、输出盘写满（`ENOSPC` / `EFBIG`）——都会在写坏任何东西之前报错，且错误文本指向真实根因（例如 `应用差分失败：Disk quota exceeded (os error 122)（片段 3133 个，目标共 105844690 字节）`）。

`--expect` 本身的四个行为也验过：厂商 md5 全对 → 退出码 0；篡改一条期望 md5 → 退出码 3、`status: mismatch`、`mismatch` 里点名该文件；反斜杠路径的清单 → 仍能匹配；`--expect` 与 `--no-verify` 同用 → 退出码 2 并拒绝执行。`expect_missing` 也验过：只给一条期望值时，另一条输出被单独列进 `expect_missing`，分组仍判 `ok`（说明“没被检查”与“检查通过”是两件事）。

B 服 3.7.1 → 3.8.0 整包（hd 36 个分组 / 98 个旧文件 / 104 个输出 / 45.8 GB）跑通：全部分组成功，104 个输出逐个与官方 index 的 md5 一致，废弃补丁按 `deleteFiles` 清理，端到端 104.6 s（含迁移与版本登记），输出吞吐 0.44 GB/s。另外单独抽了 1 个 19.6 GB 单文件分组（34.5 s）和 1 个 50 → 56 文件的分组（1.0 s）。

## 性能

`group_38`（2.5 GB 输出，单分组）：

| | wall | user | sys | 备注 |
| --- | --- | --- | --- | --- |
| `krpatch`（默认，含 md5） | **3.1 s** | 3.30 s | 0.90 s | 差分与 md5 在两条线程上重叠 |
| `krpatch --no-verify` | **1.2 s** | 0.28 s | 0.80 s | 不校验 |
| 官方 `hpatchz.exe` 走 wine | 4.86 s | 1.87 s | 0.84 s | exe 自报内部 4.43 s |
| 上游原生 `hpatchz` v4.8.0 | 3.9 s | — | — | 不校验 md5 |
| 旧流程整体（wine 应用 + Python 事后 md5） | 7.9 s | — | — | 4.86 + 3.06 |

把这 4.6 s 拆开看，瓶颈根本不在差分：

| | 耗时 |
| --- | --- |
| 差分本身（关掉 md5） | 1.18 s（2.1 GB/s） |
| MD5 校验 | +3.4 s（RustCrypto `md-5` 约 740 MB/s） |

所以现在的做法是：写线程只负责 pwrite，把写过的块交给一条独立的哈希线程（`krpatch-md5`，有界队列 32 块背压）；MD5 用 `md-5` 的 `asm`(AVX2) 实现（847 MB/s，需 x86/x86_64）。两者重叠后 wall = max(差分, md5) 而不是相加，留给差分的 1.2 s 被完全藏掉。MD5 单流不可跨核并行（不是 Merkle 树），单文件 1 GB/s 左右就是天花板，所以 `--no-verify` 是唯一能再往下压的开关。

`group_16`（106 MB 输出）：`krpatch` 0.14 s，wine + `hpatchz.exe` 1.07 s（exe 自报内部只花 0.11 s，剩下全是 wine 启动）。

**分组之间**的差别用 8 份 `group_16` 复制样本模拟（每组 106 MB，共 850 MB 输出）：

| | wall | 相对旧流程 |
| --- | --- | --- |
| 旧流程 8 组串行（copy2 + wine hpatchz + md5sum） | 2.82 s | 1.0x |
| `krpatch` 8 组串行 | 1.49 s | 1.9x |
| `krpatch` 8 组并发 | **0.23 s** | **12x** |

wine 启动方差极大：warm 时约 0.1 s，wineserver 被回收后实测单次 4.57 s（exe 内部只花 0.22 s）。另外旧流程在跑之前要把该组旧文件 `copy2` 到临时目录（本机 btrfs 走 reflink 几乎免费，ext4 上就是实打实的复制），跑完还要再读一遍盘算 md5。

wall 在高负载下仍可能明显超出 user（实测有 13 s 的轮次），那是 dirty page writeback 排队，不是计算慢。

## 与 `ww predownload --apply` 的配合

仓库里的 Python 侧（`src/ww_manager/incremental/engine.py`）优先用 krpatch 应用补丁，拿不到才回退 wine + `hpatchz.exe`。挑选顺序：`WW_APPLIER` 强制 → `WW_KRPATCH` 指定路径 → `PATH` 里的 `krpatch` → 缓存或本 Release 自动下载（校验 `.sha256`）→ 回退。

调用方式与这里的设计正好互补：

- **`--old-root` 直接指向游戏目录**。旧流程要把该组旧文件 `copy2` 到临时目录，45 GB 的包实测光是复制就 72.9 s；krpatch 只读原位置，这趟读写完全省掉。
- **`--expect` 由 index 的 `dstFiles` 现场生成**，`matched: true` 的输出在 Python 侧直接标记为已校验，迁移阶段不再重读一遍算 md5（又省一次 45 GB 读）。
- **一次只传一个分组（`--workers 1`）**：并发由 Python 的线程池负责（默认 4），krpatch 线程池留给「一次调用多组」的场景。
- 不给 `--quiet`：Python 侧读 stderr 里的百分比刷新子任务状态；只有 `mismatch` / 缺失的文件才会整文件回退下载，不再整组回退。
- `WW_KRPATCH_TIMEOUT`（秒）可覆盖超时：默认按输出字节数算，下限 600 s，约按 20 MiB/s 估。

## 变更记录

- **0.2.2**：支持 Windows x86_64（位置读写改 `seek_read`/`seek_write`）；CI 同时构建 `krpatch-linux-x86_64` 与 `krpatch-windows-x86_64.exe`。
- **0.2.1**：修正 `finish()` 按迭代器顺序取 md5 哈希（某文件越序写后改按位置重读时，**后续文件的 md5 会串位**，导致误判不符）；`info` 遇 `| head` 的 EPIPE 不再 panic；进度线程改为 25 ms 分片睡眠（原先固定 500 ms 不可中断，每次非 `--quiet` 调用白等半秒）；失败分组的结果对象补上 `group` / `patch`；空长度 ref 不再让虚拟流的二分查找随机命中空段；`--no-verify` 下写入字节数不符改为硬错误；hdiff 段起点计入 `DiffOffsetAfterDirData` / `ExtraOffset`（生产容器恒为 0，但不再假设）；新增每分组 `expect_missing`。
- **0.2.0**：新增 `--expect` 真值校验，写盘错误改为报根因。
- **0.1.0**：首个可用版本（原生应用器 + 分组并发 + md5 与写盘重叠）。

## 限制

- 只支持 `zstd` 压缩的 `HDIFF13` 压缩差分（这是鸣潮启动器实际用的形态）。`info` 会先报出容器声明的类型，不支持的直接拒绝，不会瞎解。
- 只读 `.krpdiff` 这种两段式容器；上游 hpatchz 支持的 PKG / SF20 / 未压缩差分等形态没有实现。
- 不做“已应用则跳过”的判断，也不做下载：那是调用方（Python 侧）的事。
- 输出路径相对 `--out-root`，不会跟着旧文件去猜挂载点。

## 目录

```
native/krpatch/
├── build.rs                  # cc: 编译 patch.c + kr_shim.c
├── c/
│   ├── hdiffpatch/           # 上游 HDiffPatch v4.8.0 应用侧源码（未改动）
│   ├── zstd/                 # zstd 1.5.7 头文件（与 zstd-sys 同版本）
│   └── kr_shim.c             # 与 Rust 之间的薄胶水：插件模板、版本号、结构体断言
└── src/
    ├── main.rs               # CLI、线程池、进度、JSON
    ├── head.rs               # 容器头解析、refs 表、hdiff 段定位
    ├── streams.rs            # hpatch_TStreamInput/Output 的 Rust 实现、分段读写、md5 线程
    ├── apply.rs              # 单分组应用流程与前置校验
    └── ffi.rs                # 与 C 侧的类型映射和 extern 声明
```
