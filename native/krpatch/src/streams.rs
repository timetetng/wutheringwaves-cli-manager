//! Byte-stream plumbing for HDiffPatch's C `hpatch_TStreamInput/Output`:
//!
//! * `SegRead`  — many old files addressed as one contiguous virtual file
//!   (group refs are concatenated in `oldRefSizes` order);
//! * `DiffRead` — the hdiff section of the `.krpdiff` container;
//! * `SegWrite` — many new files addressed as one contiguous virtual file,
//!   with per-file MD5 computed by a separate hashing thread that consumes
//!   the written chunks in parallel with the patch/write path.
//!
//! Everything uses positional I/O (`pread`/`pwrite`), so a single group can be
//! applied by several threads' worth of I/O without any shared cursor.
use std::fs::{File, OpenOptions};
use std::io;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{sync_channel, Receiver, SyncSender};
use std::sync::Arc;
use std::thread::JoinHandle;

use md5::{Digest, Md5};

use crate::ffi::{
    hpatch_TStreamInput, hpatch_TStreamOutput, hpatch_StreamPos_t, HPATCH_TRUE,
};

/// Positional read helpers: Unix uses `pread`, Windows uses `seek_read`.
#[cfg(unix)]
fn read_exact_at(file: &File, buf: &mut [u8], offset: u64) -> io::Result<()> {
    use std::os::unix::fs::FileExt;
    file.read_exact_at(buf, offset)
}

#[cfg(windows)]
fn read_exact_at(file: &File, mut buf: &mut [u8], mut offset: u64) -> io::Result<()> {
    use std::os::windows::fs::FileExt;
    while !buf.is_empty() {
        let n = file.seek_read(buf, offset)?;
        if n == 0 {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "failed to fill whole buffer",
            ));
        }
        buf = &mut buf[n..];
        offset += n as u64;
    }
    Ok(())
}

#[cfg(unix)]
fn write_all_at(file: &File, data: &[u8], offset: u64) -> io::Result<()> {
    use std::os::unix::fs::FileExt;
    file.write_all_at(data, offset)
}

#[cfg(windows)]
fn write_all_at(file: &File, mut data: &[u8], mut offset: u64) -> io::Result<()> {
    use std::os::windows::fs::FileExt;
    while !data.is_empty() {
        let n = file.seek_write(data, offset)?;
        if n == 0 {
            return Err(io::Error::new(
                io::ErrorKind::WriteZero,
                "failed to write whole buffer",
            ));
        }
        data = &data[n..];
        offset += n as u64;
    }
    Ok(())
}

/// Which virtual segment a byte offset falls into.
fn locate(starts: &[u64], pos: u64) -> Option<usize> {
    match starts.binary_search(&pos) {
        Ok(i) => Some(i),
        Err(0) => None,
        Err(i) => Some(i - 1),
    }
}

// ---------------------------------------------------------------- read side

struct ReadSeg {
    file: File,
    /// Base offset inside `file` where this segment starts.
    base: u64,
    len: u64,
}

/// Concatenation of several read-only files.
pub struct SegRead {
    segs: Vec<ReadSeg>,
    starts: Vec<u64>,
    total: u64,
}

impl SegRead {
    pub fn new() -> Self {
        SegRead {
            segs: Vec::new(),
            starts: Vec::new(),
            total: 0,
        }
    }

