# 国际服与国服的快速切换：真实文件探测与字节区间差分

本文记录 2026-11-28 用 3.8.0 真实 CDN 清单和真实包体做的探测，以及已经接入 `ww checkout`
的快速切换方案。所有体积、数量和 md5 都来自实际下载的文件或实际 Range 请求，不是按文件数估算。

## 1. 三服清单：各服独立，但结构同构

从三服启动器 index 重新抓取并归一化后：

| 服务器 | common 文件数 / 体积 | HD 文件数 / 体积 |
|---|---:|---:|
| cn 官服 | 820 / 41.70 GiB | 104 / 45.75 GiB |
| bilibili | 891 / 43.62 GiB | 104 / 45.76 GiB |
| global 国际服 | 738 / 39.45 GiB | 104 / 42.64 GiB |

结论：

- **每服都有自己的 common 与画质清单**，不存在“B 服直接借用官服 common 清单”这回事。
- cn 与 bilibili 的 common 不是同一份：799 个同名文件 md5 相同，21 个同名文件 md5 不同，
  B 服另有 71 个 cn 没有的文件。HD / SD / UHD 的 104 个文件虽然内容 md5 相同，
  但它们同样各自属于对应服的清单；代码按各服自己的 index 解析，不再做“B 服借用官服清单”的特判。
- global 与国服（cn / bilibili）的 common 同名文件只有 245 个：85 个 md5 相同、160 个不同；
  global 另有 493 个国服没有的文件。HD / SD / UHD 的 104 个同名文件 md5 **全部不同**，
  但同名 HD pak 中有 103 个大小完全一致、只有 1 个大小不同。

因此代码里三处“B 服预下载时 common 需要拿 `channel_index` 交叉校验 / 延迟 / 降级”的假设
已经删除，B 服与官服、国际服走同一套 `common + 档位` 计划路径。
`DIFF_CACHE_SERVERS = ("cn", "bilibili")` 只决定 cn↔bili 切换时复用差异文件，
不是“共用清单”的声明。

## 2. 同名 pak 的字节差异：数据区相同，头部/索引/尾部不同

对本地 bilibili 文件和 global 同名 `.pak` 做逐字节比较：

- 104 个 HD pak 中 103 个大小完全相同，md5 全部不同。
- 同大小的 pak，**前缀数据区通常大段相同**，差异集中在 `.pak` 头部的索引偏移相关字段和尾部。
- 差异不是“整包重新打包”：把目标服的 `.pak` footer（最后 204 字节）里的 index 段替换到本地文件，
  再写回目标 footer，很多文件就直接得到目标 md5。

用真实 CDN Range 请求验证（`index` 段 + footer，不下载整包）：

| 档位 | 探测的本地同名 pak | 直接换 index/footer 成功 | 成功文件体积 | 失败文件体积 |
|---|---:|---:|---:|---:|
| HD（基础 pak 抽样） | 52 | 46 | 40.01 GiB | 2.63 GiB |
| common | 57 | 33 | 12.29 GiB | 25.84 GiB |

成功例子里包括 18.26 GiB 的 `pakchunk70-HD`、4.17 GiB 的 `pakchunk7-HD`、
3.95 GiB 的 `pakchunk6`。也就是说，**HD 档位几乎不需要下载数据区**。

对剩余同大小文件，再把“目标尾部 + 本地前缀”的 md5 与清单 md5 对比，二分/倍增尾部窗口：

- 407 MiB 的 `pakchunk8-HD`：目标尾部 158 MiB 内可对齐，补丁只有 180 KB。
- 906 MiB 的 `pakchunk107-HD`：补丁 3.7 KB。
- 1.5 GiB 的 `pakchunk37`（common）：补丁 311 KB。
- 1.16 GiB 的 `Option_Pack_LY_HD`：补丁 71 KB。

这些补丁都是“偏移 + 旧字节 + 新字节”的可逆区间，反向切换时直接反向写回。

## 3. 大小不同的 common pak：差异是真实的，但不是整包随机

