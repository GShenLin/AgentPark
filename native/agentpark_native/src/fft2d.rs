use rayon::prelude::*;
use realfft::{ComplexToReal, RealFftPlanner, RealToComplex};
use rustfft::{num_complex::Complex, Fft, FftPlanner};
use std::sync::Arc;

pub fn next_smooth_even(n: usize) -> usize {
    let mut v = n.max(16);
    if v % 2 != 0 {
        v += 1;
    }
    loop {
        let mut x = v;
        for f in [2, 3, 5] {
            while x % f == 0 {
                x /= f;
            }
        }
        if x == 1 {
            return v;
        }
        v += 2;
    }
}

pub struct FftPlan2D {
    pub fft_w: usize,
    pub fft_h: usize,
    pub spec_w: usize,
    r2c_row: Arc<dyn RealToComplex<f32>>,
    c2r_row: Arc<dyn ComplexToReal<f32>>,
    fwd_col: Arc<dyn Fft<f32>>,
    inv_col: Arc<dyn Fft<f32>>,
}

impl FftPlan2D {
    pub fn new(fft_w: usize, fft_h: usize) -> Self {
        let mut real_planner = RealFftPlanner::<f32>::new();
        let r2c_row = real_planner.plan_fft_forward(fft_w);
        let c2r_row = real_planner.plan_fft_inverse(fft_w);
        let mut complex_planner = FftPlanner::<f32>::new();
        let fwd_col = complex_planner.plan_fft_forward(fft_h);
        let inv_col = complex_planner.plan_fft_inverse(fft_h);
        Self {
            fft_w,
            fft_h,
            spec_w: fft_w / 2 + 1,
            r2c_row,
            c2r_row,
            fwd_col,
            inv_col,
        }
    }

    /// Forward 2D real-to-complex FFT using reusable per-thread scratch buffers.
    pub fn forward_2d(
        &self,
        real_buf: &mut [f32],
        row_spec: &mut [Complex<f32>],
        col_spec: &mut [Complex<f32>],
    ) {
        let fft_w = self.fft_w;
        let fft_h = self.fft_h;
        let spec_w = self.spec_w;

        real_buf
            .par_chunks_mut(fft_w)
            .zip(row_spec.par_chunks_mut(spec_w))
            .for_each_init(
                || self.r2c_row.make_scratch_vec(),
                |scratch, (in_row, out_row)| {
                    let _ = self.r2c_row.process_with_scratch(in_row, out_row, scratch);
                },
            );

        let col_scratch_len = self.fwd_col.get_inplace_scratch_len();
        let row_spec_ref: &[Complex<f32>] = row_spec;
        col_spec
            .par_chunks_mut(fft_h)
            .enumerate()
            .for_each_init(
                || vec![Complex::new(0.0f32, 0.0f32); col_scratch_len],
                |scratch, (x, col)| {
                    for y in 0..fft_h {
                        col[y] = row_spec_ref[y * spec_w + x];
                    }
                    self.fwd_col.process_with_scratch(col, scratch);
                },
            );
    }

    /// Multiply image spectrum by flipped template spectrum and run parallel inverse 2D FFT.
    pub fn correlate_inverse(
        &self,
        img_col_spec: &[Complex<f32>],
        templ_col_spec: &[Complex<f32>],
        col_prod: &mut [Complex<f32>],
        out_real: &mut [f32],
    ) {
        let fft_w = self.fft_w;
        let fft_h = self.fft_h;
        let spec_w = self.spec_w;
        let col_scratch_len = self.inv_col.get_inplace_scratch_len();

        col_prod
            .par_chunks_mut(fft_h)
            .enumerate()
            .for_each_init(
                || vec![Complex::new(0.0f32, 0.0f32); col_scratch_len],
                |scratch, (x, col)| {
                    let base = x * fft_h;
                    let a = &img_col_spec[base..base + fft_h];
                    let b = &templ_col_spec[base..base + fft_h];
                    for y in 0..fft_h {
                        col[y] = a[y] * b[y];
                    }
                    self.inv_col.process_with_scratch(col, scratch);
                },
            );

        let col_prod_ref: &[Complex<f32>] = col_prod;
        let inv_scale = 1.0f32 / (fft_w * fft_h) as f32;
        out_real
            .par_chunks_mut(fft_w)
            .enumerate()
            .for_each_init(
                || {
                    (
                        vec![Complex::new(0.0f32, 0.0f32); spec_w],
                        self.c2r_row.make_scratch_vec(),
                    )
                },
                |(row_buf, scratch), (y, dst)| {
                    for x in 0..spec_w {
                        row_buf[x] = col_prod_ref[x * fft_h + y];
                    }
                    row_buf[0].im = 0.0;
                    row_buf[spec_w - 1].im = 0.0;
                    let _ = self.c2r_row.process_with_scratch(row_buf, dst, scratch);
                    for v in dst.iter_mut() {
                        *v *= inv_scale;
                    }
                },
            );
    }
}
