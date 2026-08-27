#!/usr/bin/env python3
"""
Clinical report and Krona plot generation for the Anderson Clinical Metataxonomic Pipeline.
Matches the format of METACSF001-whole genome metagenomic-withlogo-07-08-2024.pdf

Patient metadata is fetched from the Google Sheet. Krona plots are auto-generated per sample.
"""
import base64
import csv
import io
import json
import math
import os
import re
import statistics
import subprocess
import tempfile
import urllib.request
from datetime import datetime
from pathlib import Path

# ─────────────────────────────────────────────────────────────
# Google Sheet configuration
# ─────────────────────────────────────────────────────────────

SHEET_ID  = "1tEv4vSQ_yVxZhH9_7YvUglKJL4S4Cx5eT8M-fO8m3Mg"
SHEET_GID = "0"
SHEET_URL = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/export?format=csv&gid={SHEET_GID}"

# Column names in the sheet (row 2 after the year header row)
COL_SAMPLE_NAME   = "Sample Name"
COL_SAMPLE_TYPE   = "Sample type"
COL_SAMPLE_ID     = "SAMPLE ID"
COL_ANDERSON_ID   = "Anderson ID"
COL_RECEIVED_DATE = "Raw Data Received date"
COL_REPORT_DATE   = "Report released "   # note trailing space in sheet header
COL_BILLED_FOR    = "BILLED FOR"


def fetch_sheet_rows():
    """
    Download the Google Sheet as CSV and return a list of dicts.
    The sheet has a year header on row 1; actual column headers are on row 2.
    Returns [] on any network/parse failure.
    """
    try:
        req = urllib.request.Request(SHEET_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            content = resp.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(content))
        # Skip the year header row — find the real header by checking the first row
        rows = list(reader)
        # The real header row contains "Sample Name"; if first row is the year skip it
        if rows and COL_SAMPLE_NAME not in rows[0]:
            # Re-read skipping first line
            lines = content.splitlines()
            reader2 = csv.DictReader(io.StringIO("\n".join(lines[1:])))
            rows = list(reader2)
        return rows
    except Exception:
        return []


def find_sheet_row(sample_name, sheet_rows):
    """
    Find the first row whose Sample Name fuzzy-matches sample_name.
    Tries: exact → case-insensitive → contains.
    """
    if not sample_name or not sheet_rows:
        return {}
    name_clean = sample_name.strip().lower()
    for row in sheet_rows:
        cell = str(row.get(COL_SAMPLE_NAME, "") or "").strip()
        if cell.lower() == name_clean:
            return row
    for row in sheet_rows:
        cell = str(row.get(COL_SAMPLE_NAME, "") or "").strip().lower()
        if name_clean in cell or cell in name_clean:
            return row
    return {}


# ─────────────────────────────────────────────────────────────
# Embedded images (loaded once at import)
# ─────────────────────────────────────────────────────────────

def _b64(path):
    try:
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode()
    except OSError:
        return ""

_DOCX_MEDIA = Path("/tmp/template_extracted/word/media")
_HEADER_B64 = _b64(_DOCX_MEDIA / "IMG_IM14_0JbYYrpOLQIVBs9v4S9jrzDb5KmG1Q91.JPEG")
_FOOTER_B64 = _b64(_DOCX_MEDIA / "IMG_IM15_ImagesMerged_ch2YsZWfzq7a4Vr9qjbsECkJNSnrnIgN.PNG")

if not _HEADER_B64:
    for _c in sorted(_DOCX_MEDIA.glob("IMG_IM14_*.JPEG")):
        _HEADER_B64 = _b64(_c)
        if _HEADER_B64: break
if not _FOOTER_B64:
    for _c in sorted(_DOCX_MEDIA.glob("IMG_IM15_*.PNG")):
        _FOOTER_B64 = _b64(_c)
        if _FOOTER_B64: break

_STATIC = Path(__file__).parent / "static"
_SIG1_B64 = _b64(_STATIC / "sig1.png")
_SIG2_B64 = _b64(_STATIC / "sig2.png")
_SIG3_B64 = _b64(_STATIC / "sig3.png")