common 里有 7 个大 pak 与国服大小不同（`pakchunk0/1/4/20/21/22/70`），合计约 15.3 GiB。
逐字节检查显示它们仍有很长的相同前缀（例如 `pakchunk1` 前 425 MB 相同），但中段不是简单插入/删除：

| 文件 | 源大小 | 目标大小 | 最长相同前缀 | 相同后缀 |
|---|---:|---:|---:|---:|
| pakchunk20 | 311,097,935 | 311,104,079 | 35.7 MB | 160 B |
| pakchunk1 | 611,850,703 | 611,553,743 | 425.0 MB | 160 B |
| pakchunk22 | 649,886,541 | 649,876,301 | 85.5 MB | 160 B |
| pakchunk4 | 1,015,152,063 | 1,015,150,015 | 273.1 MB | 160 B |

对其中三个文件做 FastCDC（平均 16 KiB 块）内容块匹配：

| 文件 | 目标块能在源文件中找到的比例 |
|---|---:|
| pakchunk20 | 97.6% |
| pakchunk1 | 99.8% |
| pakchunk22 | 96.5% |

这说明**预生成的 CDC/zstd 补丁可以把这 15.3 GiB 压到几百 MiB**。但纯在线算法做不到：
要知道目标文件的 CDC 块边界，必须先读到目标字节；CDN 不提供块哈希，读完整包就等于下载完整包。
所以在线版本对大小不同的文件保守地退回整文件下载；预生成补丁作为后续优化（见第 6 节）。

## 4. 已接入的算法

新增 `src/ww_manager/commands/checkout/delta.py`，只在切换涉及 `global` 时启用；
`cn ↔ bilibili` 继续走原有 `diff_cache`。流程：

```
对目标清单里的每个文件：
  1. 本地 md5 == 目标 md5 -> 跳过
  2. 本地文件是源服版本？
       - 目标服 diff_cache 里已有完整目标文件 -> 直接复用，零网络
  3. 大小相同且是 .pak：
       a. Range 取目标最后 204 字节，解析 footer 的 index_offset/index_size
       b. Range 取目标 index 段，拼到本地前缀后，校验目标 md5
       c. 成功 -> 保存 index 段与 footer 的字节区间补丁
       d. 失败 -> 从 64 KiB 开始倍增尾部窗口（上限 256 MiB），
          用“本地前缀 + 目标尾部”的 md5 判断是否对齐；
          成功 -> 保存尾部区间补丁；仍失败 -> 整文件下载
  4. 非 .pak：同样的尾部对齐，窗口上限 8 MiB
  5. 大小不同 / 找不到对齐点：整文件下载，并落 diff_cache 供反向复用
```

补丁格式（JSON，`schema=1`）：

```json
{
  "schema": 1,
  "size": 407261206,
  "src_md5": "...",
  "dst_md5": "...",
  "ranges": [{"o": 249000000, "s": "base64(源字节)", "d": "base64(目标字节)"}]
}
```

- 写入用同目录临时文件 + `os.replace`，写完校验目标 md5，失败不破坏原文件。
- `ranges` 同时保存源字节和目标字节，所以同一个补丁可正向、反向使用；不用为反向再生成一份。
- 补丁目录：`.ww_manager/diff_cache/delta/<src>-<dst>/<文件相对路径>.patch`。
- 完整文件缓存：`.ww_manager/diff_cache/<dst>/<文件相对路径>`，用于无法差分的大文件反向零下载恢复。
- 本地文件先 reflink/复制到临时文件再原地改，失败时原文件不动。

真实测试（不是 mock）：

| 文件 | 体积 | 方向 | 结果 | 补丁 |
|---|---:|---|---|---:|
| pakchunk37-HD | 236 KB | bili → global | md5 一致 | 7.1 KB |
| pakchunk107-HD | 906 MB | bili → global | md5 一致 | 3.7 KB |
| pakchunk8-HD | 407 MB | bili → global | md5 一致 | 180 KB |
| pakchunk70-HD | 18.26 GiB | bili → global | md5 一致 | 3.48 MB |
| pakchunk2 | 160 MB | bili → global | md5 一致 | 23 KB |
| ClearThirdParty.exe | 223 KB | bili → global | md5 一致 | 整文件回退 |
| AMD.json | 6 B | bili → global | md5 一致 | 跳过 |

