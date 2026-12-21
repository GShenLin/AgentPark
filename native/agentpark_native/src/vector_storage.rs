use std::collections::HashMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::UNIX_EPOCH;

pub const SNAP_FILE: &str = "vectors.apvec";
pub const LOG_FILE: &str = "vectors.aplog";
pub const LOCK_FILE: &str = "vectors.lock";
const MAGIC: &[u8; 4] = b"APVC";
const VERSION: u32 = 1;
const HEADER_LEN: usize = 16;

const OP_PUT: u8 = 1;
const OP_PUBLISH: u8 = 2;
const OP_DELETE: u8 = 3;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct FileStamp {
    pub snap_len: u64,
    pub snap_mtime_ns: u128,
    pub snap_gen: u32,
    pub log_len: u64,
    pub log_mtime_ns: u128,
}

pub struct Corpus {
    pub dimensions: usize,
    pub ids: Vec<i64>,
    pub active: Vec<u8>,
    pub data: Vec<f32>,
}

struct CachedCorpus {
    stamp: FileStamp,
    corpus: Arc<Corpus>,
}

fn corpus_cache() -> &'static Mutex<HashMap<PathBuf, CachedCorpus>> {
    static CACHE: OnceLock<Mutex<HashMap<PathBuf, CachedCorpus>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

pub fn invalidate_cache(dir: &Path) {
    if let Ok(mut guard) = corpus_cache().lock() {
        guard.remove(dir);
    }
}

pub fn ensure_no_legacy_lance(dir: &Path) -> Result<(), String> {
    let lance = dir.join("vectors");
    if lance.is_dir() {
        if let Ok(mut entries) = fs::read_dir(&lance) {
            if entries.next().is_some() {
                return Err("检测到旧版 LanceDB 索引目录，无法直接兼容；请创建新知识库重建索引".to_string());
            }
        }
    }
    Ok(())
}

pub fn normalize_vector(values: &[f64], dimensions: usize) -> Result<Vec<f32>, String> {
    if values.len() != dimensions {
        return Err("向量维度不一致或包含非有限数值".to_string());
    }
    let mut sum_sq = 0.0f64;
    for &v in values {
        if !v.is_finite() {
            return Err("向量维度不一致或包含非有限数值".to_string());
        }
        sum_sq += v * v;
    }
    let norm = sum_sq.sqrt();
    if norm == 0.0 || !norm.is_finite() {
        return Err("向量范数必须为有限正数".to_string());
    }
    let inv = 1.0 / norm;
    Ok(values.iter().map(|&v| (v * inv) as f32).collect())
}

fn crc32(data: &[u8]) -> u32 {
    let mut crc = 0xFFFF_FFFFu32;
    for &byte in data {
        crc ^= byte as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB8_8320 & mask);
        }
    }
    !crc
}

pub fn lock_exclusive(dir: &Path) -> io::Result<File> {
    fs::create_dir_all(dir)?;
    let file = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .open(dir.join(LOCK_FILE))?;
    file.lock()?;
    Ok(file)
}

pub fn lock_shared_if_present(dir: &Path) -> io::Result<Option<File>> {
    let path = dir.join(LOCK_FILE);
    if !path.exists() {
        return Ok(None);
    }
    let file = File::open(path)?;
    file.lock_shared()?;
    Ok(Some(file))
}

fn file_stamp(dir: &Path) -> io::Result<FileStamp> {
    let snap_path = dir.join(SNAP_FILE);
    let snap = fs::metadata(&snap_path)?;
    let mut hdr = [0u8; HEADER_LEN];
    let snap_gen = File::open(&snap_path)
        .and_then(|mut f| f.read_exact(&mut hdr))
        .map(|_| u32::from_le_bytes(hdr[12..16].try_into().unwrap()))
        .unwrap_or(0);
    let snap_mtime_ns = snap
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let (log_len, log_mtime_ns) = match fs::metadata(dir.join(LOG_FILE)) {
        Ok(m) => (
            m.len(),
            m.modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_nanos())
                .unwrap_or(0),
        ),
        Err(e) if e.kind() == io::ErrorKind::NotFound => (0, 0),
        Err(e) => return Err(e),
    };
    Ok(FileStamp {
        snap_len: snap.len(),
        snap_mtime_ns,
        snap_gen,
        log_len,
        log_mtime_ns,
    })
}

