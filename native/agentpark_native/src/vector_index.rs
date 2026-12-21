use crate::vector_storage::{
    append_ids, append_put, ensure_no_legacy_lance, invalidate_cache, load_corpus_cached, load_map,
    lock_exclusive, lock_shared_if_present, normalize_vector, read_header_dimensions,
    write_snapshot, LOG_FILE, LOG_OP_DELETE, LOG_OP_PUBLISH, SNAP_FILE,
};
use pyo3::exceptions::{PyFileNotFoundError, PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use rayon::prelude::*;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap};
use std::fs::{self, File};
use std::path::{Path, PathBuf};

#[derive(Clone, Copy)]
struct ScoredId {
    distance: f32,
    id: i64,
}

impl PartialEq for ScoredId {
    fn eq(&self, other: &Self) -> bool {
        self.distance == other.distance && self.id == other.id
    }
}
impl Eq for ScoredId {}

impl PartialOrd for ScoredId {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for ScoredId {
    fn cmp(&self, other: &Self) -> Ordering {
        // Max-heap by distance so worst item sits at top and gets popped.
        self.distance
            .total_cmp(&other.distance)
            .then_with(|| self.id.cmp(&other.id))
    }
}

#[inline]
fn dot_f32(a: &[f32], b: &[f32]) -> f32 {
    let mut s0 = 0.0f32;
    let mut s1 = 0.0f32;
    let mut s2 = 0.0f32;
    let mut s3 = 0.0f32;
    let n = a.len();
    let chunks = n / 4;
    let mut i = 0;
    for _ in 0..chunks {
        s0 += a[i] * b[i];
        s1 += a[i + 1] * b[i + 1];
        s2 += a[i + 2] * b[i + 2];
        s3 += a[i + 3] * b[i + 3];
        i += 4;
    }
    let mut sum = (s0 + s1) + (s2 + s3);
    while i < n {
        sum += a[i] * b[i];
        i += 1;
    }
    sum
}

fn push_bounded(heap: &mut BinaryHeap<ScoredId>, item: ScoredId, limit: usize) {
    if heap.len() < limit {
        heap.push(item);
    } else if let Some(top) = heap.peek() {
        if item < *top {
            heap.pop();
            heap.push(item);
        }
    }
}

#[pyclass]
pub struct NativeVectorIndex {
    dir: PathBuf,
    dimensions: usize,
    readonly: bool,
}

#[pymethods]
impl NativeVectorIndex {
    #[staticmethod]
    pub fn bind_empty_dimensions(directory: String, dimensions: usize) -> PyResult<()> {
        let dir = PathBuf::from(directory);
        ensure_no_legacy_lance(&dir).map_err(PyValueError::new_err)?;
        if !dir.join(SNAP_FILE).exists() {
            return Ok(());
        }
        let _lock = lock_exclusive(&dir).map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let (current, rows) = load_map(&dir).map_err(PyValueError::new_err)?;
        if current == dimensions {
            return Ok(());
        }
        if !rows.is_empty() {
            return Err(PyValueError::new_err(format!(
                "模型实际返回 {dimensions} 维，已有向量为 {current} 维；请创建新知识库重建索引"
            )));
        }
        write_snapshot(&dir, dimensions, &HashMap::new())
            .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
        let _ = fs::remove_file(dir.join(LOG_FILE));
        invalidate_cache(&dir);
        Ok(())
    }

    #[new]
    #[pyo3(signature = (directory, dimensions, readonly=false))]
    pub fn new(directory: String, dimensions: usize, readonly: bool) -> PyResult<Self> {
        if dimensions == 0 {
            return Err(PyValueError::new_err("向量维度必须为正整数"));
        }
        let dir = PathBuf::from(directory);
        ensure_no_legacy_lance(&dir).map_err(PyValueError::new_err)?;
        if readonly {
            if !dir.join(SNAP_FILE).exists() {
                return Err(PyFileNotFoundError::new_err(format!(
                    "向量索引不存在: {}",
                    dir.join(SNAP_FILE).display()
                )));
            }
            let _lock = lock_shared_if_present(&dir)
                .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
            let current = read_header_dimensions(&dir).map_err(PyValueError::new_err)?;
            if current != dimensions {
                return Err(PyValueError::new_err("向量索引维度或数据结构不一致"));
            }
        } else {
            let _lock = lock_exclusive(&dir).map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
            if !dir.join(SNAP_FILE).exists() {
                write_snapshot(&dir, dimensions, &HashMap::new())
                    .map_err(|e| PyRuntimeError::new_err(e.to_string()))?;
            } else {
                let current = read_header_dimensions(&dir).map_err(PyValueError::new_err)?;
                if current != dimensions {
                    return Err(PyValueError::new_err("向量索引维度或数据结构不一致"));
                }
            }
        }
        Ok(Self {
            dir,
            dimensions,
            readonly,
        })
    }

