"""Static checks of the board's frontend (lib/web): no browser, no build step.

    python3 tests/test_web.py
"""
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "lib" / "web"


def read(name):
    return (WEB / name).read_text(encoding="utf-8")


def block(text, start, end):
    """From `start` up to the next `end` after it (or the end of the text)."""
    i = text.index(start)
    j = text.find(end, i + len(start))
    return text[i:j if j >= 0 else len(text)]


class Web(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js = read("app.js")
        cls.review = read("review.js")
        cls.css = read("app.css")
        cls.index = read("index.html")

    def test_scripts_parse(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        for name in ("app.js", "review.js"):
            p = subprocess.run([node, "--check", str(WEB / name)], capture_output=True, text=True)
            self.assertEqual(0, p.returncode, f"{name}: {p.stderr}")

    def test_index_loads_review_before_app(self):
        scripts = re.findall(r'<script src="([^"]+)"', self.index)
        self.assertEqual(["/vendor/preact-htm.js", "/review.js", "/app.js"], scripts)
        self.assertNotIn("mermaid", self.index, "mermaid loads on demand, not with the board")
        self.assertNotRegex(self.index, r"<script>(?!</)", "the CSP forbids inline scripts")

    def test_review_module_api(self):
        r = self.review
        self.assertIn("window.factoryReview = {", r)
        api = block(r, "window.factoryReview = {", "};")
        for name in ("Markdown", "Copy", "Findings", "Questions", "PlanReview", "STAGE", "PLAN_GATES", "fromRun"):
            self.assertRegex(api, rf"\b{name}\b", name)
        # The markdown renderer moved out of app.js; app.js takes it from review.js.
        self.assertIn("function Markdown(", r)
        self.assertNotIn("function Markdown(", self.js)
        self.assertNotIn("function Copy(", self.js)
        self.assertIn("window.factoryReview", self.js)
        # It never turns artifact text into markup, except mermaid's own sanitised SVG.
        self.assertNotIn("innerHTML", r + self.js)
        self.assertEqual(1, r.count("dangerouslySetInnerHTML"))
        self.assertNotIn("dangerouslySetInnerHTML", self.js)

    def test_review_standalone_mode(self):
        r = self.review
        boot = block(r, "if (window.FACTORY_REVIEW) {", "\n}\n")
        self.assertIn('document.getElementById("app")', boot)
        self.assertIn("PlanReview", boot)
        # Standalone files never fetch and do not depend on app.js.
        self.assertNotIn("fetch(", r)
        self.assertNotIn("EventSource", r)
        for app_only in ("prefs.", "useFeed", "model(", "COLUMNS"):
            self.assertNotIn(app_only, r, app_only)

    def test_mermaid_is_lazy_strict_and_falls_back(self):
        r = self.review
        self.assertIn('securityLevel: "strict"', r)
        self.assertIn("startOnLoad: false", r)
        self.assertRegex(r, r'theme: dark \? "dark" : "default"')
        self.assertIn('"/vendor/mermaid.min.js"', r)
        self.assertIn("mermaid.render(", r)
        load = block(r, "function loadMermaid()", "\n}\n")
        self.assertIn("window.mermaid", load)
        self.assertIn("OFFLINE", load, "a self-contained file must not fetch mermaid")
        self.assertIn("FACTORY_REVIEW", block(r, "const OFFLINE", ";"))
        diagram = block(r, "function Diagram(", "\n}\n")
        self.assertIn("<pre>${source}</pre>", diagram, "a diagram that cannot be drawn shows its source")
        md = block(r, "function Markdown(", "\n}\n")
        self.assertIn('lang === "mermaid"', md)
        self.assertIn("diagrams &&", md, "diagrams are drawn on the review page only")
        self.assertIn("diagrams=${true}", block(r, "function PlanReview(", "\n}\n"))

    def test_plan_review_page_content(self):
        page = block(self.review, "function PlanReview(", "\n}\n")
        for field in ("d.goal", "touches", "acceptance", "d.plan_review", "d.previous", "d.discovery",
                      "d.approval_command", "d.feedback_command", "Request changes", "Files expected to be touched"):
            self.assertIn(field, page + block(self.review, "function RequestChanges(", "\n}\n"), field)
        req = block(self.review, "function RequestChanges(", "\n}\n")
        self.assertIn("<textarea", req)
        self.assertIn('replace(/\\s+/g, " ")', req, "the feedback becomes one line")
        self.assertNotRegex(self.review + self.js, r"method:\s*\"POST\"", "the board stays read-only")
        diff = block(self.review, "function Diff(", "\n}\n")
        self.assertIn("<details", diff)
        for op in ("add", "del", "hunk", "context"):
            self.assertIn(op, diff)
        for cls in (".plan-review {", ".review-cols", ".review-side", ".diff .add", ".diff .del", ".diagram", ".request textarea"):
            self.assertIn(cls, self.css, cls)
        self.assertNotRegex(self.css, r"(?m)^\.review \{", "a bare .review would hit the review column's cells")

    def test_deep_links(self):
        js = self.js
        self.assertIn('route.mode === "review"', js)
        self.assertIn('h.set("mode", "review")', js)
        self.assertIn('h.set("doc", doc)', js)
        self.assertIn('h.set("epic", focus)', js)
        self.assertIn("`/api/review?repo=${card.ri}&run=${encodeURIComponent(r.id)}`", js)
        find = block(js, "function findCard(", "\n}\n")
        self.assertIn('c.kind === "run"', find)
        self.assertIn("c.data.id === id", find)
        self.assertIn("String(c.ri) === ri", find)
        self.assertIn("runs[0]", find, "falls back to the run in any repository")
        self.assertIn("findCard(cards, view.key)", block(js, "function Drawer(", "\nfunction "))
        self.assertIn("else if (review) setReview(null);", js, "Escape leaves the review page")

    def test_open_plan_buttons_and_notifications(self):
        js = self.js
        self.assertIn('new Set(["awaiting_plan_approval", "plan_stuck"])', self.review)
        for fn in ("Card", "Decision", "Drawer"):
            body = block(js, f"function {fn}(", "\nfunction ")
            self.assertTrue("OpenPlan" in body or "Open plan" in body, fn)
        notices = block(js, "function useNotices(", "\nfunction ")
        self.assertIn(".onclick", notices)
        self.assertIn("window.focus()", notices)
        self.assertIn("plan: atPlanGate(c)", notices)

    def test_models_are_shown(self):
        js = self.js
        self.assertIn("r.models || {}", js)
        self.assertIn("m.actual || m.declared", js)
        self.assertIn("roleTag(r, r.doing.who)", block(js, "function liveLine(", "\n}\n"))
        self.assertIn("tokenTip(c)", block(js, "function Line(", "\n}\n"))
        spend = block(js, "function SpendTable(", "\n}\n")
        self.assertIn("<th>Model</th>", spend)
        self.assertIn("r.model ||", spend)
        self.assertIn("sp.by_model", spend)
        self.assertIn("By model", spend)
        self.assertIn("<${Agents} r=${r} />", js)

    def test_verify_queue_refresh_and_conflicts(self):
        js = self.js
        live = block(js, "function liveLine(", "\n}\n")
        self.assertLess(live.index("verifyQueued(r)"), live.index("r.verifying.cmd"), "the queued case comes first")
        self.assertIn('"Queued for verify"', live)
        self.assertIn('refresh: "Merging the latest base"', self.review)
        self.assertIn("function refreshText(", js)
        self.assertIn("r.conflicts || []", block(js, "function model(", "\n}\n"))
        self.assertIn("ConflictChip", block(js, "function Card(", "\nfunction "))
        self.assertIn("Predicted conflicts", js)
        self.assertIn(".chip.conflict", self.css)
        self.assertIn("held_on", block(js, "function Card(", "\nfunction "))

    def test_epic_focus_switcher_replaces_chip_row(self):
        js, css = self.js, self.css
        self.assertNotIn("epic-chip", js)
        self.assertNotIn(".epic-chip", css)
        self.assertNotIn('class="epics"', js)
        sw = block(js, "function EpicSwitcher(", "\n}\n")
        for marker in ("All epics", "Find an epic", "pins.has(", "pins.set(", "b.need - a.need", "b.last - a.last",
                       '"Escape"', '"ArrowDown"', "pointerdown", 'class="meter"', "NeedBadge", "e.autopilot"):
            self.assertIn(marker, sw, marker)
        self.assertIn('usePrefSets("pins.")', js)
        self.assertIn("Focus epic ${e.title}", js)
        self.assertIn('"Show all epics"', js)
        self.assertIn("cards.filter((c) => c.epic === focused.key)", js, "focusing filters the floor")
        for cls in (".switcher", ".popover", ".erow", ".need-badge"):
            self.assertIn(cls, css, cls)

    def test_collapsible_epic_lanes(self):
        js, css = self.js, self.css
        floor = block(js, "function Floor(", "\nfunction ")
        for marker in ('class="caret"', "aria-expanded", "e.altKey ? lanes : [lane]", "Focus this epic", "Expand all",
                       "LaneSummary", 'data-folded'):
            self.assertIn(marker, floor, marker)
        self.assertIn('usePrefSets("lanes.")', js)
        summary = block(js, "function LaneSummary(", "\n}\n")
        self.assertIn("needsPerson", summary, "a folded lane still shows who needs you")
        self.assertIn("NeedBadge", summary)
        self.assertIn("Strip", summary)
        for cls in (".lane-head", ".lane-sum", '.lane[data-folded="true"]', ".segments", ".seg.you"):
            self.assertIn(cls, css, cls)

    def test_autopilot_status(self):
        js = self.js
        status = block(js, "function AutopilotStatus(", "\n}\n")
        for marker in ("Autopilot on", "Autopilot stopped", "a.errors", "last_tick", "a.alive"):
            self.assertIn(marker, status, marker)
        self.assertIn("if (repo.autopilot)", block(js, "function model(", "\n}\n"))
        epic = block(js, "function EpicDrawer(", "\n}\n")
        self.assertIn("factory epic autopilot ${epic.id} ${epic.autopilot ? \"off\" : \"on\"}", epic)
        self.assertIn(".autopilot", self.css)

    def test_new_fields_are_optional(self):
        """Replays and older dashboards send snapshots without the new fields."""
        js = self.js
        for guard in ("r.models || {}", "r.conflicts || []", "r.active_agents || []", "repo.path || repo.name",
                      "sp.by_model || []", "r.held_on || []", "typeof epic.autopilot === \"boolean\""):
            self.assertIn(guard, js, guard)

    def test_board_keeps_route_and_epic_swimlanes(self):
        """The same contract as test_factory's test_board_ui_shows_route_and_keeps_epic_swimlanes."""
        js, css = self.js, self.css
        for name in ("Card", "Runs", "Drawer"):
            body = block(js, f"function {name}(", "\nfunction ")
            self.assertIn("RouteChip", body, name)
            if name != "Card":
                self.assertIn("ParentChip", body, name)
        self.assertIn("inherited:", block(js, "const GATE = {", "};"))
        self.assertIn("inherited:", block(js, "const PATHS = {", "};"))
        clear = next(line for line in block(js, "function Track(", "\nfunction ").splitlines() if "clear = clear &&" in line)
        self.assertIn('"inherited"', clear)
        for kept in ("lanes.map((lane) =>", 'class="lane"', 'group === "epic"'):
            self.assertIn(kept, js)
        for kept in (".lane {", ".lane h3 {", ".chip.route", ".mark.inherited"):
            self.assertIn(kept, css)

    def test_mermaid_is_vendored(self):
        vendor = WEB / "vendor"
        mm = vendor / "mermaid.min.js"
        self.assertTrue(mm.is_file())
        head = mm.read_bytes()[:400].decode("utf-8", "replace")
        self.assertIn("mermaid", head)
        tail = mm.read_bytes()[-200:].decode("utf-8", "replace")
        self.assertIn('globalThis["mermaid"]', tail, "the IIFE build sets window.mermaid")
        self.assertNotIn("sourceMappingURL", mm.read_text(encoding="utf-8", errors="replace")[-300:])
        lic = (vendor / "LICENSE-mermaid.txt").read_text()
        self.assertIn("MIT License", lic)
        readme = (vendor / "README.txt").read_text()
        self.assertRegex(readme, r"mermaid\.min\.js\s+mermaid 11\.\d+\.\d+")


if __name__ == "__main__":
    unittest.main()