    /// Append `(path, expected_size)`; the file length is validated up front so a
    /// mismatching old file fails with a readable error instead of a patch error.
    pub fn push_file(&mut self, path: &Path, expected_size: u64) -> io::Result<()> {
        let file = File::open(path).map_err(|e| {
            io::Error::new(
                e.kind(),
                format!("无法打开旧文件 {}: {e}", path.display()),
            )
        })?;
        let len = file.metadata()?.len();
        if len != expected_size {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "旧文件大小不符 {}: 实际 {len}，补丁要求 {expected_size}",
                    path.display()
                ),
            ));
        }
        // 空引用不占流内字节：它的起点会和后一个引用重合，留在 starts 里会让
        // locate() 的二分查找有随机命中空段的可能。文件本身仍要求存在（上面已校验）。
        if len == 0 {
            return Ok(());
        }
        self.starts.push(self.total);
        self.total += len;
        self.segs.push(ReadSeg { file, base: 0, len });
        Ok(())
    }

    /// Read up to `n` bytes from the start (used for the small hdiff section header).
    pub fn read_head(&self, n: usize) -> io::Result<Vec<u8>> {
        let n = std::cmp::min(n as u64, self.total) as usize;
        let mut buf = vec![0u8; n];
        self.read_into(0, &mut buf)?;
        Ok(buf)
    }
    pub fn from_file_region(path: &Path, offset: u64, len: u64) -> io::Result<Self> {
        let file = File::open(path)?;
        let meta_len = file.metadata()?.len();
        if offset.saturating_add(len) > meta_len {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "补丁段越界 {}: offset {offset} + len {len} > {meta_len}",
                    path.display()
                ),
            ));
        }
        let mut s = SegRead::new();
        s.starts.push(0);
        s.total = len;
        s.segs.push(ReadSeg {
            file,
            base: offset,
            len,
        });
        Ok(s)
    }

    fn read_into(&self, mut pos: u64, mut buf: &mut [u8]) -> io::Result<()> {
        while !buf.is_empty() {
            let i = locate(&self.starts, pos).ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("读位置 {pos} 超出流长度 {}", self.total),
                )
            })?;
            let seg = &self.segs[i];
            let off_in = pos - self.starts[i];
            let avail = seg.len.saturating_sub(off_in);
            if avail == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("读位置 {pos} 落在空区间"),
                ));
            }
            let n = std::cmp::min(avail as usize, buf.len());
            read_exact_at(&seg.file, &mut buf[..n], seg.base + off_in)?;
            buf = &mut buf[n..];
            pos += n as u64;
        }
        Ok(())
    }
}

unsafe extern "C" fn seg_read(
    stream: *const hpatch_TStreamInput,
    read_from_pos: hpatch_StreamPos_t,
    out_data: *mut u8,
    out_data_end: *mut u8,
) -> i32 {
    let len = (out_data_end as usize).wrapping_sub(out_data as usize);
    let ctx = &*((*stream).streamImport as *const SegRead);
    let buf = std::slice::from_raw_parts_mut(out_data, len);
    match ctx.read_into(read_from_pos, buf) {
        Ok(()) => HPATCH_TRUE,
        Err(_) => 0,
    }
}

/// Owns a [`SegRead`] together with the C-visible stream struct.
pub struct InStream {
    pub raw: hpatch_TStreamInput,
    /// Keeps the `SegRead` alive: `raw.streamImport` points into this box.
    _owner: Box<SegRead>,
}

impl InStream {
    pub fn new(sr: SegRead) -> Self {
        let mut owner = Box::new(sr);
        let raw = hpatch_TStreamInput {
            streamImport: (&mut *owner as *mut SegRead).cast(),
            streamSize: owner.total,
            read: Some(seg_read),
            _private_reserved: std::ptr::null_mut(),
        };
        InStream { raw, _owner: owner }
    }

    pub fn as_ptr(&self) -> *const hpatch_TStreamInput {
        &self.raw
    }
}

// --------------------------------------------------------------- write side

/// One produced file.
pub struct OutFile {
    pub rel: String,
    pub abs: PathBuf,
    file: File,
    len: u64,
    /// Next offset expected by the hashing thread (linear writes only).
    expect: u64,
    /// False once a write arrived out of order; the file is re-hashed from disk.
    linear: bool,
}

impl OutFile {
    pub fn new(rel: String, abs: PathBuf, len: u64) -> io::Result<Self> {
        if let Some(dir) = abs.parent() {
            std::fs::create_dir_all(dir)?;
        }
        let file = OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .open(&abs)
            .map_err(|e| {
                io::Error::new(e.kind(), format!("无法创建输出文件 {}: {e}", abs.display()))
            })?;
        file.set_len(len)?;
        Ok(OutFile {
            rel,
            abs,
            file,
            len,
            expect: 0,
            linear: true,
        })
    }

