use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;

pub fn copy_pybuffer_u8(buf: &PyBuffer<u8>, expected_len: usize) -> PyResult<Vec<u8>> {
    if !buf.is_c_contiguous() {
        return Err(PyValueError::new_err("Input image buffer must be C-contiguous."));
    }
    let len = buf.len_bytes();
    if len < expected_len {
        return Err(PyValueError::new_err(format!(
            "Buffer too small: got {len} bytes, need at least {expected_len}."
        )));
    }
    let mut out = vec![0u8; expected_len];
    unsafe {
        std::ptr::copy_nonoverlapping(buf.buf_ptr() as *const u8, out.as_mut_ptr(), expected_len);
    }
    Ok(out)
}

/// Read-only borrowed slice from a C-contiguous PyBuffer while the GIL is held.
/// Caller must ensure buffer is not mutated concurrently during `allow_threads`.
pub unsafe fn slice_pybuffer_u8<'a>(buf: &'a PyBuffer<u8>, expected_len: usize) -> PyResult<&'a [u8]> {
    if !buf.is_c_contiguous() {
        return Err(PyValueError::new_err("Input image buffer must be C-contiguous."));
    }
    let len = buf.len_bytes();
    if len < expected_len {
        return Err(PyValueError::new_err(format!(
            "Buffer too small: got {len} bytes, need at least {expected_len}."
        )));
    }
    Ok(std::slice::from_raw_parts(buf.buf_ptr() as *const u8, expected_len))
}

/// Fused single-pass BGRA/BGR crop + box-area downsample -> contiguous BGR bytes.
/// Eliminates full-frame copy + BGRA2BGR conversion + separate resize passes.
pub fn crop_resize_bgr_core(
    src: &[u8],
    src_w: usize,
    src_h: usize,
    src_ch: usize,
    crop_x: usize,
    crop_y: usize,
    crop_w: usize,
    crop_h: usize,
    dst_w: usize,
    dst_h: usize,
) -> Vec<u8> {
    let mut out = vec![0u8; dst_w * dst_h * 3];
    if dst_w == 0 || dst_h == 0 || crop_w == 0 || crop_h == 0 {
        return out;
    }

    let stride = src_w * src_ch;

    // Fast path: 1:1 crop (just strip alpha if 4ch)
    if dst_w == crop_w && dst_h == crop_h {
        out.par_chunks_mut(dst_w * 3)
            .enumerate()
            .for_each(|(dy, dst_row)| {
                let row_off = (crop_y + dy) * stride + crop_x * src_ch;
                if src_ch == 3 {
                    dst_row.copy_from_slice(&src[row_off..row_off + dst_w * 3]);
                } else {
                    for dx in 0..dst_w {
                        let s = row_off + dx * src_ch;
                        let d = dx * 3;
                        dst_row[d] = src[s];
                        dst_row[d + 1] = src[s + 1];
                        dst_row[d + 2] = src[s + 2];
                    }
                }
            });
        return out;
    }

    // Exact area-average downsample (matches cv2.INTER_AREA closely when shrinking)
    let scale_x = crop_w as f64 / dst_w as f64;
    let scale_y = crop_h as f64 / dst_h as f64;
    let x_spans: Vec<(usize, usize)> = (0..dst_w)
        .map(|dx| {
            let x0 = (dx as f64 * scale_x).floor() as usize;
            let x1 = (((dx + 1) as f64 * scale_x).ceil() as usize).clamp(x0 + 1, crop_w);
            (crop_x + x0, crop_x + x1)
        })
        .collect();

    out.par_chunks_mut(dst_w * 3)
        .enumerate()
        .for_each(|(dy, dst_row)| {
            let y0 = crop_y + (dy as f64 * scale_y).floor() as usize;
            let y1 = (crop_y + ((dy + 1) as f64 * scale_y).ceil() as usize)
                .clamp(y0 + 1, (crop_y + crop_h).min(src_h));
            let y_cnt = (y1 - y0) as u32;

            for (dx, &(sx0, sx1)) in x_spans.iter().enumerate() {
                let sx1 = sx1.min(src_w);
                let cnt = y_cnt * (sx1 - sx0).max(1) as u32;
                let half = cnt >> 1;
                let (mut sb, mut sg, mut sr) = (0u32, 0u32, 0u32);
                for sy in y0..y1 {
                    let mut p = sy * stride + sx0 * src_ch;
                    for _ in sx0..sx1 {
                        sb += src[p] as u32;
                        sg += src[p + 1] as u32;
                        sr += src[p + 2] as u32;
                        p += src_ch;
                    }
                }
                let d = dx * 3;
                dst_row[d] = ((sb + half) / cnt) as u8;
                dst_row[d + 1] = ((sg + half) / cnt) as u8;
                dst_row[d + 2] = ((sr + half) / cnt) as u8;
            }
        });

    out
}

