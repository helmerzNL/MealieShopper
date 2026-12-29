"""Wat is er nieuw: de bestanden in changelog/, de route /api/whats-new en het venster na een update (static/whatsnew.js)."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["PASSKEY_AUTH_ENABLED"] = "false"

from helpers import AppTestCase  # noqa: E402

from mealieshopper import about, auth, whatsnew  # noqa: E402
from mealieshopper.app import create_app  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
JS = (ROOT / "static" / "whatsnew.js").read_text(encoding="utf-8")


def release(version, *entries, day="2026-12-29"):
    return {"version": version, "date": day, "entries": list(entries)}


def entry(kind="new", nl="Tekst", en="Text"):
    return {"type": kind, "nl": nl, "en": en}


class ChangelogFilesTest(unittest.TestCase):
    def test_every_file_is_valid(self):
        files = sorted((ROOT / "changelog").iterdir())
        self.assertTrue(files)
        for path in files:
            with self.subTest(path=path.name):
                self.assertEqual(path.suffix, ".json")
                self.assertEqual(whatsnew.problems(path.stem, json.loads(path.read_text(encoding="utf-8"))), [])

    def test_the_current_version_has_a_file(self):
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertTrue(
            (ROOT / "changelog" / f"{version}.json").is_file(),
            f"changelog/{version}.json ontbreekt: schrijf wat een gebruiker van deze versie merkt, of een lege lijst entries (zie CLAUDE.md)",
        )

    def test_every_file_has_a_heading_in_the_changelog(self):
        headings = set(re.findall(r"^## v(\d+\.\d+\.\d+)\s*$", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M))
        self.assertLessEqual({path.stem for path in (ROOT / "changelog").glob("*.json")}, headings)

    def test_the_image_carries_the_files(self):
        self.assertIn("COPY changelog ./changelog", (ROOT / "Dockerfile").read_text(encoding="utf-8"))

    def test_problems_are_found(self):
        self.assertEqual(whatsnew.problems("1.2.3", release("1.2.3", entry())), [])
        self.assertEqual(whatsnew.problems("1.2.3", release("1.2.3")), [], "niets te melden mag, als het er bewust staat")
        wrong = [
            [],
            {"version": "1.2.3", "entries": []},
            release("1.2.4", entry()),
            release("1.2.3", entry(), day="29-12-2026"),
            release("1.2.3", entry(), day=None),
            {**release("1.2.3"), "entries": "tekst"},
            release("1.2.3", "tekst"),
            release("1.2.3", entry(kind="feature")),
            release("1.2.3", {"type": "new", "nl": "Alleen Nederlands"}),
            release("1.2.3", {**entry(), "de": "Text"}),
            release("1.2.3", entry(nl="")),
            release("1.2.3", entry(en=" spatie")),
            release("1.2.3", entry(en="twee\nregels")),
            release("1.2.3", entry(nl="x" * 301)),
            release("1.2.3", entry(nl="<b>vet</b>")),
            release("1.2.3", entry(nl="**vet**")),
            release("1.2.3", entry(en="[link](https://example.com)")),
        ]
        for data in wrong:
            with self.subTest(data=data):
                self.assertTrue(whatsnew.problems("1.2.3", data))


class RouteTest(AppTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "changelog"
        self.folder.mkdir()
        self.write(release("1.9.0", entry("fix", "Negen", "Nine")))
        self.write(release("1.10.0", entry("new", "Tien", "Ten"), entry("improved", "Beter", "Better")))
        self.write(release("1.10.1"))
        self.write(release("1.11.0", entry("new", "Elf", "Eleven")))
        patches = (
            mock.patch.object(whatsnew, "DIRECTORY", self.folder),
            mock.patch.dict(os.environ, {"MEALIESHOPPER_VERSION": "1.10.1", "MEALIESHOPPER_DATA_DIR": self.tmp.name}),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        for module in (whatsnew, about):
            module.reset()
            self.addCleanup(module.reset)
        self.client = self.client_for(create_app())

    def write(self, data):
        (self.folder / f"{data['version']}.json").write_text(json.dumps(data), encoding="utf-8")

    async def versions(self, query=""):
        response = await self.client.get(f"/api/whats-new{query}")
        self.assertEqual(response.status_code, 200)
        return [item["version"] for item in response.get_json()["versions"]]

    async def test_newest_first_without_unreleased_or_empty_versions(self):
        response = await self.client.get("/api/whats-new")
        data = response.get_json()
        self.assertEqual(data["current"], "1.10.1")
        self.assertEqual([item["version"] for item in data["versions"]], ["1.10.0", "1.9.0"])
        self.assertEqual(data["versions"][0]["entries"], [{"type": "new", "text": "Tien"}, {"type": "improved", "text": "Beter"}])
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    async def test_since_and_limit(self):
        self.assertEqual(await self.versions("?since=1.9.0"), ["1.10.0"])
        self.assertEqual(await self.versions("?since=1.10.1"), [])
        self.assertEqual(await self.versions("?limit=1"), ["1.10.0"])
        for ignored in ("?since=onzin", "?since=1.9", f"?since={'9' * 5000}.0.0", "?limit=0", "?limit=-1", "?limit=veel"):
            with self.subTest(query=ignored[:20]):
                self.assertEqual(await self.versions(ignored), ["1.10.0", "1.9.0"])

    async def test_the_text_follows_the_language(self):
        response = await self.client.get("/api/whats-new?limit=1", headers={"Cookie": "ms_lang=en"})
        self.assertEqual(response.get_json()["versions"][0]["entries"][0]["text"], "Ten")

    async def test_a_broken_file_is_skipped_with_a_warning(self):
        (self.folder / "1.8.0.json").write_text("{", encoding="utf-8")
        (self.folder / "1.7.0.json").write_text(json.dumps(release("1.6.0", entry())), encoding="utf-8")
        with self.assertLogs("mealieshopper.whatsnew", "WARNING") as logged:
            self.assertEqual(await self.versions(), ["1.10.0", "1.9.0"])
        self.assertEqual(len(logged.output), 2)

    async def test_no_folder_is_an_empty_list(self):
        with mock.patch.object(whatsnew, "DIRECTORY", self.folder / "bestaat-niet"):
            self.assertEqual(await self.versions(), [])


class AccessTest(unittest.TestCase):
    def test_signed_in_users_only_but_not_just_the_administrator(self):
        self.assertFalse(auth._is_public_path("/api/whats-new"))
        self.assertFalse(auth.admin_only("/api/whats-new"))


PAGE = r"""
const store = new Map(Object.entries(SEEN));
let storage = true;
const localStorage = {
  getItem: (key) => { if (!storage) throw new Error("geen opslag"); return store.get(key) ?? null; },
  setItem: (key, value) => { if (!storage) throw new Error("geen opslag"); store.set(key, value); },
};
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.text = ""; this.listeners = {}; this.open = false; }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text; }
  set innerHTML(value) { throw new Error("geen HTML"); }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  showModal() { this.open = true; shown += 1; }
  close() { this.open = false; }
  focus() {}
  flat() { return [`${this.tag}:${this.text}`, ...this.children.flatMap((child) => child.flat())]; }
}
let shown = 0;
let other = false;
let onboarding = false;
let failing = false;
const log = [];
const toasts = [];
const elements = {};
const $ = (id) => (elements[id] ??= new Element(id));
const button = new Element("button");
const document = {
  createElement: (tag) => new Element(tag),
  querySelector: () => (other ? {} : null),
  querySelectorAll: () => [button],
};
const I18N = { locale: () => "nl-NL" };
const t = (key, params = {}) => [key, ...Object.values(params)].join(" ");
const toast = (text, type = "success") => toasts.push([text, type]);
const onboardingVisible = () => onboarding;
let answer = { current: "2.0.0", versions: [{ version: "2.0.0", date: "2026-12-29", entries: [{ type: "fix", text: "<b>Opgelost</b>" }, { type: "new", text: "Nieuw" }] }] };
async function jsonFetch(url) { log.push(url); if (failing) throw new Error("offline"); return answer; }
const result = () => console.log(JSON.stringify({ shown, log, toasts, seen: store.get("ms_whatsnew_seen") ?? null, title: $("#whatsnew-title").text, body: $("#whatsnew-body").flat().slice(1) }));
"""


@unittest.skipUnless(shutil.which("node"), "Node is niet geïnstalleerd")
class PopupTest(unittest.TestCase):
    def run_page(self, scenario, seen=None):
        page = PAGE.replace("SEEN", json.dumps({"ms_whatsnew_seen": seen} if seen else {}), 1)
        script = f"{page}\n{JS}\n(async () => {{\n{scenario}\nresult();\n}})();"
        done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_after_an_update_it_shows_once_what_changed_since(self):
        page = self.run_page("await startWhatsNew(); await startWhatsNew();", seen="1.9.0")
        self.assertEqual(page["log"], ["/api/whats-new?since=1.9.0"])
        self.assertEqual((page["shown"], page["seen"]), (1, "2.0.0"))
        self.assertEqual(page["title"], "whatsnew.title_after v2.0.0")
        # Nieuw voor Opgelost, en de tekst staat er letterlijk in.
        self.assertEqual(
            page["body"],
            [
                "section:",
                "h4:v2.0.0",
                "span: · 29 december 2026",
                "h5:whatsnew.new",
                "ul:",
                "li:Nieuw",
                "h5:whatsnew.fix",
                "ul:",
                "li:<b>Opgelost</b>",
            ],
        )

    def test_the_same_version_does_not_show_again(self):
        page = self.run_page("answer.versions = []; await startWhatsNew();", seen="2.0.0")
        self.assertEqual((page["shown"], page["seen"]), (0, "2.0.0"))

    def test_a_new_browser_gets_only_the_running_version(self):
        page = self.run_page("await startWhatsNew();")
        self.assertEqual((page["log"], page["shown"]), (["/api/whats-new?limit=1"], 1))
        older = self.run_page('answer.current = "2.0.1"; await startWhatsNew();')
        self.assertEqual((older["shown"], older["seen"]), (0, "2.0.1"), "over 2.0.1 is niets geschreven: geen oudere versie tonen")

    def test_a_new_installation_sees_nothing(self):
        page = self.run_page("onboarding = true; await startWhatsNew();")
        self.assertEqual((page["shown"], page["seen"]), (0, "2.0.0"))

    def test_nothing_without_a_server_storage_or_real_version(self):
        for scenario in ("failing = true;", "storage = false;", 'answer.current = "dev";'):
            with self.subTest(scenario=scenario):
                page = self.run_page(f"{scenario} await startWhatsNew();")
                self.assertEqual((page["shown"], page["seen"], page["toasts"]), (0, None, []))

    def test_it_waits_for_another_dialog(self):
        page = self.run_page("""whatsNew.waitMs = 5; other = true;
const start = startWhatsNew();
await new Promise((resolve) => setTimeout(resolve, 30));
if (shown || store.has("ms_whatsnew_seen")) throw new Error("te vroeg");
other = false; await start;""")
        self.assertEqual(page["shown"], 1)

    def test_the_button_shows_everything_or_says_why_not(self):
        page = self.run_page("await button.listeners.click({ currentTarget: button });")
        self.assertEqual((page["log"], page["shown"], page["title"], page["seen"]), (["/api/whats-new"], 1, "whatsnew.title", None))
        page = self.run_page("""answer.versions = []; await button.listeners.click({ currentTarget: button });
failing = true; await button.listeners.click({ currentTarget: button });""")
        self.assertEqual(page["shown"], 0)
        self.assertEqual(page["toasts"], [["whatsnew.none", "success"], ["whatsnew.failed offline", "error"]])

    def test_the_page_has_the_dialog_and_both_buttons(self):
        self.assertIn('id="whatsnew-dialog"', HTML)
        self.assertIn("whatsnew.js", HTML)
        self.assertEqual(HTML.count("data-whatsnew-open"), 2)


if __name__ == "__main__":
    unittest.main()