pub fn read_header_dimensions(dir: &Path) -> Result<usize, String> {
    let mut f = File::open(dir.join(SNAP_FILE)).map_err(|e| format!("无法打开向量索引: {e}"))?;
    let mut hdr = [0u8; HEADER_LEN];
    f.read_exact(&mut hdr).map_err(|_| "向量索引头损坏".to_string())?;
    if &hdr[0..4] != MAGIC {
        return Err("向量索引格式不受支持".to_string());
    }
    let ver = u32::from_le_bytes(hdr[4..8].try_into().unwrap());
    if ver != VERSION {
        return Err(format!("不支持的向量索引版本: {ver}"));
    }
    Ok(u32::from_le_bytes(hdr[8..12].try_into().unwrap()) as usize)
}

pub fn write_snapshot(dir: &Path, dimensions: usize, rows: &HashMap<i64, (bool, Vec<f32>)>) -> io::Result<()> {
    let dest = dir.join(SNAP_FILE);
    let prev_gen = File::open(&dest)
        .and_then(|mut f| {
            let mut h = [0u8; HEADER_LEN];
            f.read_exact(&mut h)?;
            Ok(u32::from_le_bytes(h[12..16].try_into().unwrap()))
        })
        .unwrap_or(0);
    let next_gen = prev_gen.wrapping_add(1);

    let tmp = dir.join(format!("{SNAP_FILE}.tmp"));
    let mut sorted_ids: Vec<i64> = rows.keys().copied().collect();
    sorted_ids.sort_unstable();

    let mut out = File::create(&tmp)?;
    let mut hdr = [0u8; HEADER_LEN];
    hdr[0..4].copy_from_slice(MAGIC);
    hdr[4..8].copy_from_slice(&VERSION.to_le_bytes());
    hdr[8..12].copy_from_slice(&(dimensions as u32).to_le_bytes());
    hdr[12..16].copy_from_slice(&next_gen.to_le_bytes());
    out.write_all(&hdr)?;

    let mut rec = Vec::with_capacity(9 + dimensions * 4);
    for id in sorted_ids {
        let (active, vec) = &rows[&id];
        rec.clear();
        rec.extend_from_slice(&id.to_le_bytes());
        rec.push(u8::from(*active));
        for &v in vec {
            rec.extend_from_slice(&v.to_le_bytes());
        }
        out.write_all(&rec)?;
    }
    out.sync_all()?;
    drop(out);

    fs::rename(&tmp, &dest)?;
    Ok(())
}

pub fn load_map(dir: &Path) -> Result<(usize, HashMap<i64, (bool, Vec<f32>)>), String> {
    let raw = fs::read(dir.join(SNAP_FILE)).map_err(|e| format!("无法读取向量索引: {e}"))?;
    if raw.len() < HEADER_LEN || &raw[0..4] != MAGIC {
        return Err("向量索引文件头无效".to_string());
    }
    let ver = u32::from_le_bytes(raw[4..8].try_into().unwrap());
    if ver != VERSION {
        return Err(format!("不支持的向量索引版本: {ver}"));
    }
    let dim = u32::from_le_bytes(raw[8..12].try_into().unwrap()) as usize;
    let rec_bytes = 9 + dim * 4;
    let body = &raw[HEADER_LEN..];
    if body.len() % rec_bytes != 0 {
        return Err("向量索引快照长度损坏".to_string());
    }
    let mut rows = HashMap::with_capacity(body.len() / rec_bytes);
    for chunk in body.chunks_exact(rec_bytes) {
        let id = i64::from_le_bytes(chunk[0..8].try_into().unwrap());
        let active = chunk[8] != 0;
        let mut vec = Vec::with_capacity(dim);
        for f in chunk[9..].chunks_exact(4) {
            vec.push(f32::from_le_bytes(f.try_into().unwrap()));
        }
        rows.insert(id, (active, vec));
    }

    if let Ok(log_bytes) = fs::read(dir.join(LOG_FILE)) {
        replay_log(&log_bytes, dim, &mut rows);
    }
    Ok((dim, rows))
}