/// Fused RGB/BGR/BGRA -> grayscale box-area downsample for frame-diff thumbnails.
pub fn downscale_luma_core(
    src: &[u8],
    src_w: usize,
    src_h: usize,
    src_ch: usize,
    is_bgr: bool,
    dst_w: usize,
    dst_h: usize,
) -> Vec<u8> {
    let mut out = vec![0u8; dst_w * dst_h];
    if dst_w == 0 || dst_h == 0 || src_w == 0 || src_h == 0 {
        return out;
    }
    let stride = src_w * src_ch;
    let scale_x = src_w as f64 / dst_w as f64;
    let scale_y = src_h as f64 / dst_h as f64;

    let x_spans: Vec<(usize, usize)> = (0..dst_w)
        .map(|dx| {
            let x0 = (dx as f64 * scale_x).floor() as usize;
            let x1 = (((dx + 1) as f64 * scale_x).ceil() as usize).clamp(x0 + 1, src_w);
            (x0, x1)
        })
        .collect();

    let (r_off, g_off, b_off) = if is_bgr { (2, 1, 0) } else { (0, 1, 2) };

    out.par_chunks_mut(dst_w)
        .enumerate()
        .for_each(|(dy, dst_row)| {
            let y0 = (dy as f64 * scale_y).floor() as usize;
            let y1 = (((dy + 1) as f64 * scale_y).ceil() as usize).clamp(y0 + 1, src_h);
            let y_cnt = (y1 - y0) as u32;

            for (dx, &(sx0, sx1)) in x_spans.iter().enumerate() {
                let cnt = y_cnt * (sx1 - sx0).max(1) as u32;
                let mut sum: u32 = 0;
                if src_ch == 1 {
                    for sy in y0..y1 {
                        let base = sy * stride;
                        for sx in sx0..sx1 {
                            sum += src[base + sx] as u32;
                        }
                    }
                    dst_row[dx] = ((sum + (cnt >> 1)) / cnt) as u8;
                } else {
                    for sy in y0..y1 {
                        let mut p = sy * stride + sx0 * src_ch;
                        for _ in sx0..sx1 {
                            let r = src[p + r_off] as u32;
                            let g = src[p + g_off] as u32;
                            let b = src[p + b_off] as u32;
                            sum += (77 * r + 150 * g + 29 * b + 128) >> 8;
                            p += src_ch;
                        }
                    }
                    dst_row[dx] = ((sum + (cnt >> 1)) / cnt) as u8;
                }
            }
        });
    out
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn crop_resize_bgr<'py>(
    py: Python<'py>,
    buf: PyBuffer<u8>,
    src_w: usize,
    src_h: usize,
    src_ch: usize,
    crop_x: usize,
    crop_y: usize,
    crop_w: usize,
    crop_h: usize,
    dst_w: usize,
    dst_h: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    if src_ch != 3 && src_ch != 4 {
        return Err(PyValueError::new_err("src_ch must be 3 (BGR) or 4 (BGRA)."));
    }
    if crop_x + crop_w > src_w || crop_y + crop_h > src_h {
        return Err(PyValueError::new_err("Crop rectangle exceeds source image bounds."));
    }
    let expected = src_w * src_h * src_ch;
    let slice = unsafe { slice_pybuffer_u8(&buf, expected)? };
    let out = py.allow_threads(|| {
        crop_resize_bgr_core(
            slice, src_w, src_h, src_ch, crop_x, crop_y, crop_w, crop_h, dst_w, dst_h,
        )
    });
    Ok(PyBytes::new(py, &out))
}

