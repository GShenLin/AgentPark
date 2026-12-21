use jieba_rs::Jieba;
use pyo3::prelude::*;
use std::sync::OnceLock;

fn jieba() -> &'static Jieba {
    static INSTANCE: OnceLock<Jieba> = OnceLock::new();
    INSTANCE.get_or_init(Jieba::new)
}

#[pyfunction]
pub fn tokenize_search(py: Python<'_>, text: &str) -> String {
    let input = text.to_owned();
    py.allow_threads(move || {
        let mut out = String::with_capacity(input.len());
        for part in jieba().cut_for_search(&input, false) {
            if part.chars().any(|c| c.is_alphanumeric()) {
                if !out.is_empty() {
                    out.push(' ');
                }
                for ch in part.chars() {
                    for lower in ch.to_lowercase() {
                        out.push(lower);
                    }
                }
            }
        }
        out
    })
}