fn replay_log(buf: &[u8], dim: usize, rows: &mut HashMap<i64, (bool, Vec<f32>)>) {
    let mut pos = 0usize;
    while pos + 8 <= buf.len() {
        let payload_len = u32::from_le_bytes(buf[pos..pos + 4].try_into().unwrap()) as usize;
        let frame_end = pos.saturating_add(4).saturating_add(payload_len).saturating_add(4);
        if frame_end > buf.len() || payload_len < 5 {
            break;
        }
        let stored_crc = u32::from_le_bytes(buf[frame_end - 4..frame_end].try_into().unwrap());
        if crc32(&buf[pos..frame_end - 4]) != stored_crc {
            break;
        }
        let payload = &buf[pos + 4..frame_end - 4];
        let op = payload[0];
        let count = u32::from_le_bytes(payload[1..5].try_into().unwrap()) as usize;
        let mut p = 5usize;
        match op {
            OP_PUT => {
                let rec_len = 8 + dim * 4;
                if p + count * rec_len == payload.len() {
                    for _ in 0..count {
                        let id = i64::from_le_bytes(payload[p..p + 8].try_into().unwrap());
                        p += 8;
                        let mut vec = Vec::with_capacity(dim);
                        for _ in 0..dim {
                            vec.push(f32::from_le_bytes(payload[p..p + 4].try_into().unwrap()));
                            p += 4;
                        }
                        rows.insert(id, (false, vec));
                    }
                }
            }
            OP_PUBLISH => {
                if p + count * 8 == payload.len() {
                    for _ in 0..count {
                        let id = i64::from_le_bytes(payload[p..p + 8].try_into().unwrap());
                        p += 8;
                        if let Some(entry) = rows.get_mut(&id) {
                            entry.0 = true;
                        }
                    }
                }
            }
            OP_DELETE => {
                if p + count * 8 == payload.len() {
                    for _ in 0..count {
                        let id = i64::from_le_bytes(payload[p..p + 8].try_into().unwrap());
                        p += 8;
                        rows.remove(&id);
                    }
                }
            }
            _ => break,
        }
        pos = frame_end;
    }
}

fn append_frame(dir: &Path, payload: &[u8]) -> io::Result<()> {
    let mut frame = Vec::with_capacity(payload.len() + 8);
    frame.extend_from_slice(&(payload.len() as u32).to_le_bytes());
    frame.extend_from_slice(payload);
    let checksum = crc32(&frame);
    frame.extend_from_slice(&checksum.to_le_bytes());

    let mut f = OpenOptions::new().create(true).append(true).open(dir.join(LOG_FILE))?;
    f.write_all(&frame)?;
    f.sync_all()?;
    Ok(())
}

pub fn append_put(dir: &Path, entries: &[(i64, Vec<f32>)], dim: usize) -> io::Result<()> {
    let mut payload = Vec::with_capacity(5 + entries.len() * (8 + dim * 4));
    payload.push(OP_PUT);
    payload.extend_from_slice(&(entries.len() as u32).to_le_bytes());
    for (id, vec) in entries {
        payload.extend_from_slice(&id.to_le_bytes());
        for &v in vec {
            payload.extend_from_slice(&v.to_le_bytes());
        }
    }
    append_frame(dir, &payload)
}

pub fn append_ids(dir: &Path, op: u8, ids: &[i64]) -> io::Result<()> {
    let mut payload = Vec::with_capacity(5 + ids.len() * 8);
    payload.push(op);
    payload.extend_from_slice(&(ids.len() as u32).to_le_bytes());
    for &id in ids {
        payload.extend_from_slice(&id.to_le_bytes());
    }
    append_frame(dir, &payload)
}

pub const LOG_OP_PUBLISH: u8 = OP_PUBLISH;
pub const LOG_OP_DELETE: u8 = OP_DELETE;

pub fn load_corpus_cached(dir: &Path) -> Result<Arc<Corpus>, String> {
    let stamp = file_stamp(dir).map_err(|e| format!("无法访问向量索引: {e}"))?;
    {
        let cache = corpus_cache().lock().unwrap();
        if let Some(hit) = cache.get(dir) {
            if hit.stamp == stamp {
                return Ok(Arc::clone(&hit.corpus));
            }
        }
    }
    let (dim, map) = load_map(dir)?;
    let n = map.len();
    let mut ids = Vec::with_capacity(n);
    let mut active = Vec::with_capacity(n);
    let mut data = Vec::with_capacity(n * dim);
    for (id, (is_active, vec)) in map {
        ids.push(id);
        active.push(u8::from(is_active));
        data.extend_from_slice(&vec);
    }
    let corpus = Arc::new(Corpus {
        dimensions: dim,
        ids,
        active,
        data,
    });
    let mut cache = corpus_cache().lock().unwrap();
    if cache.len() >= 8 {
        cache.clear();
    }
    cache.insert(
        dir.to_path_buf(),
        CachedCorpus {
            stamp,
            corpus: Arc::clone(&corpus),
        },
    );
    Ok(corpus)
}