    fn write_at(&mut self, off_in: u64, data: &[u8]) -> io::Result<()> {
        write_all_at(&self.file, data, off_in)?;
        if off_in != self.expect {
            // Rewritten or skipped region: cannot hash incrementally.
            self.linear = false;
        } else {
            self.expect += data.len() as u64;
        }
        Ok(())
    }
}

pub struct FileOutcome {
    pub rel: String,
    pub size: u64,
    /// `None` when verification was disabled (`--no-verify`).
    pub md5: Option<String>,
}

/// Chunks in flight between the write path and the hashing thread (1 chunk is
/// as large as the hpatch cache, so this bounds the extra memory at ~32 chunks).
const HASH_QUEUE: usize = 32;

/// Dedicated MD5 thread: one hasher per produced file, fed in write order.
struct HashWorker {
    tx: SyncSender<(usize, Vec<u8>)>,
    handle: JoinHandle<Vec<Md5>>,
}

impl HashWorker {
    fn spawn() -> Self {
        let (tx, rx) = sync_channel::<(usize, Vec<u8>)>(HASH_QUEUE);
        let handle = std::thread::Builder::new()
            .name("krpatch-md5".into())
            .spawn(move || receiver_loop(rx))
            .expect("无法创建哈希线程");
        HashWorker { tx, handle }
    }

    /// Hand a chunk to the hashing thread; blocks when it is behind.
    fn feed(&self, seg: usize, data: &[u8]) -> io::Result<()> {
        self.tx
            .send((seg, data.to_vec()))
            .map_err(|_| io::Error::other("哈希线程意外退出"))
    }

    fn finish(self) -> Vec<Md5> {
        let HashWorker { tx, handle } = self;
        drop(tx);
        handle.join().unwrap_or_default()
    }
}

fn receiver_loop(rx: Receiver<(usize, Vec<u8>)>) -> Vec<Md5> {
    let mut hashers: Vec<Md5> = Vec::new();
    for (seg, data) in rx {
        if hashers.len() <= seg {
            hashers.resize_with(seg + 1, Md5::new);
        }
        hashers[seg].update(&data);
    }
    hashers
}

/// Concatenation of several write-only files.
pub struct SegWrite {
    segs: Vec<OutFile>,
    /// `stream_ix[i]` = 虚拟流里第 i 段在 `segs` 中的下标；空文件是 `None`
    /// （它们仍要出现在结果里，但不参与虚拟流，避免 starts 出现重复起点）。
    stream_ix: Vec<Option<usize>>,
    starts: Vec<u64>,
    total: u64,
    counter: Arc<AtomicU64>,
    hash: Option<HashWorker>,
    /// 首个写入错误：C 回调只能返回失败，错误文本得存在这里带出去。
    err: Option<String>,
}

impl SegWrite {
    pub fn new(counter: Arc<AtomicU64>, verify: bool) -> Self {
        SegWrite {
            segs: Vec::new(),
            stream_ix: Vec::new(),
            starts: Vec::new(),
            total: 0,
            counter,
            hash: if verify { Some(HashWorker::spawn()) } else { None },
            err: None,
        }
    }

    pub fn push_file(&mut self, rel: String, abs: PathBuf, len: u64) -> io::Result<()> {
        let index = self.segs.len();
        self.segs.push(OutFile::new(rel, abs, len)?);
        if len == 0 {
            self.stream_ix.push(None);
        } else {
            self.starts.push(self.total);
            self.total += len;
            self.stream_ix.push(Some(index));
        }
        Ok(())
    }