def _header_html():
    if _HEADER_B64:
        return f'<img src="data:image/jpeg;base64,{_HEADER_B64}" class="pg-header-img" alt="Anderson Clinical Genetics">'
    return '<div class="pg-header-fallback">Anderson Clinical Genetics | No 26, Rajarathinam Street, Kilpauk, Chennai - 600 010.</div>'


def _footer_html(page_num, total_pages):
    bar = (f'<img src="data:image/png;base64,{_FOOTER_B64}" class="pg-footer-img" alt="">'
           if _FOOTER_B64
           else '<div class="pg-footer-fallback">Anderson Clinical Genetics is a division of Anderson Diagnostics and Labs</div>')
    return f'<div class="pg-footer">{bar}<div class="pg-page-num">Page {page_num} of {total_pages}</div></div>'


def _sig_img(b64, alt):
    if b64:
        return f'<img src="data:image/png;base64,{b64}" class="sig-img" alt="{alt}">'
    return '<div class="sig-line-blank"></div>'


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────

def _display(sample):
    return re.sub(r"_L\d+$", "", sample)

def _esc(s):
    return (str(s or "")
            .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))

def _val(v):
    return _esc(v) if str(v or "").strip() else "&mdash;"


# ─────────────────────────────────────────────────────────────
# Data loaders
# ─────────────────────────────────────────────────────────────