正向 283 秒（主要耗在 158 MB 尾部探测和代理带宽），反向 7.8 秒，6 个文件全部 md5 正确。
另外单独验证了 18.26 GiB 的 `pakchunk70-HD`：325 秒、3.48 MB 补丁、目标 md5 一致，
说明最大的 HD 包也不需要下载数据区。
单元测试 `tests/test_checkout_delta.py` 覆盖正向、反向、大小变化回退、只删源服文件四种路径。

## 4.1 为什么 15.35 GiB 与 9.50 GiB 不能纯线上差分

把国际服完整包体下载完后，对这两类文件做本地逐字节统计（不是抽样）：

| 文件 | 体积 | 同偏移不同字节 | 首个差异 / 最后差异 | rdiff 补丁 |
|---|---:|---:|---:|---:|
| pakchunk0 | 6.71 GiB | 80.46% | 16 B / 7.21 GB | 14.43 MiB |
| pakchunk70 | 5.50 GiB | 94.97% | 253 MB / 5.91 GB | 13.22 MiB |
| pakchunk22 | 0.61 GiB | 81.03% | 85 MB / 650 MB | 20.49 MiB |
| pakchunk20 | 0.29 GiB | 70.87% | 36 MB / 311 MB | 5.87 MiB |
| pakchunk1 | 0.57 GiB | 30.02% | 425 MB / 612 MB | 0.95 MiB |
| pakchunk21 | 0.43 GiB | 14.25% | 330 MB / 461 MB | 3.51 MiB |
| pakchunk4 | 0.95 GiB | 10.57% | 273 MB / 1.02 GB | 2.19 MiB |
| Client-Win64-Shipping.exe | 0.15 GiB | 93.68% | 29 B / 166 MB | 151.66 MiB |

这些大小不同的包不是“整包随机”，而是**内容块整体挪位/重排**：同偏移比较差异很大，
但 rdiff 仍能用滚动校验找到大量相同块。问题在于 rdiff/CDC 的 delta 必须**顺序读取目标文件**
才能找到目标块；CDN 只有 Range 字节，没有块哈希接口，读目标块本身就是下载。

同大小的 9.50 GiB 组更典型：差异只有 0.06%–0.61%，但散布在全文件。

| 文件 | 体积 | 不同字节 | 首个差异 / 最后差异 | 有差异的 1 MiB 块 |
|---|---:|---:|---:|---:|
| pakchunk23 | 0.81 GiB | 0.37% | 4.2 MB / 873 MB | 3.0% |
| Option_Pack_Xueyuan | 2.34 GiB | 0.06% | 465 MB / 2.51 GB | 0.4% |
| Option_Pack_MZ | 1.74 GiB | 0.08% | 228 MB / 1.87 GB | 0.5% |
| Option_Pack_HL | 1.28 GiB | 0.10% | 134 MB / 1.38 GB | 0.6% |
| pakchunk112-HD | 0.16 GiB | 6.14% | 28 B / 171 MB | 19.5% |

尾部算法要求“从某个偏移开始一直到文件尾都可能是差异区”，这些文件在 4 MB、28 B
就开始出现差异，且后面还有零星差异；把窗口扩大到整个文件才能命中 md5，成本等于整包下载。
因此线上版本继续保守回退，不是参数没调够，而是**没有块级哈希 oracle 时无法证明中间块相同**。

作为对照，本地用 `rdiff signature/delta` 对全部 67 个失败文件生成单向 delta：
bili→global **0.267 GiB**，global→bili **0.310 GiB**；加上同大小文件的区间补丁
0.094 GiB，双向缓存合计 **约 0.67 GiB**。`rdiff patch` 对 311 MB 的 `pakchunk20`
应用耗时 0.2 秒、md5 正确。这说明如果愿意**预生成并分发补丁**，首次切换可以再降到
约 0.27 GiB（单向）；但补丁必须按服务器对 + 游戏版本维护，不能由纯线上算法临时生成。
当前没有把这条分发链路接进 `ww`。