    fn write_into(&mut self, mut pos: u64, mut data: &[u8]) -> io::Result<()> {
        while !data.is_empty() {
            let k = locate(&self.starts, pos).ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("写位置 {pos} 超出流长度 {}", self.total),
                )
            })?;
            let i = self.stream_ix[k].ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("写位置 {pos} 落在空文件上"),
                )
            })?;
            let off_in = pos - self.starts[k];
            let seg = &mut self.segs[i];
            let avail = seg.len.saturating_sub(off_in);
            let n = std::cmp::min(avail as usize, data.len());
            if n == 0 {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("写位置 {pos} 越过文件末尾"),
                ));
            }
            seg.write_at(off_in, &data[..n])?;
            if let Some(hw) = &self.hash {
                if seg.linear {
                    hw.feed(i, &data[..n])?;
                }
            }
            data = &data[n..];
            pos += n as u64;
            self.counter.fetch_add(n as u64, Ordering::Relaxed);
        }
        Ok(())
    }

    /// 取出首个写入错误（如果有），给上层拼错误信息用。
    pub fn take_err(&mut self) -> Option<String> {
        self.err.take()
    }

    /// Flush, hash the files that were written out of order, and report results.
    pub fn finish(mut self, fsync: bool) -> io::Result<Vec<FileOutcome>> {
        // Close the queue first so the hashing thread drains and exits.
        let digests = self.hash.take().map(|hw| hw.finish());
        let mut out = Vec::with_capacity(self.segs.len());
        for (index, seg) in self.segs.drain(..).enumerate() {
            if fsync {
                seg.file.sync_all()?;
            }
            // 写入越序或字节没写完时增量哈希不可信，改按位置重读。
            let malformed = !seg.linear || seg.expect != seg.len;
            let md5 = match &digests {
                None => {
                    // --no-verify 不产出 md5，但“没写全”仍是硬错误，不能默默放过。
                    if malformed {
                        return Err(io::Error::new(
                            io::ErrorKind::InvalidData,
                            format!(
                                "输出文件不完整 {}: 已写入 {} / {} 字节",
                                seg.abs.display(),
                                seg.expect,
                                seg.len
                            ),
                        ));
                    }
                    None
                }
                Some(_) if malformed => Some(hash_file(&seg.abs)?),
                // 按段下标取，不能用迭代器顺序：某个文件走重读分支后顺序会错位。
                Some(hashers) => match hashers.get(index) {
                    Some(hasher) => Some(hex32(&hasher.clone().finalize())),
                    None => Some(hash_file(&seg.abs)?),
                },
            };
            out.push(FileOutcome {
                rel: seg.rel,
                size: seg.len,
                md5,
            });
        }
        Ok(out)
    }
}

unsafe extern "C" fn seg_write(
    stream: *const hpatch_TStreamOutput,
    write_to_pos: hpatch_StreamPos_t,
    data: *const u8,
    data_end: *const u8,
) -> i32 {
    let len = (data_end as usize).wrapping_sub(data as usize);
    let ctx = &mut *((*stream).streamImport as *mut SegWrite);
    let slice = std::slice::from_raw_parts(data, len);
    match ctx.write_into(write_to_pos, slice) {
        Ok(()) => HPATCH_TRUE,
        Err(e) => {
            if ctx.err.is_none() {
                ctx.err = Some(e.to_string());
            }
            0
        }
    }
}

/// Owns a [`SegWrite`] together with the C-visible stream struct.
pub struct OutStream {
    pub raw: hpatch_TStreamOutput,
    owner: Box<SegWrite>,
}

impl OutStream {
    pub fn new(sw: SegWrite) -> Self {
        let total = sw.total;
        let mut owner = Box::new(sw);
        let raw = hpatch_TStreamOutput {
            streamImport: (&mut *owner as *mut SegWrite).cast(),
            streamSize: total,
            read_writed: None,
            write: Some(seg_write),
        };
        OutStream { raw, owner }
    }

    pub fn as_ptr(&self) -> *const hpatch_TStreamOutput {
        &self.raw
    }

    pub fn finish(self, fsync: bool) -> io::Result<Vec<FileOutcome>> {
        self.owner.finish(fsync)
    }

    /// 写入过程中记录的首个错误（如果有）。
    pub fn take_err(&mut self) -> Option<String> {
        self.owner.take_err()
    }
}

/// Sequential MD5 of a finished file (only used when writes were reordered).
fn hash_file(path: &Path) -> io::Result<String> {
    use std::io::Read;
    let mut f = File::open(path)?;
    let mut h = Md5::new();
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = f.read(&mut buf)?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Ok(hex32(&h.finalize()))
}

pub fn hex32(digest: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(digest.len() * 2);
    for b in digest {
        s.push(HEX[(b >> 4) as usize] as char);
        s.push(HEX[(b & 0xf) as usize] as char);
    }
    s
}
