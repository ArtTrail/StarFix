"""
Builds docs/StarFix_User_Guide.pdf from Views/UserGuideView.axaml, the in-app User Guide itself,
so the PDF and Help -> User Guide can never say different things:

    python tools/build_userguide_pdf.py

The guide's TextBlocks become HTML (section headings, sub-headings, numbered/bulleted steps,
command-line examples), screenshots from docs/images are placed in their sections, and the page
is printed to PDF with Microsoft Edge (or Chrome) in headless mode. The Contents entries and the
References' web links stay clickable in the PDF. Same look as the VariLab / FITS Calibrator PDFs.

Screenshots are rendered headlessly from the real app (not captured from a live desktop); re-render
them when the UI changes, then run this script.
"""
import html, pathlib, re, shutil, subprocess, sys, tempfile
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
XAML = ROOT / "Views" / "UserGuideView.axaml"
IMAGES = ROOT / "docs" / "images"
OUT = ROOT / "docs" / "StarFix_User_Guide.pdf"
NS = "{https://github.com/avaloniaui}"
XNAME = "{http://schemas.microsoft.com/winfx/2006/xaml}Name"
BROWSERS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe"]

# Screenshots: section number -> [(image, caption, paragraphs of the section to place it after)]
FIGURES = {
    1: [("main-window.png", "The main window after solving one M 15 frame: the Solve panel on the left, "
                            "the full plate-solve summary in the Results panel on the right.", 1)],
    2: [("settings.png", "Settings: Overwrite existing files, Fit lens distortion (SIP), the default "
                         "search radius, Batch performance and the Gaia catalog folder.", 2)],
    3: [("batch-solve.png", "Batch Solve after a 12-frame M 15 run: one line per file with matched stars, "
                            "RMS and solve time, and the total at the end.", 1)],
    5: [("main-after-batch.png", "Each batch result also appears as a card in the main window's Results panel.", 1)],
    8: [("diagnostics.png", "Tools → Diagnostics: the session log, here after a single solve and a batch.", None)],
}


def version():
    m = re.search(r'Version\s*=\s*"([\d.]+)"', (ROOT / "AppVersion.cs").read_text(encoding="utf-8-sig"))
    return m.group(1) if m else ""


