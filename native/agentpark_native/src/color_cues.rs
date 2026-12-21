use crate::image_ops::{crop_resize_bgr_core, slice_pybuffer_u8};
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;

/// 16-bit fixed-point reciprocal LUT: RECIP[d] = round((60 << 16) / d) for d in 1..255.
const fn build_h_recip_lut() -> [u32; 256] {
    let mut lut = [0u32; 256];
    let mut d = 1usize;
    while d < 256 {
        lut[d] = ((60u32 << 16) + (d as u32 >> 1)) / d as u32;
        d += 1;
    }
    lut
}

const fn build_s_recip_lut() -> [u32; 256] {
    let mut lut = [0u32; 256];
    let mut v = 1usize;
    while v < 256 {
        lut[v] = ((255u32 << 16) + (v as u32 >> 1)) / v as u32;
        v += 1;
    }
    lut
}

static H_RECIP: [u32; 256] = build_h_recip_lut();
static S_RECIP: [u32; 256] = build_s_recip_lut();

/// Division-free, branch-pruned exact OpenCV BGR->HSV match check.
/// Checks V first, then S via LUT multiply, and only computes H when V & S pass.
#[inline(always)]
fn pixel_matches_cue(
    b: u8,
    g: u8,
    r: u8,
    hue: i32,
    tolerance: i32,
    min_s: u8,
    max_s: u8,
    min_v: u8,
    max_v: u8,
) -> (bool, u8) {
    let v = b.max(g).max(r);
    if v < min_v || v > max_v {
        return (false, v);
    }
    let m = b.min(g).min(r);
    let delta = v - m;
    let s = if v == 0 {
        0u8
    } else {
        (((delta as u32 * S_RECIP[v as usize]) + 32768) >> 16) as u8
    };
    if s < min_s || s > max_s {
        return (false, v);
    }
    if tolerance >= 180 {
        return (true, v);
    }
    let h_cv: i32 = if delta == 0 {
        0
    } else {
        let rec = H_RECIP[delta as usize] as i32;
        let h_deg = if v == r {
            let diff = g as i32 - b as i32;
            (diff * rec + if diff >= 0 { 32768 } else { -32768 }) >> 16
        } else if v == g {
            let diff = b as i32 - r as i32;
            120 + ((diff * rec + if diff >= 0 { 32768 } else { -32768 }) >> 16)
        } else {
            let diff = r as i32 - g as i32;
            240 + ((diff * rec + if diff >= 0 { 32768 } else { -32768 }) >> 16)
        };
        let h_pos = if h_deg < 0 { h_deg + 360 } else { h_deg };
        ((h_pos + 1) >> 1) % 180
    };
    let dh = (h_cv * 2 - hue).abs();
    let dist = dh.min(360 - dh);
    (dist <= tolerance, v)
}

#[inline(always)]
fn pixel_is_hot_flash(b: u8, g: u8, r: u8) -> bool {
    let v = b.max(g).max(r);
    if v < 190 {
        return false;
    }
    let m = b.min(g).min(r);
    let delta = v - m;
    let s = (((delta as u32 * S_RECIP[v as usize]) + 32768) >> 16) as u8;
    if s < 165 || delta == 0 {
        return false;
    }
    let rec = H_RECIP[delta as usize] as i32;
    let h_deg = if v == r {
        let diff = g as i32 - b as i32;
        (diff * rec + if diff >= 0 { 32768 } else { -32768 }) >> 16
    } else if v == g {
        let diff = b as i32 - r as i32;
        120 + ((diff * rec + if diff >= 0 { 32768 } else { -32768 }) >> 16)
    } else {
        let diff = r as i32 - g as i32;
        240 + ((diff * rec + if diff >= 0 { 32768 } else { -32768 }) >> 16)
    };
    let h_pos = if h_deg < 0 { h_deg + 360 } else { h_deg };
    let h_cv = ((h_pos + 1) >> 1) % 180;
    h_cv <= 28 || h_cv >= 165
}

