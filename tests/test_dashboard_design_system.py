import re
import unittest
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
SRC = DASHBOARD / "src"
DS = SRC / "design-system"
APP_COMPONENTS = DS / "css" / "app-components.css"
OWN_STYLES = [DASHBOARD / "index.html", SRC / "dashboard.css", APP_COMPONENTS, *sorted(SRC.glob("*.ts"))]
LEGACY_BRAND = re.compile(r"montserrat|googleapis|hib-|hibSetTheme|data-theme|themeBtn", re.I)


class DashboardDesignSystemTest(unittest.TestCase):
    def test_vendored_design_system_is_complete(self):
        for rel in (
            "css/tokens.css",
            "css/components.css",
            "css/app-components.css",
            "tokens/tokens.json",
            "css/futuro-perfecto.css",
            "assets/logos/shift88.png",
            "README.md",
        ):
            self.assertTrue((DS / rel).is_file(), rel)

    def test_no_legacy_brand_or_theme_switching_in_dashboard_sources(self):
        for path in OWN_STYLES:
            self.assertIsNone(LEGACY_BRAND.search(path.read_text(encoding="utf-8")), path.name)

    def test_dashboard_styles_use_tokens_only(self):
        tokens = (DS / "css" / "tokens.css").read_text(encoding="utf-8")
        defined = set(re.findall(r"(--[a-z0-9-]+)\s*:", tokens))
        for path in OWN_STYLES:
            text = path.read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b(?![^<]*>)", text) if path.suffix == ".css" else [], [], path.name)
            if path.suffix == ".css":
                self.assertEqual(re.findall(r"rgba?\(", text), [], path.name)
            used = set(re.findall(r"var\((--[a-z0-9-]+)\)", text))
            self.assertEqual(sorted(used - defined), [], path.name)

    def test_app_components_load_between_design_system_and_dashboard_css(self):
        html = (DASHBOARD / "index.html").read_text(encoding="utf-8")
        order = [html.index(name) for name in ("tokens.css", "components.css", "app-components.css", "futuro-perfecto.css", "dashboard.css")]
        self.assertEqual(order, sorted(order))

    def test_generic_components_live_in_design_system_not_dashboard_css(self):
        dashboard_css = (SRC / "dashboard.css").read_text(encoding="utf-8")
        for selector in (".tm-dialog", ".auth-card", ".pf-blocking", ".progress-bar", "\n.badge {"):
            self.assertNotIn(selector, dashboard_css)
            self.assertIn(selector, APP_COMPONENTS.read_text(encoding="utf-8"))

    def test_no_literal_font_sizes_or_inline_colors(self):
        self.assertIsNone(re.search(r"font-size:\s*[0-9.]+px", APP_COMPONENTS.read_text(encoding="utf-8")))
        self.assertNotIn('style="color', (SRC / "modals.ts").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
