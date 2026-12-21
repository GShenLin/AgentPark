use crate::fft2d::{next_smooth_even, FftPlan2D};
use crate::image_ops::{copy_pybuffer_u8, slice_pybuffer_u8};
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use rustfft::num_complex::Complex;
use std::time::Instant;

struct ScaleTemplate {
    w: usize,
    h: usize,
    zero_mean: Vec<f32>,
    energy: f64,
    col_spec: Vec<Complex<f32>>,
}

impl ScaleTemplate {
    fn from_patch(patch: &[u8], w: usize, h: usize, plan: &FftPlan2D) -> Self {
        let n = (w * h) as f64;
        let sum: f64 = patch.iter().map(|&v| v as f64).sum();
        let mean = sum / n;
        let mut zero_mean = Vec::with_capacity(w * h);
        let mut energy = 0.0f64;
        for &v in patch {
            let d = v as f64 - mean;
            zero_mean.push(d as f32);
            energy += d * d;
        }
        let col_spec = build_flipped_spectrum(&zero_mean, w, h, plan);
        Self {
            w,
            h,
            zero_mean,
            energy,
            col_spec,
        }
    }

    fn rebuild_spectrum(&mut self, plan: &FftPlan2D) {
        self.col_spec = build_flipped_spectrum(&self.zero_mean, self.w, self.h, plan);
    }
}

fn build_flipped_spectrum(zero_mean: &[f32], tw: usize, th: usize, plan: &FftPlan2D) -> Vec<Complex<f32>> {
    let mut padded = vec![0.0f32; plan.fft_w * plan.fft_h];
    for ty in 0..th {
        let dst_row = (th - 1 - ty) * plan.fft_w;
        let src_row = ty * tw;
        for tx in 0..tw {
            padded[dst_row + (tw - 1 - tx)] = zero_mean[src_row + tx];
        }
    }
    let mut row_spec = vec![Complex::new(0.0f32, 0.0f32); plan.fft_h * plan.spec_w];
    let mut col_spec = vec![Complex::new(0.0f32, 0.0f32); plan.spec_w * plan.fft_h];
    plan.forward_2d(&mut padded, &mut row_spec, &mut col_spec);
    col_spec
}

fn bgr_to_gray_into(src: &[u8], w: usize, _h: usize, ch: usize, dst: &mut [f32]) {
    if ch == 1 {
        for (d, &v) in dst.iter_mut().zip(src.iter()) {
            *d = v as f32;
        }
        return;
    }
    let stride = w * ch;
    dst.par_chunks_mut(w).enumerate().for_each(|(y, row)| {
        let mut p = y * stride;
        for d in row.iter_mut() {
            let b = src[p] as u32;
            let g = src[p + 1] as u32;
            let r = src[p + 2] as u32;
            *d = ((77 * r + 150 * g + 29 * b + 128) >> 8) as f32;
            p += ch;
        }
    });
}

fn fill_integrals(gray: &[f32], w: usize, h: usize, s1: &mut Vec<f64>, s2: &mut Vec<f64>) {
    let iw = w + 1;
    let total = (h + 1) * iw;
    if s1.len() != total {
        s1.resize(total, 0.0);
        s2.resize(total, 0.0);
    } else {
        s1[..iw].fill(0.0);
        s2[..iw].fill(0.0);
    }
    for y in 0..h {
        let mut row1 = 0.0f64;
        let mut row2 = 0.0f64;
        let src_row = y * w;
        let prev_row = y * iw;
        let cur_row = (y + 1) * iw;
        s1[cur_row] = 0.0;
        s2[cur_row] = 0.0;
        for x in 0..w {
            let v = gray[src_row + x] as f64;
            row1 += v;
            row2 += v * v;
            s1[cur_row + x + 1] = s1[prev_row + x + 1] + row1;
            s2[cur_row + x + 1] = s2[prev_row + x + 1] + row2;
        }
    }
}

struct WorkBuffers {
    gray: Vec<f32>,
    padded: Vec<f32>,
    row_spec: Vec<Complex<f32>>,
    img_col_spec: Vec<Complex<f32>>,
    col_prod: Vec<Complex<f32>>,
    out_real: Vec<f32>,
    s1: Vec<f64>,
    s2: Vec<f64>,
}

