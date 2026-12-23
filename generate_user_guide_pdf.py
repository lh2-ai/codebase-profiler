#!/usr/bin/env python3
"""Generate a client-facing PDF setup guide for Codebase Profiler."""

from __future__ import annotations

from pathlib import Path

from fpdf import FPDF


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "USER_GUIDE.pdf"


class GuidePDF(FPDF):
    def header(self) -> None:
        self.set_font("Helvetica", "B", 10)
        self.set_text_color(90, 100, 120)
        self.cell(0, 8, "LH2 Codebase Profiler | Client Setup Guide", align="R", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def footer(self) -> None:
        self.set_y(-15)
        self.set_font("Helvetica", "I", 9)
        self.set_text_color(120, 120, 120)
        self.cell(0, 10, f"Page {self.page_no()}", align="C")

    def section_title(self, title: str) -> None:
        self.ln(4)
        self.set_x(self.l_margin)
        self.set_font("Helvetica", "B", 14)
        self.set_text_color(23, 32, 51)
        self.multi_cell(0, 8, title, new_x="LMARGIN", new_y="NEXT")
        self.ln(2)

    def sub_title(self, title: str) -> None:
        self.ln(2)
        self.set_x(self.l_margin)
        self.set_font("Helvetica", "B", 11)
        self.set_text_color(29, 78, 216)
        self.multi_cell(0, 7, title, new_x="LMARGIN", new_y="NEXT")
        self.ln(1)

    def branch_title(self, title: str) -> None:
        self.ln(3)
        self.set_x(self.l_margin)
        self.set_font("Helvetica", "B", 12)
        self.set_text_color(180, 83, 9)
        self.multi_cell(0, 7, title, new_x="LMARGIN", new_y="NEXT")
        self.ln(1)

    def body(self, text: str) -> None:
        self.set_x(self.l_margin)
        self.set_font("Helvetica", "", 10)
        self.set_text_color(40, 40, 40)
        self.multi_cell(0, 5.5, text, new_x="LMARGIN", new_y="NEXT")
        self.ln(1)

    def bullet(self, text: str) -> None:
        self.set_x(self.l_margin)
        self.set_font("Helvetica", "", 10)
        self.set_text_color(40, 40, 40)
        self.multi_cell(0, 5.5, f"- {text}", new_x="LMARGIN", new_y="NEXT")

    def numbered(self, number: int, text: str) -> None:
        self.set_x(self.l_margin)
        self.set_font("Helvetica", "", 10)
        self.set_text_color(40, 40, 40)
        self.multi_cell(0, 5.5, f"{number}. {text}", new_x="LMARGIN", new_y="NEXT")

    def code_line(self, text: str) -> None:
        self.set_x(self.l_margin)
        self.set_font("Courier", "", 9)
        self.set_fill_color(245, 247, 251)
        self.set_text_color(20, 20, 20)
        self.multi_cell(0, 6, f"  {text}", fill=True, new_x="LMARGIN", new_y="NEXT")
        self.ln(1)


def build_pdf() -> None:
    pdf = GuidePDF()
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()

    pdf.set_font("Helvetica", "B", 22)
    pdf.set_text_color(23, 32, 51)
    pdf.set_x(pdf.l_margin)
    pdf.multi_cell(0, 10, "LH2 Codebase Profiler", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 13)
    pdf.set_text_color(83, 96, 120)
    pdf.multi_cell(0, 8, "Client setup guide", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.body(
        "This document explains how to run the LH2 Codebase Profiler on your own computer. "
        "The tool creates a summary spreadsheet and a zip file of repository metadata. "
        "It does not store full source code in the output."
    )
    pdf.body("Tool download: https://github.com/lh2-tech/codebase-profiler")

    pdf.section_title("Before you start: what you need")
    pdf.bullet("A Windows or Mac computer where you can install Docker Desktop.")
    pdf.bullet("Repositories on GitHub, GitLab or Bitbucket Cloud.")
    pdf.bullet("A read-only access token for that platform (Step 3 explains which one).")
    pdf.ln(1)
    pdf.body(
        "The website walks you through numbered steps and highlights the next button to press "
        "in yellow. Mercurial, Perforce, Plastic SCM and Subversion are also supported; see "
        "README.md in the tool folder for those."
    )

    pdf.section_title("Step 1 - Install Docker Desktop")
    pdf.sub_title("Windows")
    pdf.numbered(1, "Open your web browser and go to https://www.docker.com/products/docker-desktop/")
    pdf.numbered(2, "Download Docker Desktop for Windows and install it.")
    pdf.numbered(3, "Restart your computer if the installer asks you to.")
    pdf.numbered(4, "Open Docker Desktop from the Start menu and wait until it shows Running.")
    pdf.sub_title("Mac")
    pdf.numbered(1, "Open your web browser and go to https://www.docker.com/products/docker-desktop/")
    pdf.numbered(2, "Download Docker Desktop for Mac and install it.")
    pdf.numbered(3, "Open Docker Desktop from Applications and wait until it shows Running.")

    pdf.section_title("Step 2 - Download the tool")
    pdf.sub_title("2A. Open a command window")
    pdf.body("Windows: press the Windows key, type cmd, and open Command Prompt.")
    pdf.body("Mac: press Command + Space, type Terminal, and open Terminal.")
    pdf.sub_title("2B. Go to the folder where you want the tool to live")
    pdf.body(
        "Example: your Documents folder. Type the command for your system, then press Enter."
    )
    pdf.body("Windows example:")
    pdf.code_line("cd %USERPROFILE%\\Documents")
    pdf.body("Mac example:")
    pdf.code_line("cd ~/Documents")
    pdf.sub_title("2C. Download the tool")
    pdf.code_line("git clone https://github.com/lh2-tech/codebase-profiler.git")
    pdf.sub_title("2D. Open the tool folder (important)")
    pdf.body("After cloning, you must go inside the new codebase-profiler folder:")
    pdf.body("Windows:")
    pdf.code_line("cd codebase-profiler")
    pdf.body("Mac:")
    pdf.code_line("cd codebase-profiler")
    pdf.body(
        "Tip (Windows): in File Explorer, open Documents, double-click codebase-profiler, "
        "click the address bar at the top, copy the full path (for example "
        "C:\\Users\\YourName\\Documents\\codebase-profiler), then in Command Prompt type "
        "cd , paste the path, and press Enter."
    )
    pdf.body(
        "Tip (Mac): in Finder, open Documents, right-click codebase-profiler, choose "
        "Get Info, and copy the Where path. In Terminal type cd , paste the path, press Enter."
    )
    pdf.body(
        "If git is not installed: install Git from https://git-scm.com/download/win (Windows) "
        "or https://git-scm.com/download/mac (Mac), then repeat this step."
    )

    pdf.section_title("Step 3 - Get your access token")
    pdf.body("Create a token on your platform with read-only access. The tool never writes anything.")
    pdf.sub_title("GitHub")
    pdf.bullet("Classic personal access token (starts with ghp_).")
    pdf.bullet("Scopes: repo and read:org.")
    pdf.sub_title("GitLab")
    pdf.bullet("Classic personal access token (starts with glpat-). Fine-grained tokens do not work.")
    pdf.bullet("Scopes: read_api and read_repository. Your role on the group must be Reporter or higher.")
    pdf.sub_title("Bitbucket Cloud")
    pdf.bullet("Atlassian API token (starts with ATATT), or a workspace / repository access token.")
    pdf.bullet("Scopes: read:repository:bitbucket and read:pullrequest:bitbucket.")
    pdf.bullet("For an API token you also need your Atlassian account email.")
    pdf.ln(1)
    pdf.body(
        "Keep the token ready to paste into the website in Step 5. A pasted token is held in memory "
        "for that run only. It is never written to disk, to the logs or to the output zip."
    )

    pdf.branch_title("Optional - keep the token in a file instead of pasting it")
    pdf.body("Skip this if you are happy to paste the token each time. Do it before Step 4.")
    pdf.numbered(1, "In the codebase-profiler folder, create a new folder named secrets.")
    pdf.numbered(2, "Copy the file tokens.example into the secrets folder.")
    pdf.numbered(3, "Rename the copy to tokens (remove .example). It must be a file, not a folder.")
    pdf.numbered(4, "Open secrets/tokens with Notepad (Windows) or TextEdit (Mac).")
    pdf.numbered(5, "Replace the example values with your real token. Example:")
    pdf.code_line("github-data-token=ghp_YOUR_GITHUB_TOKEN")
    pdf.code_line("gitlab_token=glpat-YOUR_GITLAB_TOKEN")
    pdf.numbered(6, "Save and close the file. Do not email or share this file.")
    pdf.body(
        "The text before the equals sign is the token key. In the website you type that key, "
        "exactly as written here, under Use the tokens file instead."
    )

    pdf.section_title("Step 4 - Start the application")
    pdf.body("You must be inside the codebase-profiler folder in your command window.")
    pdf.body("If you are not sure, run:")
    pdf.body("Windows:")
    pdf.code_line("cd %USERPROFILE%\\Documents\\codebase-profiler")
    pdf.body("Mac:")
    pdf.code_line("cd ~/Documents/codebase-profiler")
    pdf.body("Adjust the path if you saved the tool somewhere else.")
    pdf.numbered(1, "Confirm Docker Desktop is running.")
    pdf.numbered(2, "In the command window, run:")
    pdf.code_line("docker compose up --build")
    pdf.numbered(3, "Wait until the window shows the app is running. Leave this window open.")
    pdf.numbered(4, "Open a web browser and go to:")
    pdf.code_line("http://localhost:8766")
    pdf.body("To stop later: press Ctrl+C in the command window, then run docker compose down")

    pdf.section_title("Step 5 - Run an analysis in the website")
    pdf.body("Work down the page. The step you are on has a yellow outline, and finished steps show a tick.")
    pdf.sub_title("1. Where are the repositories?")
    pdf.body("Hosted platform is already selected. Leave it as it is.")
    pdf.sub_title("2. Connect your account")
    pdf.numbered(1, "Click the card for your platform: GitHub, GitLab or Bitbucket.")
    pdf.numbered(2, "Paste your token into the token box.")
    pdf.numbered(3, "GitHub and GitLab: click Check token and wait for the green line Token works.")
    pdf.numbered(4, "Bitbucket: also type your Atlassian email if you use an API token.")
    pdf.body(
        "Using the tokens file from Step 3: leave the token box empty, click Use the tokens file "
        "instead, type your token key, then click Check token."
    )
    pdf.body("Self-hosted GitLab: type its full address in GitLab host first, for example https://gitlab.example.com")
    pdf.sub_title("3. Choose an organisation, group or workspace")
    pdf.numbered(1, "GitHub and GitLab: click one of the organisations or groups in the list.")
    pdf.numbered(
        2,
        "If the one you need is not listed, click Everything this token can access. "
        "It lists every repository the token can reach, including direct invites.",
    )
    pdf.numbered(3, "Bitbucket: type the workspace name (the part after bitbucket.org/) and click Load repositories.")
    pdf.sub_title("4. Repositories to include")
    pdf.numbered(1, "Wait for the repository list to appear.")
    pdf.numbered(2, "Tick the repositories you want. Use the search box to find them in a long list.")
    pdf.numbered(3, "To include the whole organisation, group or workspace, leave every box unticked.")
    pdf.body(
        "The line under the list always says what will be analysed, for example 2 of 30 selected. "
        "After Everything this token can access you must tick repositories, or tick "
        "Analyse every accessible repository."
    )
    pdf.sub_title("5. Run options")
    pdf.body(
        "Leave these as they are for a first run. To continue a run that was interrupted, choose it "
        "under Resume previous run."
    )
    pdf.sub_title("6. Start")
    pdf.numbered(1, "Click Analyse codebases. The page moves down to the Analysis section.")
    pdf.numbered(2, "Keep the browser tab open until the Analysis status shows Completed.")

    pdf.section_title("Step 6 - Collect your results")
    pdf.body("The buttons are in the Analysis section at the bottom of the page.")
    pdf.bullet("Click Download summary for the spreadsheet.")
    pdf.bullet("Click Download archive zip for the full package.")
    pdf.bullet("Both can also be downloaded while a run is still going; they then hold the repositories finished so far.")
    pdf.bullet("Files are also saved on your computer here:")
    pdf.body("Windows: codebase-profiler\\outputs\\raw-extracts")
    pdf.body("Mac: codebase-profiler/outputs/raw-extracts")
    pdf.body(
        "To open that folder: in File Explorer or Finder, go to the codebase-profiler folder "
        "you downloaded, then open outputs, then raw-extracts."
    )

    pdf.section_title("Step 7 - Common issues")
    pdf.bullet("Browser page does not open: confirm Docker Desktop is running. Try http://127.0.0.1:8766")
    pdf.bullet("Check token shows a red message: the token is wrong, expired or missing a scope from Step 3.")
    pdf.bullet("Token works but no organisations are listed: click Everything this token can access.")
    pdf.bullet("Missing key in tokens file: the key typed in the website must match the file exactly.")
    pdf.bullet("tokens file not found: it must be at secrets/tokens, be a file not a folder, and exist before Step 4.")
    pdf.bullet("The run stopped or the computer restarted: choose it under Resume previous run and start again.")
    pdf.bullet("Some repositories failed: timeouts and network errors are retried automatically at the end of the run.")
    pdf.bullet("Anything else: click Download support logs and send that zip. It contains no tokens.")
    pdf.bullet("Command window says folder not found: run cd again with the correct full path.")

    pdf.section_title("Quick checklist")
    for item in [
        "Docker Desktop is running",
        "I downloaded codebase-profiler and opened that folder in my command window",
        "I have a read-only token with the scopes from Step 3",
        "I ran docker compose up --build",
        "I opened http://localhost:8766 in my browser",
        "I chose my platform, pasted the token and clicked Check token",
        "I chose an organisation, group or workspace and saw the repository list",
        "I clicked Analyse codebases and waited for Completed",
        "I downloaded the summary and zip",
    ]:
        pdf.bullet(f"[ ] {item}")

    pdf.ln(3)
    pdf.body("Support: https://github.com/lh2-tech/codebase-profiler")
    pdf.body("LH2: https://www.lh2.ai")

    pdf.output(str(OUTPUT))
    print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
    build_pdf()
