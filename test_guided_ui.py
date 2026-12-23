#!/usr/bin/env python3
"""The guided page is a presentation change only: what the form submits and what the browser asks the server
stay exactly as they were, and the guided controls (source order, platform cards, token check) are present."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import extract_ui

# Every field the form submitted before the guided layout. ``selected_repos`` is added by the page script.
SUBMITTED_FIELDS = {
    "bitbucket_email", "bitbucket_email_name", "bitbucket_token", "bitbucket_token_name", "bitbucket_workspace",
    "csrf_token", "github_accessible", "github_org", "github_token", "github_token_name", "gitlab_accessible",
    "gitlab_group", "gitlab_host", "gitlab_token", "gitlab_token_name", "hosted_platform", "llm_enabled",
    "manual_repos", "mode", "openai_key", "p4_fingerprint", "p4_password", "p4_port", "p4_tree_source", "p4_user",
    "plastic_password", "plastic_server", "plastic_tree_source", "plastic_user", "resume_run_dir", "svn_password",
    "svn_tree_source", "svn_url", "svn_user", "workers",
}

# Element ids the page script and the status polling rely on.
KEPT_IDS = {
    "artifact-paths", "bitbucket-fields", "bitbucket-workspace", "clear-repos", "csv-preview", "download-live-log",
    "download-partial-summary", "download-partial-zip", "download-support-logs", "extract-form", "form-error",
    "github-accessible", "github-fields", "github-org-select", "github-token-feedback", "gitlab-accessible",
    "gitlab-fields", "gitlab-group-select", "gitlab-host", "gitlab-token-feedback", "hg-fields", "hosted-fields",
    "hosted-platform", "llm-enabled", "llm-fields", "load-bitbucket-repos", "load-hg-repos", "load-p4-paths",
    "load-plastic-repos", "load-svn-paths", "log", "manual-repos", "manual-repos-help", "manual-repos-label",
    "manual-repos-wrap", "offline-llm-warning", "p4-fields", "p4-local-note", "p4-port", "p4-tree-source", "p4-user",
    "plastic-fields", "plastic-local-note", "plastic-server", "plastic-tree-source", "plastic-user", "progress-bar",
    "progress-label", "progress-wrap", "refresh-resumable", "repo-picker", "repo-picker-wrap", "repo-search",
    "repo-search-count", "repo-selection-help", "repo-selection-label", "results", "resume-card", "resume-run-dir",
    "run-meta", "select-all-repos", "start", "status", "svn-fields", "svn-local-note", "svn-tree-source", "svn-url",
    "svn-user", "toast-tray",
}

# Buttons the guided flow replaces: the token check lists organisations, the organisation list offers
# "everything this token can access", the search box filters as you type, and downloads live in one place.
REMOVED_IDS = {
    "load-github-orgs", "load-gitlab-groups", "load-github-accessible", "load-gitlab-accessible", "search-repos",
    "reset-repo-search", "download-summary", "download-zip",
}

SERVER_PATHS = {
    "/start", "/status", "/resumable", "/summary", "/discover/local", "/discover/p4", "/discover/svn",
    "/discover/plastic", "/discover/orgs", "/discover/repos", "/discover/accessible-repos", "/download/summary",
    "/download/zip", "/download/live-log", "/download/support-logs",
}


def _parts() -> tuple[str, str]:
    page = extract_ui.page()
    markup, _, rest = page.partition("<script>")
    return markup, rest.rpartition("</script>")[0]


class SubmittedFormIsUnchangedTests(unittest.TestCase):
    def test_form_submits_exactly_the_same_fields(self) -> None:
        markup, _ = _parts()
        form = markup[markup.index("<form") : markup.index("</form>")]
        self.assertEqual(set(re.findall(r'\bname="([^"]+)"', form)), SUBMITTED_FIELDS)

    def test_no_field_is_declared_twice_except_the_mode_radios(self) -> None:
        markup, _ = _parts()
        names = re.findall(r'\bname="([^"]+)"', markup[markup.index("<form") : markup.index("</form>")])
        repeated = {n for n in names if names.count(n) > 1}
        self.assertEqual(repeated, {"mode"})
        self.assertEqual(names.count("mode"), 5)

    def test_defaults_sent_with_an_untouched_form(self) -> None:
        markup, _ = _parts()
        for name, value in (
            ("github_token_name", "data-lh2-github-token"),
            ("gitlab_token_name", "gitlab_token"),
            ("bitbucket_token_name", "bitbucket_token"),
            ("bitbucket_email_name", "bitbucket_email"),
            ("workers", "4"),
        ):
            tag = re.search(r'<input[^>]*\bname="%s"[^>]*>' % name, markup)
            self.assertIsNotNone(tag, name)
            self.assertIn('value="%s"' % value, tag.group(0), name)
        for select, first in (
            ("svn_tree_source", "export"), ("plastic_tree_source", "download"), ("p4_tree_source", "download"),
            ("hosted_platform", "github"), ("resume_run_dir", ""),
        ):
            block = re.search(r'<select[^>]*\bname="%s"[^>]*>\s*<option value="([^"]*)"' % select, markup)
            self.assertIsNotNone(block, select)
            self.assertEqual(block.group(1), first, select)

    def test_ids_the_script_relies_on_are_kept_and_unique(self) -> None:
        markup, _ = _parts()
        ids = re.findall(r'\bid="([^"]+)"', markup)
        self.assertEqual(KEPT_IDS - set(ids), set())
        self.assertEqual({i for i in ids if ids.count(i) > 1}, set())

    def test_script_talks_to_the_same_server_paths(self) -> None:
        _, script = _parts()
        used = set(re.findall(r"'(/(?:start|status|resumable|summary|discover/[a-z0-9-]+|download/[a-z-]+))[?']", script))
        self.assertEqual(used, SERVER_PATHS)


class GuidedFlowTests(unittest.TestCase):
    def test_hosted_platform_is_the_first_source_and_preselected(self) -> None:
        markup, _ = _parts()
        radios = re.findall(r'<input type="radio" name="mode" value="([a-z0-9]+)"( checked)?', markup)
        self.assertEqual(radios[0], ("hosted", " checked"))
        self.assertEqual([c for _, c in radios[1:]], ["", "", "", ""])

    def test_platform_is_chosen_with_cards_backed_by_the_original_select(self) -> None:
        markup, _ = _parts()
        self.assertEqual(re.findall(r'data-platform="([a-z]+)"', markup), ["github", "gitlab", "bitbucket"])
        self.assertRegex(markup, r'<select id="hosted-platform" name="hosted_platform" hidden>')

    def test_token_check_replaces_the_load_buttons(self) -> None:
        markup, script = _parts()
        ids = set(re.findall(r'\bid="([^"]+)"', markup))
        self.assertLessEqual({"check-github-token", "check-gitlab-token", "org-list"}, ids)
        self.assertEqual(REMOVED_IDS & ids, set())
        for gone in REMOVED_IDS:
            self.assertNotIn("#" + gone + "'", script)

    def test_steps_run_source_connect_target_repositories_options_then_the_action(self) -> None:
        markup, _ = _parts()
        order = [markup.index('id="%s"' % i) for i in (
            "step-source", "step-connect", "step-target", "step-repos", "step-options", "start", "step-analysis",
        )]
        self.assertEqual(order, sorted(order))
        self.assertIn("Analyse codebases", markup)

    def test_page_script_is_valid_javascript(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        _, script = _parts()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "page.js"
            path.write_text(script, encoding="utf-8")
            proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
