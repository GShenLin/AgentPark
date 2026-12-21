use crate::geometry::{Rect, Size};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct StoredLayout {
    pub bounds: HashMap<String, Rect>,
    pub note_height: i32,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct StoreFile {
    version: u32,
    layouts: HashMap<String, StoredLayout>,
    #[serde(skip_serializing_if = "Option::is_none")]
    preferred_size: Option<Size>,
}

pub struct WindowLayoutStore {
    filename: PathBuf,
    layouts: HashMap<String, StoredLayout>,
    preferred_size: Option<Size>,
}

fn validate_rect(rect: Rect) -> Result<(), String> {
    if rect.width <= 0 || rect.height <= 0 {
        return Err("Invalid node window bounds.".to_string());
    }
    Ok(())
}

fn validate_layout(layout: &StoredLayout) -> Result<(), String> {
    if !layout.bounds.contains_key("card") || layout.note_height < 0 || layout.note_height > 248 {
        return Err("Invalid node window layout.".to_string());
    }
    for (mode, rect) in &layout.bounds {
        if mode != "card" && mode != "conversation" {
            return Err("Invalid node window bounds.".to_string());
        }
        validate_rect(*rect)?;
    }
    Ok(())
}

impl WindowLayoutStore {
    pub fn load(filename: PathBuf) -> Self {
        let mut store = Self {
            filename,
            layouts: HashMap::new(),
            preferred_size: None,
        };
        let Ok(text) = fs::read_to_string(&store.filename) else {
            return store;
        };
        let Ok(parsed) = serde_json::from_str::<StoreFile>(&text) else {
            return store;
        };
        if parsed.version != 1 {
            return store;
        }
        for (k, v) in parsed.layouts {
            if validate_layout(&v).is_ok() {
                store.layouts.insert(k, v);
            }
        }
        if let Some(size) = parsed.preferred_size {
            if size.width > 0 && size.height > 0 {
                store.preferred_size = Some(size);
            }
        }
        store
    }

    pub fn get(&self, key: &str) -> Option<StoredLayout> {
        self.layouts.get(key).cloned()
    }

    pub fn preferred_size(&self) -> Option<Size> {
        self.preferred_size
    }

    pub fn save(
        &mut self,
        key: String,
        layout: StoredLayout,
        previous_key: Option<&str>,
        preferred_size: Option<Size>,
    ) -> Result<(), String> {
        validate_layout(&layout)?;
        let next_pref = preferred_size.or(self.preferred_size);
        if let Some(size) = next_pref {
            if size.width <= 0 || size.height <= 0 {
                return Err("Invalid preferred node window size.".to_string());
            }
        }
        let mut next = self.layouts.clone();
        if let Some(prev) = previous_key {
            next.remove(prev);
        }
        next.insert(key, layout);

        if let Some(parent) = self.filename.parent() {
            fs::create_dir_all(parent).map_err(|e| e.to_string())?;
        }
        let payload = StoreFile {
            version: 1,
            layouts: next.clone(),
            preferred_size: next_pref,
        };
        let tmp = PathBuf::from(format!("{}.tmp", self.filename.display()));
        let text = serde_json::to_string(&payload).map_err(|e| e.to_string())?;
        fs::write(&tmp, text).map_err(|e| e.to_string())?;
        fs::rename(&tmp, &self.filename).map_err(|e| e.to_string())?;
        self.layouts = next;
        self.preferred_size = next_pref;
        Ok(())
    }
}