/// Fused zero-division, parallel BGR -> HSV color probe for ColorOnsets.
#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn probe_color_region(
    py: Python<'_>,
    buf: PyBuffer<u8>,
    img_w: usize,
    img_h: usize,
    ch: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
    hue: i32,
    tolerance: i32,
    min_s: u8,
    max_s: u8,
    min_v: u8,
    max_v: u8,
    pattern: &str,
    radius: usize,
    compute_centroid: bool,
) -> PyResult<(f64, Option<(f64, f64)>)> {
    if ch != 3 && ch != 4 {
        return Err(PyValueError::new_err("ch must be 3 or 4."));
    }
    if x1 <= x0 || y1 <= y0 || x1 > img_w || y1 > img_h {
        return Err(PyValueError::new_err("Invalid probe crop coordinates."));
    }
    let expected = img_w * img_h * ch;
    let slice = unsafe { slice_pybuffer_u8(&buf, expected)? };
    let pat = pattern.to_string();

    let result = py.allow_threads(move || {
        let rw = x1 - x0;
        let rh = y1 - y0;
        let stride = img_w * ch;

        match pat.as_str() {
            "area" => {
                let (count, sum_x, sum_y) = if rw * rh >= 16_384 {
                    (0..rh)
                        .into_par_iter()
                        .map(|y| {
                            let mut c = 0u64;
                            let mut sx = 0u64;
                            let mut sy = 0u64;
                            let mut p = (y0 + y) * stride + x0 * ch;
                            for x in 0..rw {
                                let (hit, _) = pixel_matches_cue(
                                    slice[p],
                                    slice[p + 1],
                                    slice[p + 2],
                                    hue,
                                    tolerance,
                                    min_s,
                                    max_s,
                                    min_v,
                                    max_v,
                                );
                                if hit {
                                    c += 1;
                                    if compute_centroid {
                                        sx += x as u64;
                                        sy += y as u64;
                                    }
                                }
                                p += ch;
                            }
                            (c, sx, sy)
                        })
                        .reduce(|| (0, 0, 0), |a, b| (a.0 + b.0, a.1 + b.1, a.2 + b.2))
                } else {
                    let mut c = 0u64;
                    let mut sx = 0u64;
                    let mut sy = 0u64;
                    for y in 0..rh {
                        let mut p = (y0 + y) * stride + x0 * ch;
                        for x in 0..rw {
                            let (hit, _) = pixel_matches_cue(
                                slice[p],
                                slice[p + 1],
                                slice[p + 2],
                                hue,
                                tolerance,
                                min_s,
                                max_s,
                                min_v,
                                max_v,
                            );
                            if hit {
                                c += 1;
                                if compute_centroid {
                                    sx += x as u64;
                                    sy += y as u64;
                                }
                            }
                            p += ch;
                        }
                    }
                    (c, sx, sy)
                };
                let frac = count as f64 / (rw * rh) as f64;
                let centroid = if compute_centroid && count > 0 {
                    Some((
                        (sum_x as f64 / count as f64 + 0.5) / rw as f64,
                        (sum_y as f64 / count as f64 + 0.5) / rh as f64,
                    ))
                } else {
                    None
                };
                (frac, centroid)
            }
            "left_bar" => {
                let mut max_len: usize = 0;
                for y in 0..rh {
                    let mut p = (y0 + y) * stride + x0 * ch;
                    let mut run = 0usize;
                    for _ in 0..rw {
                        let (hit, _) = pixel_matches_cue(
                            slice[p],
                            slice[p + 1],
                            slice[p + 2],
                            hue,
                            tolerance,
                            min_s,
                            max_s,
                            min_v,
                            max_v,
                        );
                        if hit {
                            run += 1;
                        } else {
                            break;
                        }
                        p += ch;
                    }
                    if run > max_len {
                        max_len = run;
                    }
                }
                (max_len as f64 / rw as f64, None)
            }
            "horizontal" | "vertical" => {
                let transpose = pat == "vertical";
                let (h_eff, w_eff) = if transpose { (rw, rh) } else { (rh, rw) };
                let r = radius.min((h_eff.saturating_sub(1)) / 2);
                if r == 0 {
                    return (0.0, None);
                }
                let mut vals = vec![0u8; h_eff * w_eff];
                let mut mask = vec![false; h_eff * w_eff];
                for y in 0..rh {
                    let mut p = (y0 + y) * stride + x0 * ch;
                    for x in 0..rw {
                        let (hit, v) = pixel_matches_cue(
                            slice[p],
                            slice[p + 1],
                            slice[p + 2],
                            hue,
                            tolerance,
                            min_s,
                            max_s,
                            min_v,
                            max_v,
                        );
                        let idx = if transpose { x * w_eff + y } else { y * w_eff + x };
                        vals[idx] = v;
                        mask[idx] = hit;
                        p += ch;
                    }
                }
                let mut max_row_mean = 0.0f64;
                for row in r..(h_eff - r) {
                    let cur = row * w_eff;
                    let up = (row - r) * w_eff;
                    let dn = (row + r) * w_eff;
                    let mut hits = 0usize;
                    for col in 0..w_eff {
                        if mask[cur + col] {
                            let flank = vals[up + col].max(vals[dn + col]) as i16;
                            if vals[cur + col] as i16 - flank >= 24 {
                                hits += 1;
                            }
                        }
                    }
                    let mean = hits as f64 / w_eff as f64;
                    if mean > max_row_mean {
                        max_row_mean = mean;
                    }
                }
                (max_row_mean, None)
            }
            _ => (0.0, None),
        }
    });

    Ok(result)
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn threat_flash_ratio(
    py: Python<'_>,
    buf: PyBuffer<u8>,
    img_w: usize,
    img_h: usize,
    ch: usize,
    x0: usize,
    y0: usize,
    x1: usize,
    y1: usize,
) -> PyResult<f64> {
    if ch != 3 && ch != 4 {
        return Err(PyValueError::new_err("ch must be 3 or 4."));
    }
    if x1 <= x0 || y1 <= y0 || x1 > img_w || y1 > img_h {
        return Ok(0.0);
    }
    let expected = img_w * img_h * ch;
    let slice = unsafe { slice_pybuffer_u8(&buf, expected)? };

    let ratio = py.allow_threads(move || {
        let small = crop_resize_bgr_core(slice, img_w, img_h, ch, x0, y0, x1 - x0, y1 - y0, 64, 64);
        let mut hot = 0usize;
        for chunk in small.chunks_exact(3) {
            if pixel_is_hot_flash(chunk[0], chunk[1], chunk[2]) {
                hot += 1;
            }
        }
        hot as f64 / (64.0 * 64.0)
    });
    Ok(ratio)
}
