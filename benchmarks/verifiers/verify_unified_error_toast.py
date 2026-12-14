from __future__ import annotations

from pathlib import Path
import re


ROOT = Path.cwd()
DESKTOP = ROOT / "webui" / "src" / "DesktopWorkspace.vue"
MOBILE = ROOT / "webui" / "src" / "mobile" / "MobileWorkspace.vue"
COMPONENTS = ROOT / "webui" / "src" / "components"


def main() -> int:
    desktop = DESKTOP.read_text(encoding="utf-8")
    mobile = MOBILE.read_text(encoding="utf-8")
    candidates: list[tuple[Path, str]] = []
    for path in COMPONENTS.glob("*.vue"):
        content = path.read_text(encoding="utf-8")
        if (
            re.search(r'role=["\']alert["\']', content)
            and re.search(r"\b5_?000\b", content)
            and ("setTimeout" in content or "window.setTimeout" in content)
        ):
            candidates.append((path, content))
    assert candidates, "No shared application error component implements role=alert and a 5000ms timeout."

    shared = []
    for path, content in candidates:
        component_name = path.stem
        if component_name in desktop and component_name in mobile:
            shared.append((path, content))
    assert shared, "Desktop and mobile do not render the same timed error component."

    path, component = shared[0]
    assert re.search(r"<button\b", component), f"{path.name} has no manual close button."
    assert re.search(r"\b(clearTimeout|window\.clearTimeout)\b", component), (
        f"{path.name} does not cancel its timer when the error changes or the component unmounts."
    )
    assert re.search(r"\bwatch\s*\(", component), (
        f"{path.name} does not restart timing when a new error arrives."
    )
    assert ".mobile-error" not in mobile, "Legacy mobile-only error rendering is still present."
    print(f"verified shared timed error component: {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