def linkify(text):
    t = html.escape(text)
    t = re.sub(r"(https?://[^\s<>&]+[^\s<>&.,;:)])",
               lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', t)
    # Keep command-line flags (--sip, -spd) whole: never break a line after their dashes.
    return re.sub(r"(?<![\w/-])(--?[a-z][\w-]*)", r'<span style="white-space:nowrap">\1</span>', t)


def figure(name, caption):
    p = IMAGES / name
    if not p.exists():
        sys.exit(f"Missing screenshot {p}")
    return (f'<figure><img src="{p.resolve().as_uri()}" alt="{html.escape(caption)}">'
            f'<figcaption>{html.escape(caption)}</figcaption></figure>')


CSS = """
@page { size: Letter; margin: 0.75in 0.7in; }
body { font-family: Arial, Helvetica, sans-serif; font-size: 10pt; line-height: 1.4; color: #1d2330; }
h1 { font-size: 22pt; color: #2e3440; border-bottom: 3px solid #5e81ac; padding-bottom: 4pt; margin-top: 0; }
h2 { font-size: 15pt; color: #2e3440; border-bottom: 1px solid #c8ced8; padding-bottom: 2pt; margin-top: 18pt;
     break-after: avoid; break-before: page; }
h3 { font-size: 11.5pt; color: #3b4252; margin: 12pt 0 4pt 0; break-after: avoid; }
h4 { font-size: 10.5pt; color: #3b4252; margin: 10pt 0 4pt 0; break-after: avoid; }
p { margin: 0 0 7pt 0; orphans: 3; widows: 3; }
p.step { margin: 0 0 4pt 0; padding-left: 1.4em; text-indent: -1.4em; }
p.ref { margin: 0 0 5pt 0; padding-left: 2.2em; text-indent: -2.2em; font-size: 9pt; }
a { color: #3a5f8f; text-decoration: none; }
pre { background: #eef1f5; padding: 6pt 8pt; border-radius: 3px; font-family: Consolas, monospace; font-size: 8.5pt;
      white-space: pre-wrap; margin: 0 0 7pt 0; break-inside: avoid; }
figure { margin: 8pt 0 10pt 0; break-inside: avoid; text-align: center; }
figure img { max-width: 100%; max-height: 4.6in; border: 1px solid #c8ced8; }
figcaption { font-size: 8.5pt; color: #4c566a; font-style: italic; margin-top: 3pt; }
.toc { break-after: page; }
.toc h2 { break-before: auto; }
.toc p { margin: 0 0 4pt 0; font-size: 11pt; }
.cover { text-align: center; margin-top: 1.6in; break-after: page; }
.cover img.logo { width: 1.6in; height: 1.6in; }
.cover .title { font-size: 34pt; font-weight: bold; color: #2e3440; margin-top: 14pt; }
.cover .sub { font-size: 14pt; color: #4c566a; margin-top: 10pt; }
.cover .meta { margin: 1.9in auto 0 auto; width: 5.2in; font-size: 11pt; color: #33394a; line-height: 1.6; }
.cover .meta .small { font-size: 9pt; color: #4c566a; margin-top: 6pt; line-height: 1.4; }
"""


def build_body():
    root = ET.parse(XAML).getroot()
    panel = next(e for e in root.iter() if e.get(XNAME) == "ContentPanel")
    toc, parts = [], []
    section, para = 0, 0
    pending = []                      # figures still to place in the current section

    def flush_figures(final=False):
        nonlocal pending
        keep = []
        for name, cap, after in pending:
            if final or (after is not None and para >= after):
                parts.append(figure(name, cap))
            else:
                keep.append((name, cap, after))
        pending = keep

    for el in panel:
        tag = el.tag.replace(NS, "")
        if tag != "TextBlock":
            continue                   # the in-app Contents buttons and spacer; the PDF builds its own
        text = el.get("Text", "")
        cls = el.get("Classes", "")
        if cls == "h2":
            if text == "Contents":
                continue
            flush_figures(final=True)
            section += 1
            para = 0
            anchor = f"section{section}"
            toc.append(f'<p><a href="#{anchor}">{html.escape(text)}</a></p>')
            parts.append(f'<h2 id="{anchor}">{html.escape(text)}</h2>')
            pending = list(FIGURES.get(section, []))
            continue
        weight = el.get("FontWeight", "")
        if "Consolas" in el.get("FontFamily", ""):
            parts.append(f"<pre>{html.escape(text)}</pre>")
        elif weight == "Bold":
            parts.append(f"<h3>{html.escape(text)}</h3>")
        elif weight == "SemiBold":
            parts.append(f"<h4>{html.escape(text)}</h4>")
        elif re.match(r"\[\d+\] ", text):
            parts.append(f'<p class="ref">{linkify(text)}</p>')
        elif re.match(r"(\d+\. |• )", text):
            parts.append(f'<p class="step">{linkify(text)}</p>')
        else:
            parts.append(f"<p>{linkify(text)}</p>")
            para += 1
            flush_figures()
    flush_figures(final=True)
    return toc, parts


def main():
    ver = version()
    toc, parts = build_body()
    logo = (ROOT / "Assets" / "StarFix_logo.png").resolve().as_uri()
    cover = (f'<div class="cover"><img class="logo" src="{logo}" alt="StarFix logo">'
             f'<div class="title">StarFix User Guide</div>'
             f'<div class="sub">Version {ver}</div>'
             f'<div class="sub" style="font-size:10pt">Plate solving via Gaia DR3 + astroalign</div>'
             f'<div class="meta"><div><b>Author:</b> Art Trail</div>'
             f'<div><b>License:</b> MIT License — Copyright © 2026 Art Trail</div>'
             f'<div class="small">Free to use, copy, modify and distribute, provided the copyright and license notice are kept. '
             f'Provided “as is”, without warranty of any kind. Full text: the LICENSE file installed with StarFix, or '
             f'<a href="https://github.com/ArtTrail/StarFix/blob/main/LICENSE">github.com/ArtTrail/StarFix/blob/main/LICENSE</a>.</div>'
             f'<div class="small">Star positions from ESA Gaia DR3; star-pattern matching by astroalign; '
             f'FITS I/O, WCS fitting and star detection by astropy and photutils.</div></div></div>')
    toc_html = '<div class="toc"><h2>Contents</h2>' + "".join(toc) + "</div>"
    page_html = (f'<!doctype html><html><head><meta charset="utf-8"><title>StarFix User Guide {ver}</title>'
                 f'<style>{CSS}</style></head><body>{cover}{toc_html}{"".join(parts)}</body></html>')

    browser = next((b for b in BROWSERS if pathlib.Path(b).exists()), None)
    if browser is None:
        sys.exit("No Edge or Chrome found to print the PDF.")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="sf_guide_"))
    try:
        page = tmp / "guide.html"
        page.write_text(page_html, encoding="utf-8")
        pdf = tmp / "guide.pdf"
        # Separate throw-away profile so the user's own browser session is never touched.
        subprocess.run([browser, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                        "--allow-file-access-from-files",
                        f"--user-data-dir={tmp / 'profile'}", f"--print-to-pdf={pdf}", page.as_uri()],
                       check=True, timeout=180, capture_output=True)
        if not pdf.exists() or pdf.stat().st_size < 10000:
            sys.exit("PDF was not produced.")
        shutil.copyfile(pdf, OUT)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size / 1024:.0f} KB, version {ver}, {len(toc)} sections)")


if __name__ == "__main__":
    main()