## 4.2 线上首次切换与本地补丁缓存的耗时

### 线上（本地只有国服，目标国际服）

以下体积和耗时是 2026-11-28、3.8.0、bilibili↔global、本机 btrfs/NVMe 的测量，
只用于说明数量级；其他服务器、版本、文件系统和网络会不同。

用本机 loopback HTTP 服务模拟 CDN、完整 bilibili 树做源，实测当前 `checkout_delta`：

- 下载字节：**30.72 GiB**
- HTTP 请求：2812 次
- 耗时：**676.5 秒**（约 11 分钟；loopback 不走代理，主要是本地 md5、reflink 和 30 GiB 磁盘写入）
- 抽样 md5 全部正确

换成真实代理后，网络是主导项：按本机全量下载约 5 MiB/s 估算，
30.72 GiB 约 1.7 小时，82.09 GiB 全量约 4.5 小时；首次切换大约省 **2.8 小时**。
省流量是必然的；省时间也成立，但收益取决于代理带宽，本机低速代理下时间优势明显。

### 本地两服资源都在时

把 67 个无法在线差分的文件用 rdiff 双向预生成补丁：

| 项目 | 大小 |
|---|---:|
| 正向 delta（bili → global） | 0.267 GiB |
| 反向 delta（global → bili） | 0.310 GiB |
| 同大小文件的区间补丁（双向共用） | 0.094 GiB |
| **双向补丁缓存合计** | **约 0.67 GiB** |

实测应用（都在本机 NVMe/btrfs 上）：

- 67 个 rdiff 补丁、输出 26.97 GiB：**42.1 秒**
- 201 个同大小区间补丁、目标 55.55 GiB：**165.8 秒**（含每个文件的源/目标 md5）
- 82 GiB 全树 md5：**117 秒**（4 路并行；`ww` 串行会再慢一些）

按未优化的串行组件相加，一次本地双向切换约 **5–6 分钟**，保守按 **6–10 分钟** 估计。
这部分耗时主要不是补丁解析，而是整树 md5 和写盘；已经验证的优化：

| 优化 | 效果 |
|---|---:|
| 区间补丁按文件并行（8 线程） | 55.55 GiB 目标从 165.8 秒降到 **71.2 秒** |
| rdiff 按文件并行（8 线程） | 26.97 GiB 输出从 42.1 秒降到 **38.2 秒** |
| `_safe_md5` 接回 `MD5Cache` | 第二次切换跳过未变文件的整文件 md5 |
| 已落地的补丁应用优化 | `_apply_patch` 8 线程 + 目标 md5 写回缓存 |

也就是现在的代码路径已经把区间补丁并行化；在缓存命中后，整树 md5 不再是主要成本。
按组件估算，首次本地补丁切换约 **3–4 分钟**；缓存命中后源文件 md5 可跳过，
但 `_apply_patch` 的最终目标 md5 仍会做，后续大约 **3 分钟**。

进一步优化（未接入）：解析 rdiff delta 后直接在 reflink 副本上只写 literal/搬移区间，
不再让 `rdiff patch` 生成整份目标文件。对稀疏文件效果明显：

- `pakchunk23`（873 MB，0.37% 差异）：只写 **4.2 MB**，0.02 秒，md5 正确。
- `Option_Pack_Xueyuan`（2.51 GB，0.06% 差异）：只写 **2.0 MB**，0.01 秒，md5 正确。
- `pakchunk0`（6.71 GB，内容整体挪位）：仍要写 **5.59 GB**，收益有限。

所以最优策略是 **混合**：稀疏文件用原地 literal 补丁；`pakchunk0/70` 这类密集重排文件
用完整缓存/reflink 恢复。磁盘充足时完整缓存最快；磁盘紧张时 0.67 GiB rdiff 缓存 +
原地应用可以把本地切换压到几分钟。

### 完整缓存模式（已接入）

`ww checkout global --cache-mode full` 会在首次切换时把源服和目标服的完整差异文件
都放进 `diff_cache/<server>/`，之后双向切换直接 reflink 恢复：