def load_host_contamination(work_dir):
    tsv = Path(work_dir) / "host_contamination.tsv"
    result = {}
    if not tsv.exists():
        return result
    with open(tsv, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            try:
                result[row["Sample"]] = {
                    "total": int(row.get("Total_Reads") or 0),
                    "host":  int(row.get("Mapped_to_Host") or 0),
                    "pct":   float(row.get("Percent_Host") or 0),
                }
            except (ValueError, KeyError):
                pass
    return result


def load_fastp_stats(work_dir, sample):
    path = Path(work_dir) / "fastp_out" / f"{sample}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("summary", {})
    except (json.JSONDecodeError, OSError):
        return None


def load_fastp_detail(work_dir, sample):
    """Per-read (R1/R2) stats for the Appendix sequence attributes table."""
    path = Path(work_dir) / "fastp_out" / f"{sample}.json"
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None

    def _stats(r):
        bases  = r.get("total_bases", 1) or 1
        q20    = r.get("q20_bases", 0)
        q30    = r.get("q30_bases", 0)
        reads  = r.get("total_reads", 0)
        gc_pct = round(statistics.mean(r["content_curves"]["GC"]) * 100, 2) if "content_curves" in r else 0.0
        mean_q = round(statistics.mean(r["quality_curves"]["mean"]), 2)     if "quality_curves" in r else 0.0
        mean_len = round(bases / reads, 1) if reads else 0.0
        return {
            "reads":    reads,
            "mean_q":   mean_q,
            "gc":       gc_pct,
            "q_lt10":   0.0,
            "q_10_20":  round((bases - q20) / bases * 100, 2),
            "q_20_30":  round((q20  - q30)  / bases * 100, 2),
            "q_gt30":   round(q30  / bases * 100, 2),
            "bases_mb": round(bases / 1_000_000, 2),
            "mean_len": mean_len,
        }

    try:
        return {"r1": _stats(d["read1_before_filtering"]),
                "r2": _stats(d["read2_before_filtering"])}
    except (KeyError, ZeroDivisionError):
        return None


def load_emu_tsv(work_dir, sample):
    out_dir = Path(work_dir) / "emu_output" / sample
    tsvs    = sorted(out_dir.glob("*_rel-abundance.tsv"))
    if not tsvs:
        return []
    rows = []
    with open(tsvs[0], newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh, delimiter="\t"):
            try:
                row["_abund"] = float(row.get("abundance") or 0)
            except ValueError:
                row["_abund"] = 0.0
            rows.append(row)
    rows.sort(key=lambda r: r["_abund"], reverse=True)
    return rows


# ─────────────────────────────────────────────────────────────
# Krona generation
# ─────────────────────────────────────────────────────────────

def _make_krona_lines(emu_rows, total_reads):
    lines = []
    scale = max(total_reads, 10_000)
    for row in emu_rows:
        abund = row.get("_abund", 0)
        count = max(1, round(abund * scale))
        taxonomy = [
            row.get("superkingdom") or "",
            row.get("phylum")       or "",
            row.get("class")        or "",
            row.get("order")        or "",
            row.get("family")       or "",
            row.get("genus")        or "",
            row.get("species")      or "",
        ]
        lines.append("\t".join([str(count)] + taxonomy))
    return lines


def generate_krona_for_sample(work_dir, sample, pipeline_env):
    work_dir  = Path(work_dir)
    emu_rows  = load_emu_tsv(work_dir, sample)
    if not emu_rows:
        return None
    hc          = load_host_contamination(work_dir)
    total_reads = hc.get(sample, {}).get("total", 10_000)
    krona_lines = _make_krona_lines(emu_rows, total_reads)
    reports_dir = work_dir / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".tsv", delete=False, encoding="utf-8") as tmp:
        tmp.write("\n".join(krona_lines))
        tmp_path = tmp.name

    out_html  = reports_dir / f"krona_{sample}.html"
    krona_cmd = pipeline_env.get("KRONA_CMD", "ktImportText")
    try:
        subprocess.run(
            [krona_cmd, tmp_path, "-o", str(out_html), "-n", _display(sample)],
            check=True, capture_output=True, text=True, env=pipeline_env,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return out_html if out_html.exists() else None


# ─────────────────────────────────────────────────────────────
# HTML building blocks
# ─────────────────────────────────────────────────────────────

def _info_row(label, value, label2=None, value2=None):
    v1 = _val(value)
    if label2 is not None:
        v2 = _val(value2)
        return (f"<tr><td class='il'>{_esc(label)}</td><td class='ic'>:</td>"
                f"<td class='iv'>{v1}</td>"
                f"<td class='il'>{_esc(label2)}</td><td class='ic'>:</td>"
                f"<td class='iv'>{v2}</td></tr>")
    return (f"<tr><td class='il'>{_esc(label)}</td><td class='ic'>:</td>"
            f"<td class='iv' colspan='4'>{v1}</td></tr>")


def _section_head(title):
    return f'<h2 class="sec-head">{_esc(title)}</h2><hr class="sec-hr">'


def _seq_attr_table(sample_display, detail):
    """Appendix table — matches PDF 'Sequence data attributes' layout."""
    if not detail:
        return f"<p class='na'>QC data not available for {_esc(sample_display)}.</p>"
    r1, r2 = detail["r1"], detail["r2"]

    def row(label, k, fmt=str):
        return (f"<tr><td class='sa-label'>{_esc(label)}</td>"
                f"<td class='sa-val'>{fmt(r1[k])}</td>"
                f"<td class='sa-val'>{fmt(r2[k])}</td></tr>")

    return f"""
<table class="sa-table">
  <tbody>
    <tr class="sa-sample-row">
      <td colspan="2" class="sa-sample-label">SAMPLE NAME</td>
      <td class="sa-sample-name">{_esc(sample_display.upper())}</td>
    </tr>
    <tr class="sa-run-header"><td colspan="3" class="sa-run-label">RUN</td></tr>
    <tr class="sa-orient-header">
      <td class="sa-label"></td>
      <td class="sa-col-head">R1</td>
      <td class="sa-col-head">R2</td>
    </tr>
    {row("Mean Read Quality (Phred score)", "mean_q")}
    {row("Number of reads", "reads", lambda v: f"{int(v):,}")}
    {row("% GC", "gc")}
    {row("% Q &lt; 10", "q_lt10")}
    {row("% Q 10-20", "q_10_20")}
    {row("% Q 20-30", "q_20_30")}
    {row("% Q &gt; 30", "q_gt30")}
    {row("Number of bases (MB)", "bases_mb")}
    {row("Mean read length (bp)", "mean_len")}
  </tbody>
</table>"""


def _results_box(sample_list, work_dir, job_id):
    """
    Results section: top detected organisms per sample + Krona links.
    Mirrors the demo PDF result box style.
    """
    threshold = 0.005  # 0.5% minimum to list
    all_html  = ""

    for sample in sample_list:
        emu   = load_emu_tsv(work_dir, sample)
        disp  = _display(sample)
        above = [r for r in emu if r.get("_abund", 0) >= threshold]

        krona_file = Path(work_dir) / "reports" / f"krona_{sample}.html"
        krona_link = ""
        if krona_file.exists():
            rel = f"results/reports/krona_{sample}.html"
            krona_link = (f'<a class="krona-link" '
                          f'href="/download/jobs/{job_id}/file?path={rel}" target="_blank">'
                          f'&#127758; Open Interactive Krona Chart &rarr;</a>')

        if not above:
            all_html += f"""
<p class="res-sample-lbl"><strong>{_esc(disp)}</strong></p>
<div class="result-box">
  <span class="result-none">No significant microorganisms detected above threshold in this sample</span>
</div>
{krona_link}"""
        else:
            rows_html = ""
            for i, r in enumerate(above[:15], 1):
                ab  = r.get("_abund", 0)
                sp  = _esc(r.get("species") or "—")
                gn  = _esc(r.get("genus")   or "—")
                fam = _esc(r.get("family")  or "—")
                rows_html += (f"<tr><td class='rn'>{i}</td>"
                              f"<td><em>{sp}</em></td><td>{gn}</td>"
                              f"<td>{fam}</td>"
                              f"<td class='ra'>{ab*100:.2f}%</td></tr>")
            all_html += f"""
<p class="res-sample-lbl"><strong>{_esc(disp)}</strong></p>
<table class="res-table">
  <thead><tr><th>#</th><th>Species</th><th>Genus</th><th>Family</th><th>Abundance</th></tr></thead>
  <tbody>{rows_html}</tbody>
</table>
{krona_link}"""

    return all_html or '<div class="result-box"><span class="result-none">No EMU data available</span></div>'


# ─────────────────────────────────────────────────────────────
# Main report generator
# ─────────────────────────────────────────────────────────────

def generate_clinical_report(job, pairs, work_dir):
    """
    Build a self-contained clinical HTML report matching the Anderson PDF template.
    Patient metadata is fetched from the Google Sheet.
    Saved to {work_dir}/reports/clinical_report.html.
    """
    work_dir    = Path(work_dir)
    job_id      = job["id"]
    run_number  = job.get("run_number")  or ""
    library     = job.get("library_used") or ""
    report_date = datetime.now().strftime("%d-%m-%Y")

    try:
        sample_meta = json.loads(job.get("sample_metadata") or "{}")
    except (json.JSONDecodeError, ValueError):
        sample_meta = {}

    sample_list = sorted(pairs)

    # ── Fetch Google Sheet ────────────────────────────────────
    sheet_rows = fetch_sheet_rows()

    # Build per-sample display names and find sheet rows
    sample_displays = {}
    sheet_data      = {}
    for s in sample_list:
        disp = sample_meta.get(s, {}).get("name") or _display(s)
        sample_displays[s] = disp
        sheet_data[s] = find_sheet_row(disp, sheet_rows)

    # Use first sample's sheet data for the cover-page patient block
    # (multi-sample jobs share the same patient/run info)
    primary = sheet_data.get(sample_list[0], {}) if sample_list else {}

    patient_name   = primary.get(COL_SAMPLE_NAME,   "")
    specimen       = primary.get(COL_SAMPLE_TYPE,   "") or job.get("sample_type", "")
    pin            = primary.get(COL_ANDERSON_ID,   "")
    sample_id      = primary.get(COL_SAMPLE_ID,     "")
    received_date  = primary.get(COL_RECEIVED_DATE, "")
    rep_date_sheet = primary.get(COL_REPORT_DATE,   "")
    final_rep_date = str(rep_date_sheet or "").strip() or report_date

    # Methodology text
    if "twist" in library.lower():
        lib_text = ("16S rRNA libraries were prepared using the Twist Bioscience 16S Amplicon "
                    "Library Preparation Kit, targeting the V3-V4 hypervariable regions.")
    else:
        lib_text = ("16S rRNA libraries were prepared using the IDT xGen 16S Amplicon "
                    "Library Preparation Kit, targeting the V3-V4 hypervariable regions.")

    methodology = (
        f"Total nucleic acid was extracted from the clinical specimen using the QIAamp DNA Mini Kit (QIAGEN). "
        f"DNA concentration was quantified using the Qubit dsDNA High Sensitivity Assay kit "
        f"(Invitrogen, Cat# Q32854) on a Qubit Fluorometer 3. {lib_text} "
        f"Libraries were quality-checked for fragment distribution on the 5300 Fragment Analyzer System "
        f"(Agilent) and sequenced on the Illumina SURFseq 5000 platform using 2&times;150 bp paired-end chemistry. "
        f"Raw reads were quality-filtered and adapter-trimmed using fastp. Human host reads were identified "
        f"and removed by alignment to the GRCh38 (hg38) reference genome using BWA-MEM. Microbial "
        f"classification and relative abundance estimation were performed using EMU "
        f"(Expectation-Maximisation for 16S Unique) against the Anderson Clinical 16S rRNA database "
        f"(March 2026)."
    )

    total_pages = 2 + len(sample_list)

    # ── Page 1 ────────────────────────────────────────────────
    info_table = f"""
<table class="info-table">
  <tbody>
    {_info_row("Patient name",     patient_name, "PIN",                  pin)}
    {_info_row("Gender / Age",     "",           "Sample number",        sample_id)}
    {_info_row("Hospital / Clinic","",           "Sample collection date", received_date)}
    {_info_row("Specimen",         specimen,     "Sample receipt date",  received_date)}
    {_info_row("",                 "",           "Report date",          final_rep_date)}
  </tbody>
</table>"""

    page1 = f"""
<div class="pg">
  {_header_html()}
  <div class="pg-body">
    <h1 class="doc-title">16S rRNA Metataxonomic Analysis Report</h1>
    {info_table}

    {_section_head("Clinical history")}
    <p class="body-text">16S rRNA amplicon sequencing was performed to characterise the microbial community
    composition and identify clinically significant microorganisms in the submitted specimen.</p>

    {_section_head("Results")}
    {_results_box(sample_list, work_dir, job_id)}

    {_section_head("Methodology")}
    <p class="body-text">{methodology}</p>
  </div>
  {_footer_html(1, total_pages)}
</div>"""

    # ── Page 2: Disclaimer + Signatures ──────────────────────
    page2 = f"""
<div class="pg">
  {_header_html()}
  <div class="pg-body">
    {_section_head("Disclaimer")}
    <ul class="disclaimer-list">
      <li>This is a research use report based on a 16S rRNA metataxonomic approach for identifying
          the relative abundance of microorganisms in the clinical sample.</li>
      <li>Correlate the results with the clinical findings.</li>
      <li>The test results are dependent on factors like time and quality of the specimen collected.</li>
      <li>This test does not differentiate between a viable organism or non-viable organism.</li>
      <li>The result of the report is not intended to replace professional medical care and attention
          by a qualified medical practitioner and Anderson Diagnostics and lab does not accept any
          responsibility for the selection of drugs and the patient&rsquo;s response to treatment.</li>
      <li>Report relates to the sample tested.</li>
      <li>Report delivery may be delayed due to unforeseen circumstances. Inconvenience is regretted.</li>
    </ul>

    <p class="approved-by">This report has been reviewed and approved by:</p>

    <div class="sig-row">
      <div class="sig-block">
        {_sig_img(_SIG1_B64, "Shanmugapriya signature")}
        <p class="sig-name">Shanmugapriya. S, Ph.D</p>
        <p class="sig-role">Molecular Geneticist</p>
      </div>
      <div class="sig-block">
        {_sig_img(_SIG2_B64, "Muthukumaran signature")}
        <p class="sig-name">Muthukumaran. S, Ph.D</p>
        <p class="sig-role">Clinical Bioinformatician</p>
      </div>
      <div class="sig-block">
        {_sig_img(_SIG3_B64, "Sachin signature")}
        <p class="sig-name">Sachin. D. Honguntikar, Ph.D</p>
        <p class="sig-role">Molecular Geneticist</p>
      </div>
    </div>
  </div>
  {_footer_html(2, total_pages)}
</div>"""

    # ── Page 3+: Appendix (one page per sample) ───────────────
    appendix_pages = []
    for pg_i, sample in enumerate(sample_list):
        disp   = sample_displays[sample]
        detail = load_fastp_detail(work_dir, sample)
        pg_num = 3 + pg_i
        app_head = ""
        if pg_i == 0:
            app_head = '<h2 class="append-head">Appendix:</h2><h3 class="append-sub-head">Sequence data attributes:</h3>'
        appendix_pages.append(f"""
<div class="pg">
  {_header_html()}
  <div class="pg-body">
    {app_head}
    {_seq_attr_table(disp, detail)}
  </div>
  {_footer_html(pg_num, total_pages)}
</div>""")

    # ── Assemble ──────────────────────────────────────────────
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>16S Metataxonomic Report &mdash; {_esc(run_number)}</title>
  <style>{_CSS}</style>
</head>
<body>
{page1}
{page2}
{"".join(appendix_pages)}
</body>
</html>"""

    out = work_dir / "reports" / "clinical_report.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


# ─────────────────────────────────────────────────────────────
# Embedded CSS — matches Anderson PDF layout
# ─────────────────────────────────────────────────────────────

_CSS = """
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

body {
  font-family: "FreeSans", Arial, "Helvetica Neue", sans-serif;
  font-size: 10.5pt;
  color: #000000;
  background: #c8c8c8;
  padding: 20px 12px 40px;
}

/* ── Page container ── */
.pg {
  background: #fff;
  width: 210mm;
  min-height: 297mm;
  margin: 0 auto 32px;
  box-shadow: 0 4px 24px rgba(0,0,0,.22);
  display: flex;
  flex-direction: column;
  position: relative;
  overflow: hidden;
}

/* ── Header ── */
.pg-header-img { width: 100%; display: block; }
.pg-header-fallback {
  background: #1a3a5c; color: #fff;
  padding: 16px 24px; font-size: 11pt; font-weight: bold;
}

/* ── Body ── */
.pg-body { flex: 1; padding: 22px 40px 16px; }

/* ── Footer ── */
.pg-footer { position: relative; margin-top: auto; }
.pg-footer-img { width: 100%; display: block; }
.pg-footer-fallback {
  text-align: center; font-size: 8pt; color: #555;
  padding: 4px 0 2px; border-top: 1px solid #ccc;
}
.pg-page-num {
  position: absolute; right: -28px; bottom: 42px;
  font-size: 8pt; color: #333;
  writing-mode: vertical-rl; text-orientation: mixed;
  transform: rotate(180deg); white-space: nowrap;
}

/* ── Title ── */
.doc-title {
  text-align: center; font-size: 17pt; font-weight: bold;
  color: #1f497d; margin: 14px 0 16px; letter-spacing: 0.01em;
}

/* ── Patient info table ── */
.info-table {
  width: 100%; border-collapse: collapse;
  margin-bottom: 18px;
  border: 1px solid #aaa;
}
.info-table tr { border-bottom: 1px solid #d0d0d0; }
.info-table tr:last-child { border-bottom: 1px solid #aaa; }
td.il { font-weight: bold; padding: 7px 10px 7px 12px; width: 17%; font-size: 10pt; color: #000000; }
td.ic { padding: 7px 4px; font-weight: bold; width: 8px; color: #000000; }
td.iv { padding: 7px 12px 7px 6px; font-size: 10pt; font-weight: bold; color: #333333; }

/* ── Section headings ── */
.sec-head { color: #1f497d; font-size: 13pt; font-weight: bold; margin-top: 18px; margin-bottom: 4px; }
.sec-hr   { border: none; border-top: 1px solid #999; margin-bottom: 10px; }

/* ── Body text ── */
.body-text { font-size: 10pt; line-height: 1.65; text-align: justify; margin-bottom: 8px; color: #333333; }

/* ── Results ── */
.result-box {
  background: #f2f2f2; border: 1px solid #ddd;
  padding: 10px 16px; margin: 6px 0 10px; text-align: center;
}
.result-none { color: #00b050; font-weight: bold; font-size: 10pt; }
.res-sample-lbl { margin: 10px 0 4px; font-size: 10pt; }
.res-table {
  width: 100%; border-collapse: collapse;
  font-size: 9.5pt; margin-bottom: 6px;
}
.res-table thead th {
  background: #1f497d; color: #fff;
  padding: 6px 10px; text-align: left; font-size: 9pt;
}
.res-table tbody td { padding: 5px 10px; border: 1px solid #ccc; color: #333333; }
.res-table tbody tr:nth-child(even) td { background: #f5f5f5; }
.rn { text-align: center; width: 28px; }
.ra { text-align: right; white-space: nowrap; }
.krona-link {
  display: inline-block; background: #1f497d; color: #fff;
  padding: 5px 14px; border-radius: 3px; text-decoration: none;
  font-size: 9pt; font-weight: bold; margin: 6px 0 12px;
}
.krona-link:hover { background: #0070C0; }

/* ── Disclaimer ── */
.disclaimer-list {
  margin: 6px 0 18px 22px; font-size: 10pt;
  line-height: 1.7; text-align: justify; color: #333333;
}
.disclaimer-list li { margin-bottom: 4px; }

/* ── Signatures ── */
.approved-by { color: #1f497d; font-size: 11pt; font-weight: bold; margin: 24px 0 32px; }
.sig-row { display: flex; justify-content: space-around; margin-top: 8px; }
.sig-block { text-align: left; width: 30%; }
.sig-img { max-width: 200px; max-height: 80px; display: block; margin-bottom: 6px; }
.sig-line-blank {
  width: 180px; height: 60px;
  border-bottom: 1px solid #555; margin-bottom: 6px;
}
.sig-name { font-size: 9.5pt; font-weight: bold; margin-bottom: 2px; }
.sig-role { font-size: 9.5pt; }

/* ── Appendix ── */
.append-head     { color: #1f497d; font-size: 13pt; font-weight: bold; margin-bottom: 4px; }
.append-sub-head {
  color: #0070C0; font-size: 12pt; font-weight: bold;
  margin-bottom: 14px; border-bottom: 1px solid #aaa; padding-bottom: 4px;
}

/* ── Sequence attributes table ── */
.sa-table {
  width: 100%; border-collapse: collapse;
  font-size: 9.5pt; margin-bottom: 20px; border: 1px solid #999;
}
.sa-table td { padding: 6px 12px; border: 1px solid #bbb; color: #333333; }
.sa-table tbody tr:nth-child(even) td { background: #f5f5f5; }
.sa-sample-row td { background: #fff !important; font-weight: bold; border: 1px solid #999; }
.sa-sample-label { width: 55%; font-weight: bold; }
.sa-sample-name  { font-weight: bold; }
.sa-run-header td {
  background: #f2f2f2 !important; text-align: center;
  font-weight: bold; border: 1px solid #bbb;
}
.sa-run-label   { text-align: center; font-weight: bold; }
.sa-orient-header td { font-weight: bold; background: #fff !important; border: 1px solid #bbb; }
.sa-col-head    { text-align: center; font-weight: bold; width: 18%; }
.sa-label       { font-weight: bold; width: 55%; }
.sa-val         { text-align: center; }

/* ── Utility ── */
.na { color: #666; font-style: italic; padding: 6px 0; font-size: 9.5pt; }

/* ── Print ── */
@media print {
  body { background: #fff; padding: 0; }
  .pg {
    box-shadow: none; width: 100%; margin: 0;
    page-break-after: always;
  }
  .pg:last-child { page-break-after: avoid; }
  .pg-page-num { right: 4px; }
  .pg-header-img, .pg-footer-img,
  .info-table, .sa-table, .res-table thead th,
  .result-box, .doc-title, .sec-head, .append-head, .append-sub-head
  { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
}

@page { size: A4; margin: 0; }
"""
