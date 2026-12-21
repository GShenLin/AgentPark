mod color_cues;
mod fft2d;
mod image_ops;
mod jsonl_range;
mod jsonl_scanner;
mod jsonl_schema;
mod ncc_tracker;
mod tokenizer;
mod usage_scanner;
mod vector_index;
mod vector_storage;
#[cfg(windows)]
mod win32_input;

use pyo3::prelude::*;

#[pymodule]
fn _agentpark_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(image_ops::crop_resize_bgr, m)?)?;
    m.add_function(wrap_pyfunction!(image_ops::downscale_luma, m)?)?;
    m.add_function(wrap_pyfunction!(image_ops::mean_abs_diff_u8, m)?)?;
    m.add_function(wrap_pyfunction!(image_ops::crop_resize_diff_ratio, m)?)?;
    m.add_function(wrap_pyfunction!(color_cues::probe_color_region, m)?)?;
    m.add_function(wrap_pyfunction!(color_cues::threat_flash_ratio, m)?)?;
    m.add_function(wrap_pyfunction!(tokenizer::tokenize_search, m)?)?;
    m.add_function(wrap_pyfunction!(jsonl_scanner::index_messages_jsonl_incremental, m)?)?;
    m.add_function(wrap_pyfunction!(jsonl_scanner::scan_runtime_usage_lines_incremental, m)?)?;
    m.add_function(wrap_pyfunction!(usage_scanner::extract_runtime_usage_incremental, m)?)?;
    m.add_function(wrap_pyfunction!(jsonl_scanner::scan_record_ids, m)?)?;
    m.add_function(wrap_pyfunction!(jsonl_scanner::scan_jsonl_lines_for_roles, m)?)?;
    m.add_function(wrap_pyfunction!(jsonl_range::read_jsonl_tail_lines, m)?)?;
    m.add_function(wrap_pyfunction!(jsonl_range::append_jsonl_batch_rotating, m)?)?;
    m.add_class::<ncc_tracker::NativeNccTracker>()?;
    m.add_class::<vector_index::NativeVectorIndex>()?;
    #[cfg(windows)]
    {
        m.add_function(wrap_pyfunction!(win32_input::send_key_event, m)?)?;
        m.add_function(wrap_pyfunction!(win32_input::send_mouse_event, m)?)?;
        m.add_function(wrap_pyfunction!(win32_input::send_move_relative, m)?)?;
        m.add_function(wrap_pyfunction!(win32_input::send_move_cursor, m)?)?;
    }
    Ok(())
}