| 操作 | 网络 | 耗时（本机 btrfs） |
|---|---:|---:|
| bili → global 首次（差分 + 建缓存） | 30.72 GiB / 2812 请求 | 624.7 秒 |
| 仅 reflink 恢复的微基准 | **0** | **0.39 / 2.31 秒** |
| 实际 `ww checkout`，缓存命中（含线上 index） | **0** | **约 6–47 秒，取决于 index 网络** |
| 其中切换本体（index 已取回、md5 已缓存） | **0** | **约 1 秒** |

微基准只测 reflink 恢复，不含线上 index、md5、删除源服文件和 manifest 写入，
不能当作端到端切换时间。2026-11-28 用真实 CLI 双向切换时发现 `checkout` 没有
持久化 md5 缓存，导致每次热切换重新哈希约 82 GiB，耗时 184–186 秒；修复后
双向热切换约 6 秒（慢时 46–47 秒），其中约 1 秒是切换本体，其余主要是拉取两服 index；
index 本身只有几十到几百 KiB，45 秒不是传输量，而是海外 CDN 请求偶发变慢/重试。

完整缓存的逻辑体积取决于两服的差异文件。测试环境预置完整 global 树时，
`diff_cache` 表观 121.64 GiB，btrfs 独占空间为 0：这表示所有缓存块都与已有
游戏/global 文件共享，**不表示缓存没有成本**。相对单份 B 服本体，global 缓存中
有 81.78 GiB 是新增/改动的目标服数据，这才是 full 模式真正需要占用的增量；
B 服侧的缓存只是与本体共享，btrfs 上不额外占块，ext4 上则接近 39.55 GiB。
不支持 reflink 时应改用 `--cache-mode patch`。

`--cache-mode auto` 是默认值：探测到 reflink 可用时用完整缓存，否则用补丁缓存。
三种模式都先走同一套在线尾部差分，不会为了建缓存额外下载整包。

`patch` 模式仍会把首次无法差分的整文件回填到 `diff_cache/<dst>/`；本机这次约
**30 GiB**。这是反向切换能少下整包的来源。若磁盘很紧，这部分是必要成本，
不能同时要求“补丁小”和“反向零网络”。

第一次发生“官服/B 服 ↔ 国际服”的切换（任一方向）时，CLI 会弹出同一个单选
菜单让用户选 `full` / `patch` / `auto`，选择写入
`<game>/.ww_manager/checkout_cache_mode.json`；之后直接 `ww checkout` 沿用，
显式传 `--cache-mode` 才会修改默认。非交互环境第一次切换回退 `auto`，不写文件。
切换完成后 CLI 会打印缓存文件数、逻辑空间和独占空间；btrfs 下独占空间取
`btrfs filesystem du` 的独占大小，不包含与已有文件共享的 extent，因此它不等于
“相对单份游戏新增的数据量”。其他文件系统用分配块统计。

`cn -> global -> bilibili` 这类链式切换也走同一路径：第一次 `cn -> global`
选择模式并建立 cn/global 缓存；`global -> bilibili` 仍会自动建立 bilibili 的
差异缓存（该方向第一次仍需下载/差分），之后 `bilibili -> global` 或
`global -> bilibili` 直接命中缓存。三个服都缓存后，`diff_cache` 的逻辑体积会接近
三份完整资源，btrfs reflink 下独占空间仍远小于表观值；ext4 用户应选 `patch`。

full 模式在删除源服独有文件前，会先把它们写入源服完整缓存。B 服 3.8.0 实测有
646 个此类文件、合计 1.19 GiB；不缓存它们会导致反向切回时重新下载这部分。

### `download` / `sync` 与 `checkout` 的边界

- `ww checkout global` 正常路径会调用 `checkout_delta`，能复用国服相同资源。
- `ww checkout --force-sync` 会显式绕过差分，走全量校验同步。
- `ww download hd` / `ww sync` 的目标服务器是当前 `server_type`，走 `sync_files`
  的完整清单流程，**目前不会自动调用跨服差分**；它们不是“从国服切国际服”的入口。
  如果希望 `download` 也复用，需要给它增加目标服务器语义，或继续用 `ww checkout global`。