    pub fn put(&self, py: Python<'_>, ids: Vec<i64>, vectors: Vec<Vec<f64>>) -> PyResult<()> {
        if self.readonly {
            return Err(PyRuntimeError::new_err("只读向量索引不允许写入"));
        }
        if ids.len() != vectors.len() {
            return Err(PyValueError::new_err("ids 与 vectors 长度不一致"));
        }
        let dim = self.dimensions;
        let dir = self.dir.clone();
        py.allow_threads(move || {
            let mut normalized = Vec::with_capacity(ids.len());
            for (id, vec) in ids.into_iter().zip(vectors.into_iter()) {
                let norm = normalize_vector(&vec, dim)?;
                normalized.push((id, norm));
            }
            let _lock = lock_exclusive(&dir).map_err(|e| e.to_string())?;
            let current = read_header_dimensions(&dir)?;
            if current != dim {
                return Err("向量索引维度或数据结构不一致".to_string());
            }
            if !normalized.is_empty() {
                append_put(&dir, &normalized, dim).map_err(|e| e.to_string())?;
                invalidate_cache(&dir);
            }
            Ok::<(), String>(())
        })
        .map_err(PyValueError::new_err)
    }

    pub fn delete(&self, py: Python<'_>, ids: Vec<i64>) -> PyResult<()> {
        if self.readonly {
            return Err(PyRuntimeError::new_err("只读向量索引不允许删除"));
        }
        if ids.is_empty() {
            return Ok(());
        }
        let dir = self.dir.clone();
        py.allow_threads(move || {
            let _lock = lock_exclusive(&dir).map_err(|e| e.to_string())?;
            append_ids(&dir, LOG_OP_DELETE, &ids).map_err(|e| e.to_string())?;
            invalidate_cache(&dir);
            Ok::<(), String>(())
        })
        .map_err(PyRuntimeError::new_err)
    }

    pub fn publish(&self, py: Python<'_>, ids: Vec<i64>) -> PyResult<()> {
        if self.readonly {
            return Err(PyRuntimeError::new_err("只读向量索引不允许发布"));
        }
        if ids.is_empty() {
            return Ok(());
        }
        let dir = self.dir.clone();
        py.allow_threads(move || {
            let _lock = lock_exclusive(&dir).map_err(|e| e.to_string())?;
            append_ids(&dir, LOG_OP_PUBLISH, &ids).map_err(|e| e.to_string())?;
            invalidate_cache(&dir);
            Ok::<(), String>(())
        })
        .map_err(PyRuntimeError::new_err)
    }

    #[pyo3(signature = (vector, limit=150))]
    pub fn search(&self, py: Python<'_>, vector: Vec<f64>, limit: usize) -> PyResult<Vec<(i64, f64)>> {
        if limit == 0 {
            return Ok(Vec::new());
        }
        let dim = self.dimensions;
        let query = normalize_vector(&vector, dim).map_err(PyValueError::new_err)?;
        let dir = self.dir.clone();
        py.allow_threads(move || {
            let _lock = lock_shared_if_present(&dir).map_err(|e| e.to_string())?;
            let corpus = load_corpus_cached(&dir)?;
            if corpus.dimensions != dim {
                return Err("向量索引维度或数据结构不一致".to_string());
            }
            let n = corpus.ids.len();
            if n == 0 {
                return Ok(Vec::new());
            }
            let chunk_rows = 1024usize;
            let merged = (0..n)
                .into_par_iter()
                .step_by(chunk_rows)
                .map(|start| {
                    let end = (start + chunk_rows).min(n);
                    let mut local = BinaryHeap::<ScoredId>::with_capacity(limit + 1);
                    for idx in start..end {
                        if corpus.active[idx] == 0 {
                            continue;
                        }
                        let off = idx * dim;
                        let dot = dot_f32(&query, &corpus.data[off..off + dim]);
                        let dist = 1.0f32 - dot;
                        push_bounded(
                            &mut local,
                            ScoredId {
                                distance: dist,
                                id: corpus.ids[idx],
                            },
                            limit,
                        );
                    }
                    local
                })
                .reduce(
                    || BinaryHeap::with_capacity(limit + 1),
                    |mut acc, part| {
                        for item in part {
                            push_bounded(&mut acc, item, limit);
                        }
                        acc
                    },
                );

            let mut out: Vec<ScoredId> = merged.into_vec();
            out.sort_unstable_by(|a, b| a.cmp(b));
            Ok(out
                .into_iter()
                .map(|s| (s.id, s.distance as f64))
                .collect())
        })
        .map_err(PyValueError::new_err)
    }

    pub fn count_rows(&self, py: Python<'_>) -> PyResult<usize> {
        let dir = self.dir.clone();
        py.allow_threads(move || {
            let _lock = lock_shared_if_present(&dir).map_err(|e| e.to_string())?;
            let corpus = load_corpus_cached(&dir)?;
            Ok::<usize, String>(corpus.ids.len())
        })
        .map_err(PyRuntimeError::new_err)
    }

    pub fn maintain(&self, py: Python<'_>) -> PyResult<()> {
        if self.readonly {
            return Ok(());
        }
        let dir = self.dir.clone();
        py.allow_threads(move || compact_dir(&dir))
            .map_err(PyRuntimeError::new_err)
    }
}

fn compact_dir(dir: &Path) -> Result<(), String> {
    let _lock = lock_exclusive(dir).map_err(|e| e.to_string())?;
    let (dim, rows) = load_map(dir)?;
    write_snapshot(dir, dim, &rows).map_err(|e| e.to_string())?;
    if dir.join(LOG_FILE).exists() {
        let _ = File::create(dir.join(LOG_FILE));
    }
    invalidate_cache(dir);
    Ok(())
}