impl WorkBuffers {
    fn new(fft_w: usize, fft_h: usize, spec_w: usize) -> Self {
        Self {
            gray: Vec::new(),
            padded: vec![0.0; fft_w * fft_h],
            row_spec: vec![Complex::new(0.0, 0.0); fft_h * spec_w],
            img_col_spec: vec![Complex::new(0.0, 0.0); spec_w * fft_h],
            col_prod: vec![Complex::new(0.0, 0.0); spec_w * fft_h],
            out_real: vec![0.0; fft_w * fft_h],
            s1: Vec::new(),
            s2: Vec::new(),
        }
    }

    fn resize_for_plan(&mut self, plan: &FftPlan2D) {
        self.padded.resize(plan.fft_w * plan.fft_h, 0.0);
        self.row_spec.resize(plan.fft_h * plan.spec_w, Complex::new(0.0, 0.0));
        self.img_col_spec.resize(plan.spec_w * plan.fft_h, Complex::new(0.0, 0.0));
        self.col_prod.resize(plan.spec_w * plan.fft_h, Complex::new(0.0, 0.0));
        self.out_real.resize(plan.fft_w * plan.fft_h, 0.0);
    }
}

#[pyclass]
pub struct NativeNccTracker {
    score_threshold: f64,
    plan: FftPlan2D,
    templates: Vec<ScaleTemplate>,
    work: WorkBuffers,
}

#[pymethods]
impl NativeNccTracker {
    #[new]
    pub fn new(score_threshold: f64) -> Self {
        let plan = FftPlan2D::new(640, 384);
        let work = WorkBuffers::new(plan.fft_w, plan.fft_h, plan.spec_w);
        Self {
            score_threshold,
            plan,
            templates: Vec::new(),
            work,
        }
    }

    pub fn set_templates(
        &mut self,
        frame_h: usize,
        frame_w: usize,
        patches: Vec<(PyBuffer<u8>, usize, usize)>,
    ) -> PyResult<()> {
        let mut raw_patches = Vec::with_capacity(patches.len());
        let mut max_tw = 0usize;
        let mut max_th = 0usize;
        for (buf, ph, pw) in patches {
            let data = copy_pybuffer_u8(&buf, ph * pw)?;
            max_th = max_th.max(ph);
            max_tw = max_tw.max(pw);
            raw_patches.push((data, ph, pw));
        }
        let fft_w = next_smooth_even(frame_w + max_tw);
        let fft_h = next_smooth_even(frame_h + max_th);
        self.plan = FftPlan2D::new(fft_w, fft_h);
        self.work.resize_for_plan(&self.plan);
        self.templates = raw_patches
            .into_iter()
            .map(|(data, ph, pw)| ScaleTemplate::from_patch(&data, pw, ph, &self.plan))
            .collect();
        Ok(())
    }