## 5. 收益

以本机 bilibili 3.8.0（common + HD 已安装）切到 global 3.8.0 为目标：

| 项目 | 目标总量 | 旧全量同步 | 新方案首次切换 | 节省 |
|---|---:|---:|---:|---:|
| HD | 42.64 GiB | 42.64 GiB | 2.93 GiB | 93.1% |
| common | 39.45 GiB | 39.45 GiB | 27.35 GiB | 30.7% |
| 合计 | 82.09 GiB | 82.09 GiB | 30.27 GiB | 63.1% |

首次 30.27 GiB 的构成：

- 同大小 pak 的 index/footer/尾部探测与补丁：约 2.5 GiB 网络（其中 HD 0.8 GiB）。
- 大小不同的 common 大 pak：15.35 GiB（保守整文件下载）。
- 尾部差异超过 256 MiB、在线无法对齐的同大小 pak：9.50 GiB。
- global 独有文件（主要是国际服 SDK/WebView）：0.77 GiB。
- 其余小文件 / 非 pak：约 2 GiB。

补丁本身只有约 **27 MiB**（不含整文件缓存）。反向切换时：

- 有补丁的文件：只读写补丁区间，网络为 0。
- 首次整文件下载的文件：`diff_cache/<global>/...` 已有完整目标，直接 reflink/复制，网络为 0。
- 因此缓存未清理时，第二次及以后的双向切换网络成本接近 0，主要成本是对 82 GiB 文件做
  md5 校验和区间重写。

如果只关心 HD 档位（很多用户只装 HD）：42.64 GiB → 2.93 GiB，切换等待从“重新下完整个 HD”
降到“下载几十 MB 索引/尾部 + 本地重写”，收益最明显。

注意：首次 30.27 GiB 是**必要下载的下界**，不含失败尾部探测的重复读取。
当前 256 MiB 尾部上限在 9 个 common + 2 个 HD 的 `full_tail_too_far` 文件上，
最坏会多下约 2.7 GiB 探测数据后才回退整文件；调小上限可省这部分，但会失去
`pakchunk8-HD` 用 158 MiB 探测换 407 MiB 整包的收益。

## 6. 后续可做的优化

1. **预生成 rdiff/zstd 补丁（未接入）**：本地实测 67 个失败文件的正向 delta 0.267 GiB、
   反向 0.310 GiB，加同大小区间补丁共约 0.67 GiB；随 release 分发即可把首次切换
   从 30.27 GiB 降到约 0.27 GiB（单向）。补丁需要按服务器对 + 游戏版本维护，
   过期即失效；当前没有接入分发链路。
2. **只切换当前语言资源**：common 的 15.3 GiB 大小差异很可能主要是语言包。若能从
   `launcherDownloadConfig` / 游戏设置确定当前语言，跳过非当前语言 pak，首次成本还能再降。
3. **并行探测**：当前逐文件串行 Range；可以按 CDN 节点并发探测索引/尾部，降低首次等待。
4. **补丁压缩**：`ranges` 里的字节目前 base64 原样存；对稀疏差异再 zstd 一层可再小一个量级。

## 7. 复现与数据位置

真实下载与分析在项目外的工作目录：

```
/home/xingjian/Projects/ww-cross-server/
  index/{cn,bilibili,global}.json          # 三服归一化清单
  raw/*-indexFile.json                     # CDN 原始文件清单
  global/                                  # 国际服真实包体（下载中/已下载部分）
  notes/index-{common,hd}.json             # index/footer 探测结果
  notes/remaining-{common,hd}.json         # 尾部倍增探测结果
  notes/benefit-{common,hd}.json           # 逐文件收益分类
  probe_index.py / probe_remaining.py / benefit.py
  real_delta_test.py / real_delta_reverse.py
```

国际服全量 HD+common 已下完（82/82 GiB）。早期收益估算对未完成的大包用了探测值或
保守整文件值；第 4.1 节的逐字节统计、rdiff 实验和最终复核均使用完整文件。