#[pyfunction]
pub fn downscale_luma<'py>(
    py: Python<'py>,
    buf: PyBuffer<u8>,
    src_w: usize,
    src_h: usize,
    src_ch: usize,
    is_bgr: bool,
    dst_w: usize,
    dst_h: usize,
) -> PyResult<Bound<'py, PyBytes>> {
    if !matches!(src_ch, 1 | 3 | 4) {
        return Err(PyValueError::new_err("src_ch must be 1, 3, or 4."));
    }
    let expected = src_w * src_h * src_ch;
    let slice = unsafe { slice_pybuffer_u8(&buf, expected)? };
    let out = py.allow_threads(|| {
        downscale_luma_core(slice, src_w, src_h, src_ch, is_bgr, dst_w, dst_h)
    });
    Ok(PyBytes::new(py, &out))
}

#[pyfunction]
pub fn mean_abs_diff_u8(a: &[u8], b: &[u8]) -> f64 {
    if a.len() != b.len() || a.is_empty() {
        return 255.0;
    }
    let sum: u64 = a
        .iter()
        .zip(b.iter())
        .map(|(&x, &y)| x.abs_diff(y) as u64)
        .sum();
    sum as f64 / a.len() as f64
}

/// Fused crop + area-downsample to (dst_w, dst_h) BGR + max-channel absdiff threshold ratio.
/// Used by StatusMonitor (32x12) and RegionWatchDetector (48x48).
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn crop_resize_diff_ratio<'py>(
    py: Python<'py>,
    prev_small: Option<&[u8]>,
    buf: PyBuffer<u8>,
    src_w: usize,
    src_h: usize,
    src_ch: usize,
    crop_x: usize,
    crop_y: usize,
    crop_w: usize,
    crop_h: usize,
    dst_w: usize,
    dst_h: usize,
    threshold: u8,
) -> PyResult<(Bound<'py, PyBytes>, f64)> {
    if src_ch != 3 && src_ch != 4 {
        return Err(PyValueError::new_err("src_ch must be 3 or 4."));
    }
    if crop_x + crop_w > src_w || crop_y + crop_h > src_h {
        return Err(PyValueError::new_err("Crop rectangle exceeds source bounds."));
    }
    let expected = src_w * src_h * src_ch;
    let slice = unsafe { slice_pybuffer_u8(&buf, expected)? };
    let prev_owned = prev_small.map(|s| s.to_vec());

    let (sample, ratio) = py.allow_threads(move || {
        let sample = crop_resize_bgr_core(
            slice, src_w, src_h, src_ch, crop_x, crop_y, crop_w, crop_h, dst_w, dst_h,
        );
        let ratio = match prev_owned {
            Some(ref prev) if prev.len() == sample.len() && !sample.is_empty() => {
                let pixels = dst_w * dst_h;
                let mut changed = 0usize;
                for i in 0..pixels {
                    let o = i * 3;
                    let db = prev[o].abs_diff(sample[o]);
                    let dg = prev[o + 1].abs_diff(sample[o + 1]);
                    let dr = prev[o + 2].abs_diff(sample[o + 2]);
                    if db.max(dg).max(dr) >= threshold {
                        changed += 1;
                    }
                }
                changed as f64 / pixels as f64
            }
            _ => 0.0,
        };
        (sample, ratio)
    });
    Ok((PyBytes::new(py, &sample), ratio))
}