    pub fn update(
        &mut self,
        py: Python<'_>,
        buf: PyBuffer<u8>,
        frame_h: usize,
        frame_w: usize,
        ch: usize,
        suppress_rect: Option<(i32, i32, i32, i32)>,
    ) -> PyResult<(bool, f64, f64, f64, f64, f64, f64)> {
        if self.templates.is_empty() {
            return Ok((false, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0));
        }
        if !matches!(ch, 1 | 3 | 4) {
            return Err(PyValueError::new_err("ch must be 1, 3, or 4."));
        }
        let expected = frame_h * frame_w * ch;
        let slice = unsafe { slice_pybuffer_u8(&buf, expected)? };

        let result = py.allow_threads(|| {
            let started = Instant::now();

            let max_tw = self.templates.iter().map(|t| t.w).max().unwrap_or(0);
            let max_th = self.templates.iter().map(|t| t.h).max().unwrap_or(0);
            let need_w = frame_w + max_tw;
            let need_h = frame_h + max_th;
            if need_w > self.plan.fft_w || need_h > self.plan.fft_h {
                self.plan = FftPlan2D::new(next_smooth_even(need_w), next_smooth_even(need_h));
                self.work.resize_for_plan(&self.plan);
                for t in &mut self.templates {
                    t.rebuild_spectrum(&self.plan);
                }
            }

            self.work.gray.resize(frame_w * frame_h, 0.0);
            bgr_to_gray_into(slice, frame_w, frame_h, ch, &mut self.work.gray);
            fill_integrals(&self.work.gray, frame_w, frame_h, &mut self.work.s1, &mut self.work.s2);

            let fft_w = self.plan.fft_w;
            self.work.padded.fill(0.0);
            for y in 0..frame_h {
                self.work.padded[y * fft_w..y * fft_w + frame_w]
                    .copy_from_slice(&self.work.gray[y * frame_w..(y + 1) * frame_w]);
            }
            self.plan.forward_2d(
                &mut self.work.padded,
                &mut self.work.row_spec,
                &mut self.work.img_col_spec,
            );

            let iw = frame_w + 1;
            let s1 = &self.work.s1;
            let s2 = &self.work.s2;
            let mut global_best: Option<(f64, usize, usize, usize, usize)> = None;

            for templ in &self.templates {
                if templ.h > frame_h || templ.w > frame_w || templ.energy <= 1e-6 {
                    continue;
                }
                self.plan.correlate_inverse(
                    &self.work.img_col_spec,
                    &templ.col_spec,
                    &mut self.work.col_prod,
                    &mut self.work.out_real,
                );
                let out_h = frame_h - templ.h + 1;
                let out_w = frame_w - templ.w + 1;
                let inv_n = 1.0f64 / (templ.w * templ.h) as f64;
                let corr = &self.work.out_real;

                let suppress = suppress_rect.map(|(ax0, ay0, ax1, ay1)| {
                    let ry0 = (ay0 as f64 - templ.h as f64 * 0.5).floor().max(0.0) as usize;
                    let ry1 = ((ay1 as f64 - templ.h as f64 * 0.5).round().max(0.0) as usize).min(out_h);
                    let rx0 = (ax0 as f64 - templ.w as f64 * 0.5).floor().max(0.0) as usize;
                    let rx1 = ((ax1 as f64 - templ.w as f64 * 0.5).round().max(0.0) as usize).min(out_w);
                    (rx0, ry0, rx1, ry1)
                });

                let scale_best = (0..out_h)
                    .into_par_iter()
                    .filter_map(|y| {
                        let corr_row = (y + templ.h - 1) * fft_w;
                        let r0 = y * iw;
                        let r1 = (y + templ.h) * iw;
                        let in_sup_y = suppress.map(|(_, ry0, _, ry1)| y >= ry0 && y < ry1).unwrap_or(false);
                        let mut best_s = f64::NEG_INFINITY;
                        let mut best_x = 0usize;
                        for x in 0..out_w {
                            if in_sup_y {
                                if let Some((rx0, _, rx1, _)) = suppress {
                                    if x >= rx0 && x < rx1 {
                                        continue;
                                    }
                                }
                            }
                            let x1 = x + templ.w;
                            let sum = s1[r1 + x1] - s1[r0 + x1] - s1[r1 + x] + s1[r0 + x];
                            let sum_sq = s2[r1 + x1] - s2[r0 + x1] - s2[r1 + x] + s2[r0 + x];
                            let var_i = (sum_sq - sum * sum * inv_n).max(0.0);
                            if var_i <= 1e-5 {
                                continue;
                            }
                            let num = corr[corr_row + x + templ.w - 1] as f64;
                            let score = (num / (templ.energy * var_i).sqrt()).clamp(-1.0, 1.0);
                            if score > best_s {
                                best_s = score;
                                best_x = x;
                            }
                        }
                        if best_s.is_finite() {
                            Some((best_s, best_x, y))
                        } else {
                            None
                        }
                    })
                    .reduce_with(|a, b| if a.0 >= b.0 { a } else { b });

                if let Some((score, mx, my)) = scale_best {
                    if global_best.map(|g| score > g.0).unwrap_or(true) {
                        global_best = Some((score, mx, my, templ.w, templ.h));
                    }
                }
            }

            let latency_ms = started.elapsed().as_secs_f64() * 1000.0;
            match global_best {
                Some((score, mx, my, pw, ph)) => (
                    score >= self.score_threshold,
                    score,
                    mx as f64,
                    my as f64,
                    pw as f64,
                    ph as f64,
                    latency_ms,
                ),
                None => (false, 0.0, 0.0, 0.0, 0.0, 0.0, latency_ms),
            }
        });

        Ok(result)
    }
}
