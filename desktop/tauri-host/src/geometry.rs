use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub width: i32,
    pub height: i32,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
pub struct Size {
    pub width: i32,
    pub height: i32,
}

pub fn is_valid_resize_edge(edge: &str) -> bool {
    matches!(edge, "n" | "s" | "e" | "w" | "ne" | "nw" | "se" | "sw")
}

pub fn fit_bounds(bounds: Rect, area: Rect, minimum: Size) -> Rect {
    let width = bounds.width.max(minimum.width).min(area.width.max(minimum.width));
    let height = bounds.height.max(minimum.height).min(area.height.max(minimum.height));
    let max_x = area.x + (area.width - width).max(0);
    let max_y = area.y + (area.height - height).max(0);
    Rect {
        x: bounds.x.clamp(area.x, max_x),
        y: bounds.y.clamp(area.y, max_y),
        width,
        height,
    }
}

pub fn resize_bounds(start: Rect, edge: &str, dx: i32, dy: i32, minimum: Size) -> Result<Rect, String> {
    if !is_valid_resize_edge(edge) {
        return Err("Invalid window resize edge.".to_string());
    }
    let width = (start.width
        + if edge.contains('e') {
            dx
        } else if edge.contains('w') {
            -dx
        } else {
            0
        })
    .max(minimum.width);
    let height = (start.height
        + if edge.contains('s') {
            dy
        } else if edge.contains('n') {
            -dy
        } else {
            0
        })
    .max(minimum.height);

    Ok(Rect {
        x: start.x + if edge.contains('w') { start.width - width } else { 0 },
        y: start.y + if edge.contains('n') { start.height - height } else { 0 },
        width,
        height,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_fit_and_resize_bounds() {
        let area = Rect { x: 0, y: 0, width: 1920, height: 1040 };
        let min = Size { width: 240, height: 180 };
        let fitted = fit_bounds(Rect { x: -50, y: 900, width: 400, height: 300 }, area, min);
        assert_eq!(fitted, Rect { x: 0, y: 740, width: 400, height: 300 });

        let resized = resize_bounds(Rect { x: 100, y: 100, width: 300, height: 240 }, "nw", 200, 200, min).unwrap();
        assert_eq!(resized, Rect { x: 160, y: 160, width: 240, height: 180 });
    }
}
