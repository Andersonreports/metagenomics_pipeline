#!/usr/bin/env python3
import hashlib
import html
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.parse
import zipfile
from copy import copy
from datetime import datetime
from email.parser import BytesParser
from email.policy import default
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
DB_PATH = BASE_DIR / "data" / "pipeline.db"
JOBS_DIR = BASE_DIR / "jobs"
STATIC_DIR = BASE_DIR / "static"

THREADS = int(os.environ.get("PIPELINE_THREADS", "4"))        # short-read pipeline — unchanged
HOST_REF = Path(os.environ.get("HOST_REF", "/home/biogenetics/TOOL/GATK_FILES/Homo_sapiens_assembly38.fasta"))
EMU_DIR = PROJECT_DIR / "EMU" / "emu-master"
EMU_CMD = Path(os.environ.get("EMU_CMD", str(EMU_DIR / "emu")))
EMU_DB = Path(os.environ.get("EMU_DB", str(EMU_DIR / "emu_database" / "emu_db_mar2026")))

# ONT-only config — isolated from short-read pipeline
ONT_THREADS = int(os.environ.get("ONT_THREADS", "12"))         # 12 of 16 CPUs for ONT
NXF_VER     = os.environ.get("NXF_VER", "23.10.1")
NXF_CMD     = os.environ.get("NEXTFLOW_CMD", "/home/biogenetics/anaconda3/envs/ont_nextflow/bin/nextflow")
ONT_EMU_CMD = Path(os.environ.get("ONT_EMU_CMD", "/home/biogenetics/TOOL/EMU/emu-master/emu"))
ONT_EMU_DB  = Path(os.environ.get("ONT_EMU_DB",  "/home/biogenetics/TOOL/EMU/emu-master/emu_database/emu_db_mar2026"))

APP_HOST = os.environ.get("PIPELINE_WEB_HOST", "0.0.0.0")
APP_PORT = int(os.environ.get("PIPELINE_WEB_PORT", "8080"))
SESSION_SECONDS = 30 * 24 * 60 * 60  # 30 days
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(80 * 1024 * 1024 * 1024)))
FASTP_TEMPLATE = PROJECT_DIR / "sample_fastp_comparison.xlsx"

# Build a subprocess environment that ensures the conda/miniconda bin directory
# (where multiqc, samtools, emu etc. live) is always on PATH, regardless of how
# the server was started (terminal, systemd service, etc.).
import sys as _sys
import generate_report as _rpt
_conda_bin = str(Path(_sys.executable).parent)
_conda_root = str(Path(_sys.executable).parents[1])
# 16s_pipeline: fastqc, fastp, multiqc, samtools, bwa
# emu_clean:    minimap2 (called internally by EMU as a subprocess)
_pipeline_bin = os.path.join(_conda_root, "envs", "16s_pipeline", "bin")
_emu_clean_bin = os.path.join(_conda_root, "envs", "emu_clean", "bin")
_existing_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
PIPELINE_ENV = {
    **os.environ,
    "PATH": f"{_pipeline_bin}:{_emu_clean_bin}:{_conda_bin}:{_existing_path}",
    "NXF_VER": NXF_VER,
}

_running_runners = {}  # job_id -> PipelineRunner, for cancel support


class JobCancelled(Exception):
    pass

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
    created_at TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    username TEXT,
    event_type TEXT NOT NULL,
    details TEXT,
    ip_address TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    input_file_count INTEGER NOT NULL DEFAULT 0,
    current_step TEXT,
    total_steps INTEGER NOT NULL DEFAULT 0,
    completed_steps INTEGER NOT NULL DEFAULT 0,
    progress REAL NOT NULL DEFAULT 0,
    eta_seconds INTEGER,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    work_dir TEXT NOT NULL,
    run_number TEXT,
    library_used TEXT,
    sample_type TEXT,
    sample_name TEXT,
    sample_metadata TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT,
    error TEXT,
    pipeline_type TEXT NOT NULL DEFAULT 'short_read',
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS job_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);
CREATE TABLE IF NOT EXISTS job_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    step_order INTEGER NOT NULL,
    label TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    started_at TEXT,
    completed_at TEXT,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);
"""


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.executescript(SCHEMA)
        ensure_column(con, "jobs", "run_number", "TEXT")
        ensure_column(con, "jobs", "library_used", "TEXT")
        ensure_column(con, "jobs", "sample_type", "TEXT")
        ensure_column(con, "jobs", "sample_name", "TEXT")
        ensure_column(con, "jobs", "sample_metadata", "TEXT")
        ensure_column(con, "jobs", "archived", "INTEGER NOT NULL DEFAULT 0")
        ensure_column(con, "jobs", "archived_at", "TEXT")
        ensure_column(con, "jobs", "pipeline_type", "TEXT NOT NULL DEFAULT 'short_read'")
        admin = con.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
        if not admin:
            username = os.environ.get("PIPELINE_ADMIN_USER", "admin")
            password = os.environ.get("PIPELINE_ADMIN_PASSWORD", "admin123")
            con.execute(
                "INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, 'admin', ?)",
                (username, hash_password(password), now_iso()),
            )
            con.commit()
            print(f"Created default admin user: {username} / {password}")
        completed = con.execute("SELECT work_dir FROM jobs WHERE status='completed'").fetchall()
    for row in completed:
        work_dir = Path(row["work_dir"])
        fastp_out = work_dir / "fastp_out"
        if work_dir.exists() and fastp_out.exists() and not (work_dir / "results").exists():
            samples = sorted(path.stem for path in fastp_out.glob("*.json"))
            organize_result_folders(work_dir, samples)


def ensure_column(con, table, column, definition):
    existing = {row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260000)
    return f"pbkdf2_sha256${salt}${digest.hex()}"


def verify_password(password, stored):
    try:
        method, salt, digest = stored.split("$", 2)
    except ValueError:
        return False
    if method != "pbkdf2_sha256":
        return False
    candidate = hash_password(password, salt).split("$", 2)[2]
    return secrets.compare_digest(candidate, digest)


def safe_filename(name):
    base = Path(name).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    return cleaned.strip("._") or f"upload_{secrets.token_hex(4)}.fastq.gz"


def safe_ont_path(name):
    """Preserve one level of folder structure for ONT uploads.

    Browser sends webkitRelativePath as filename, e.g.:
      run001/barcode01/FAT_0001.fastq.gz  →  barcode01/FAT_0001.fastq.gz
      barcode01/FAT_0001.fastq.gz         →  barcode01/FAT_0001.fastq.gz
      FAT_0001.fastq.gz                   →  FAT_0001.fastq.gz   (flat)

    Returns a safe relative path: folder/filename or just filename.
    """
    parts = name.replace("\\", "/").split("/")
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) >= 2:
        # Use the immediate parent folder as sample bucket
        folder   = re.sub(r"[^A-Za-z0-9._-]+", "_", parts[-2]).strip("._") or "sample"
        filename = safe_filename(parts[-1])
        return f"{folder}/{filename}"
    return safe_filename(parts[-1] if parts else name)


def sample_key(filename):
    for suffix in ("_R1.fastq.gz", "_R2.fastq.gz", "_R1.fq.gz", "_R2.fq.gz"):
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return None


def display_sample_name(sample):
    return re.sub(r"_L\d+$", "", sample)


def build_step_labels(samples):
    labels = ["Raw FastQC", "Raw MultiQC"]
    labels.extend([f"fastp filtering: {sample}" for sample in samples])
    labels.append("fastp comparison report")
    for sample in samples:
        labels.extend(
            [
                f"Host alignment: {sample}",
                f"Host BAM sort: {sample}",
                f"Host BAM index: {sample}",
                f"Extract unmapped reads: {sample}",
                f"Write host-removed FASTQ: {sample}",
            ]
        )
    labels.extend(["Host-removed FastQC", "Clean MultiQC report"])
    for sample in samples:
        labels.append(f"EMU abundance: {sample}")
        labels.append(f"Krona plot: {sample}")
    labels.extend(["EMU results report", "Clinical report"])
    return labels


def sample_key_ont(filename):
    """Extract sample name from a single-end ONT FASTQ filename."""
    for suffix in (".fastq.gz", ".fq.gz", ".fastq", ".fq"):
        if filename.endswith(suffix):
            return filename[: -len(suffix)]
    return None


def build_ont_step_labels(samples):
    """Step labels matching ont_script_final.sh exactly."""
    labels = []
    for s in samples:
        labels.extend([
            f"Nextflow wf-16s: {s}",
            f"BAM to FASTQ: {s}",
            f"EMU abundance: {s}",
            f"Krona plot: {s}",
        ])
    labels.append("EMU results report")
    labels.append("Clinical report")
    return labels


def organize_ont_result_folders(work_dir, samples):
    """Create a results/ tree for ONT jobs."""
    results_dir = work_dir / "results"
    results_dir.mkdir(exist_ok=True)
    for sample in sorted(samples):
        sample_name = display_sample_name(sample)
        groups = {
            f"{sample_name}_emuresults":   list((work_dir / "emu_output" / sample).glob("*")),
            f"{sample_name}_host_removed": list((work_dir / "emu_input").glob(f"{sample}*")),
        }
        for folder, paths in groups.items():
            for src in paths:
                if src.is_file():
                    link_or_copy(src, results_dir / folder / src.name)
    for src in (work_dir / "reports").glob("*"):
        if src.is_file():
            link_or_copy(src, results_dir / "reports" / src.name)
    log_path = work_dir / "pipeline.log"
    if log_path.exists():
        link_or_copy(log_path, results_dir / "pipeline_log" / log_path.name)


def parse_emu_log(log_path):
    stats = {"mapped": 0, "unclassified": 0, "unmapped": 0}
    if not Path(log_path).exists():
        return stats
    for line in Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("Mapped read count:"):
            try:
                stats["mapped"] = int(line.split(":")[-1].strip())
            except ValueError:
                pass
        elif line.startswith("Unclassified mapped read count:"):
            try:
                stats["unclassified"] = int(line.split(":")[-1].strip())
            except ValueError:
                pass
        elif line.startswith("Unmapped read count:"):
            try:
                stats["unmapped"] = int(line.split(":")[-1].strip())
            except ValueError:
                pass
    return stats


def format_count(value):
    value = float(value or 0)
    if value >= 1_000_000:
        return f"{value / 1_000_000:.6f} M"
    if value >= 1_000:
        return f"{value / 1_000:.6f} K"
    return str(int(value))


def format_bases_gb(value):
    return f"{float(value or 0) / 1_000_000_000:.2f} Gb"


def mean_read_size(summary):
    r1 = summary.get("read1_mean_length")
    r2 = summary.get("read2_mean_length")
    values = [float(v) for v in (r1, r2) if v is not None]
    if not values:
        total_reads = float(summary.get("total_reads") or 0)
        total_bases = float(summary.get("total_bases") or 0)
        values = [total_bases / total_reads] if total_reads else [0]
    return f"{round(sum(values) / len(values))}bp"


def q30_ratio(summary):
    total = float(summary.get("total_bases") or 0)
    q30 = float(summary.get("q30_bases") or 0)
    return round(q30 / total, 8) if total else 0


def output_files_for_job(job):
    work_dir = Path(job["work_dir"]).resolve()
    files = []
    if not work_dir.exists():
        return files
    results_dir = work_dir / "results"
    search_root = results_dir if results_dir.exists() else work_dir
    for path in sorted(search_root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(work_dir)
        if rel.parts and rel.parts[0] == "uploads":
            continue
        if path.name.endswith(".bam.bai"):
            kind = "BAM index"
        elif path.suffix == ".html":
            kind = "HTML report"
        elif path.suffix == ".json":
            kind = "JSON"
        elif path.suffix == ".tsv":
            kind = "TSV table"
        elif path.suffix == ".xlsx":
            kind = "Excel report"
        elif path.suffix == ".gz":
            kind = "FASTQ.GZ"
        elif path.suffix == ".bam":
            kind = "BAM"
        elif path.suffix == ".log":
            kind = "Log"
        else:
            kind = path.suffix.lstrip(".").upper() or "File"
        files.append({"path": str(rel), "name": path.name, "size": path.stat().st_size, "kind": kind})
    return files


def link_or_copy(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def organize_result_folders(work_dir, samples):
    results_dir = work_dir / "results"
    results_dir.mkdir(exist_ok=True)
    for sample in sorted(samples):
        sample_name = display_sample_name(sample)
        groups = {
            f"{sample_name}_fastp": list((work_dir / "fastp_out").glob(f"{sample}*")),
            f"{sample_name}_host_removed": list((work_dir / "host_removed").glob(f"{sample}*")),
            f"{sample_name}_host_bam": list((work_dir / "host_bam").glob(f"{sample}*")),
            f"{sample_name}_emuresults": list((work_dir / "emu_output" / sample).glob("*")),
            f"{sample_name}_raw_fastqc": list((work_dir / "qc_raw" / "fastqc").glob(f"{sample}*")),
            f"{sample_name}_clean_fastqc": list((work_dir / "qc_clean" / "fastqc").glob(f"{sample}*")),
        }
        for folder, paths in groups.items():
            for src in paths:
                if src.is_file():
                    link_or_copy(src, results_dir / folder / src.name)

    for src in (work_dir / "multiqc_reports").rglob("*"):
        if src.is_file():
            link_or_copy(src, results_dir / "multiqc" / src.relative_to(work_dir / "multiqc_reports"))
    for src in (work_dir / "reports").glob("*"):
        if src.is_file():
            link_or_copy(src, results_dir / "reports" / src.name)
    contamination = work_dir / "host_contamination.tsv"
    if contamination.exists():
        link_or_copy(contamination, results_dir / "host_contamination" / contamination.name)
    log_path = work_dir / "pipeline.log"
    if log_path.exists():
        link_or_copy(log_path, results_dir / "pipeline_log" / log_path.name)


def read_static(name):
    path = (STATIC_DIR / name).resolve()
    if not str(path).startswith(str(STATIC_DIR.resolve())) or not path.exists():
        return None
    return path.read_bytes()


def audit(user, event_type, details="", ip_address=""):
    with db() as con:
        con.execute(
            "INSERT INTO audit_events(user_id, username, event_type, details, ip_address, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user["id"] if user else None, user["username"] if user else None, event_type, details, ip_address, now_iso()),
        )
        con.commit()


def lan_addresses():
    try:
        output = subprocess.check_output(["hostname", "-I"], text=True).strip()
    except Exception:
        return []
    return [ip for ip in output.split() if not ip.startswith("127.") and not ip.startswith("172.")]


class PipelineRunner:
    def __init__(self, job_id):
        self.job_id = job_id
        with db() as con:
            self.job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.work_dir = Path(self.job["work_dir"])
        self.upload_dir = self.work_dir / "uploads"
        self.log_path = self.work_dir / "pipeline.log"
        self.started = time.time()
        self.total_steps = max(1, int(self.job["total_steps"]))
        self._cancel_event = threading.Event()
        self._current_proc = None
        self._proc_lock = threading.Lock()

    def cancel(self):
        self._cancel_event.set()
        with self._proc_lock:
            if self._current_proc and self._current_proc.poll() is None:
                self._current_proc.kill()

    def run(self):
        _running_runners[self.job_id] = self
        self._log_header()
        try:
            self.update("running", "Starting pipeline", 0)
            pairs = self.find_pairs()
            self.prepare_primary_inputs(pairs)
            raw_files = sorted(str(p) for p in self.work_dir.glob("*_R*.fq.gz"))
            self.step("Raw FastQC", ["fastqc", "-t", str(THREADS), *raw_files, "-o", "qc_raw/fastqc"])
            self.step("Raw MultiQC", ["multiqc", "qc_raw/fastqc", "-o", "multiqc_reports/raw"])

            for sample in pairs:
                self.step(
                    f"fastp filtering: {sample}",
                    [
                        "fastp",
                        "-w",
                        str(THREADS),
                        "-i",
                        f"{sample}_R1.fq.gz",
                        "-I",
                        f"{sample}_R2.fq.gz",
                        "-o",
                        f"fastp_out/{sample}_R1.fastq.gz",
                        "-O",
                        f"fastp_out/{sample}_R2.fastq.gz",
                        "-h",
                        f"fastp_out/{sample}.html",
                        "-j",
                        f"fastp_out/{sample}.json",
                    ],
                )

            self.step("fastp comparison report", None, action=lambda: self.generate_fastp_report(pairs))

            for sample in pairs:
                self.host_remove(sample)

            clean_files = sorted(str(p) for p in (self.work_dir / "host_removed").glob("*.fastq.gz"))
            self.step("Host-removed FastQC", ["fastqc", "-t", str(THREADS), *clean_files, "-o", "qc_clean/fastqc"])
            self.step("Clean MultiQC report", ["multiqc", "qc_clean/fastqc", "host_removed", "-o", "multiqc_reports/clean"])

            for sample in pairs:
                self.run_emu(sample)
                self.step(f"Krona plot: {sample}", None,
                          action=lambda s=sample: self.generate_krona_plot(s))

            self.step("EMU results report", None, action=lambda: self.generate_emu_excel(pairs))
            self.step("Clinical report", None, action=lambda: self.generate_clinical_report_step(pairs))
            self.organize_results(pairs)
            self.update("completed", "Completed", self.total_steps, eta=0)
            with db() as con:
                con.execute("UPDATE jobs SET completed_at=? WHERE id=?", (now_iso(), self.job_id))
                con.commit()
            self._log_summary("COMPLETED")
        except JobCancelled:
            self.write_log("Pipeline cancelled by user")
            self.fail_current_step()
            with db() as con:
                con.execute(
                    "UPDATE jobs SET status='cancelled', current_step='Cancelled', error=?, completed_at=? WHERE id=?",
                    ("Cancelled by user", now_iso(), self.job_id),
                )
                con.commit()
            self._log_summary("CANCELLED")
        except Exception as exc:
            self.write_log(f"ERROR: {exc}")
            self.fail_current_step()
            with db() as con:
                con.execute(
                    "UPDATE jobs SET status='failed', current_step=?, error=?, completed_at=? WHERE id=?",
                    ("Failed", str(exc), now_iso(), self.job_id),
                )
                con.commit()
            self._log_summary("FAILED")
        finally:
            _running_runners.pop(self.job_id, None)

    def find_pairs(self):
        files = [p.name for p in self.upload_dir.iterdir() if p.is_file()]
        samples = {}
        for name in files:
            key = sample_key(name)
            if not key:
                continue
            slot = "R1" if "_R1." in name else "R2"
            samples.setdefault(key, {})[slot] = name
        complete = {k: v for k, v in samples.items() if "R1" in v and "R2" in v}
        if not complete:
            raise RuntimeError("No complete paired-end FASTQ files were found. Use names like Sample_R1.fastq.gz and Sample_R2.fastq.gz.")
        missing = [k for k, v in samples.items() if "R1" not in v or "R2" not in v]
        if missing:
            self.write_log("Skipped incomplete pairs: " + ", ".join(missing))
        return complete

    def prepare_primary_inputs(self, pairs):
        for folder in ("qc_raw/fastqc", "qc_clean/fastqc", "fastp_out", "host_removed", "host_bam", "multiqc_reports/raw", "multiqc_reports/clean", "emu_output", "reports", "results"):
            (self.work_dir / folder).mkdir(parents=True, exist_ok=True)
        with (self.work_dir / "host_contamination.tsv").open("w", encoding="utf-8") as handle:
            handle.write("Sample\tTotal_Reads\tMapped_to_Host\tPercent_Host\n")
        for sample, pair in pairs.items():
            for read in ("R1", "R2"):
                src = self.upload_dir / pair[read]
                dst = self.work_dir / f"{sample}_{read}.fq.gz"
                if not dst.exists():
                    os.symlink(src, dst)

    def update(self, status, step_name, completed, eta=None):
        elapsed = max(1, int(time.time() - self.started))
        if eta is None and completed > 0:
            avg = elapsed / completed
            eta = max(0, int(avg * (self.total_steps - completed)))
        progress = round((completed / self.total_steps) * 100, 1)
        with db() as con:
            con.execute(
                "UPDATE jobs SET status=?, current_step=?, completed_steps=?, progress=?, eta_seconds=?, started_at=COALESCE(started_at, ?) WHERE id=?",
                (status, step_name, completed, progress, eta, now_iso(), self.job_id),
            )
            con.commit()

    def write_log(self, message):
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{now_iso()}] {message}\n")

    def step(self, label, command, action=None, output_log=None):
        if self._cancel_event.is_set():
            raise JobCancelled(f"Cancelled before {label}")
        self.mark_step(label, "running")
        self.update("running", label, self.completed_steps())
        self.write_log(f">>> START: {label}")
        if action:
            try:
                action()
            except JobCancelled:
                self.mark_step(label, "failed")
                raise
            except Exception as exc:
                self.mark_step(label, "failed")
                self.write_log(f"<<< FAILED: {label} — {exc}")
                raise
        else:
            self.write_log("$ " + " ".join(str(c) for c in command))
            log_target = Path(output_log) if output_log else self.log_path
            with log_target.open("a", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    command, cwd=self.work_dir,
                    stdout=log, stderr=subprocess.STDOUT,
                    text=True, env=PIPELINE_ENV,
                )
                with self._proc_lock:
                    self._current_proc = proc
                try:
                    while True:
                        try:
                            code = proc.wait(timeout=0.5)
                            break
                        except subprocess.TimeoutExpired:
                            if self._cancel_event.is_set():
                                proc.kill()
                                proc.wait()
                                self.mark_step(label, "failed")
                                self.write_log(f"<<< CANCELLED: {label}")
                                raise JobCancelled(f"{label} cancelled")
                finally:
                    with self._proc_lock:
                        self._current_proc = None
            if code != 0:
                self.mark_step(label, "failed")
                self.write_log(f"<<< FAILED: {label} (exit code {code})")
                raise RuntimeError(f"{label} failed with exit code {code}")
        self.mark_step(label, "completed")
        self.write_log(f"<<< DONE:   {label}")
        self.update("running", label, self.completed_steps() + 1)

    def mark_step(self, label, status):
        field = "started_at" if status == "running" else "completed_at" if status in ("completed", "failed") else None
        with db() as con:
            if field:
                con.execute(
                    f"UPDATE job_steps SET status=?, {field}=COALESCE({field}, ?) WHERE job_id=? AND label=?",
                    (status, now_iso(), self.job_id, label),
                )
            else:
                con.execute("UPDATE job_steps SET status=? WHERE job_id=? AND label=?", (status, self.job_id, label))
            con.commit()

    def fail_current_step(self):
        with db() as con:
            row = con.execute("SELECT current_step FROM jobs WHERE id=?", (self.job_id,)).fetchone()
            if row and row["current_step"]:
                con.execute(
                    "UPDATE job_steps SET status='failed', completed_at=COALESCE(completed_at, ?) WHERE job_id=? AND label=? AND status='running'",
                    (now_iso(), self.job_id, row["current_step"]),
                )
                con.commit()

    def completed_steps(self):
        with db() as con:
            row = con.execute("SELECT completed_steps FROM jobs WHERE id=?", (self.job_id,)).fetchone()
            return int(row["completed_steps"])

    def _log_header(self):
        sep = "=" * 68
        self.write_log(sep)
        self.write_log(f"JOB {self.job_id} STARTED")
        self.write_log(f"Run: {self.job['run_number'] or '-'}  |  Library: {self.job['library_used'] or '-'}")
        self.write_log(f"Tool PATH includes: {PIPELINE_ENV['PATH'].split(':')[0]}")
        self.write_log(sep)

    def _log_summary(self, final_status):
        with db() as con:
            steps = con.execute(
                "SELECT label, status FROM job_steps WHERE job_id=? ORDER BY step_order",
                (self.job_id,),
            ).fetchall()
        sep = "=" * 68
        self.write_log("")
        self.write_log(sep)
        self.write_log(f"JOB {self.job_id} {final_status}")
        self.write_log("-" * 68)
        for s in steps:
            mark = "PASS" if s["status"] == "completed" else ("FAIL" if s["status"] == "failed" else s["status"].upper())
            self.write_log(f"  [{mark:8}]  {s['label']}")
        self.write_log(sep)

    def host_remove(self, sample):
        self.step(
            f"Host alignment: {sample}",
            [
                "bash",
                "-c",
                (
                    f"bwa mem -t {THREADS} {shq(HOST_REF)} fastp_out/{shq(sample)}_R1.fastq.gz fastp_out/{shq(sample)}_R2.fastq.gz "
                    f"| samtools view -bS -@ {THREADS} - > host_bam/{shq(sample)}.bam"
                ),
            ],
        )
        self.step(f"Host BAM sort: {sample}", ["samtools", "sort", "-@", str(THREADS), "-o", f"host_bam/{sample}.sorted.bam", f"host_bam/{sample}.bam"])
        self.step(f"Host BAM index: {sample}", ["samtools", "index", f"host_bam/{sample}.sorted.bam"])
        self.step(f"Extract unmapped reads: {sample}", ["samtools", "view", "-b", "-f", "4", f"host_bam/{sample}.sorted.bam", "-o", f"host_bam/{sample}.unmapped.bam"])
        self.step(
            f"Write host-removed FASTQ: {sample}",
            [
                "samtools",
                "fastq",
                "-@",
                str(THREADS),
                "-1",
                f"host_removed/{sample}_R1.fastq.gz",
                "-2",
                f"host_removed/{sample}_R2.fastq.gz",
                "-0",
                "/dev/null",
                "-s",
                "/dev/null",
                "-n",
                f"host_bam/{sample}.unmapped.bam",
            ],
        )
        self.host_stats(sample)

    def host_stats(self, sample):
        flagstat = subprocess.check_output(["samtools", "flagstat", f"host_bam/{sample}.sorted.bam"], cwd=self.work_dir, text=True, env=PIPELINE_ENV)
        total = mapped = 0
        for line in flagstat.splitlines():
            if " in total " in line:
                total = int(line.split()[0])
            elif " mapped (" in line and "primary" not in line and mapped == 0:
                mapped = int(line.split()[0])
        percent = (mapped / total * 100) if total else 0
        with (self.work_dir / "host_contamination.tsv").open("a", encoding="utf-8") as handle:
            handle.write(f"{sample}\t{total}\t{mapped}\t{percent:.2f}\n")

    def generate_fastp_report(self, pairs):
        try:
            from openpyxl import Workbook, load_workbook
        except ImportError as exc:
            raise RuntimeError("openpyxl is required to generate the fastp comparison workbook") from exc

        if FASTP_TEMPLATE.exists():
            wb = load_workbook(FASTP_TEMPLATE)
            ws = wb.active
            template_styles = [copy(ws.cell(4, col)._style) for col in range(1, 12)]
            template_fills = [copy(ws.cell(4, col).fill) for col in range(1, 12)]
            template_fonts = [copy(ws.cell(4, col).font) for col in range(1, 12)]
            template_alignments = [copy(ws.cell(4, col).alignment) for col in range(1, 12)]
            if ws.max_row > 3:
                ws.delete_rows(4, ws.max_row - 3)
        else:
            wb = Workbook()
            ws = wb.active
            ws.merge_cells("A1:K1")
            ws.merge_cells("D2:G2")
            ws.merge_cells("H2:K2")
            ws["D2"] = "BEFORE FASTP"
            ws["H2"] = "AFTER FASTP"
            headers = ["S_NO", "Sample_Name", "Sample_type", "NUMBER OF READS", "SIZE OF READS", "Q30", "TOTAL DATA GENERATED", "NUMBER OF READS", "SIZE OF READS", "Q30", "TOTAL DATA GENERATED"]
            for col, value in enumerate(headers, start=1):
                ws.cell(3, col).value = value
            template_styles = template_fills = template_fonts = template_alignments = [None] * 11

        run_number = self.job["run_number"] or "Run"
        library = self.job["library_used"] or "Library"
        default_sample_type = self.job["sample_type"] or "Endo tissue"
        try:
            sample_meta = json.loads(self.job["sample_metadata"] or "{}") if self.job["sample_metadata"] else {}
        except (json.JSONDecodeError, ValueError):
            sample_meta = {}
        ws["A1"] = f"{run_number}-Surfseq-16S rRNA Metagenomics - {library} Library details (Platform_SURFseq 5000)"

        for idx, sample in enumerate(sorted(pairs), start=1):
            json_path = self.work_dir / "fastp_out" / f"{sample}.json"
            if not json_path.exists():
                raise RuntimeError(f"Missing fastp JSON for {sample}")
            data = json.loads(json_path.read_text(encoding="utf-8"))
            before = data["summary"]["before_filtering"]
            after = data["summary"]["after_filtering"]
            s_meta = sample_meta.get(sample, {})
            s_name = s_meta.get("name") or display_sample_name(sample)
            s_type = s_meta.get("type") or default_sample_type
            row = [
                idx,
                s_name,
                s_type,
                format_count(before.get("total_reads")),
                mean_read_size(before),
                q30_ratio(before),
                format_bases_gb(before.get("total_bases")),
                format_count(after.get("total_reads")),
                mean_read_size(after),
                q30_ratio(after),
                format_bases_gb(after.get("total_bases")),
            ]
            for col, value in enumerate(row, start=1):
                cell = ws.cell(idx + 3, col)
                cell.value = value
                if template_styles[col - 1] is not None:
                    cell._style = copy(template_styles[col - 1])
                    cell.fill = copy(template_fills[col - 1])
                    cell.font = copy(template_fonts[col - 1])
                    cell.alignment = copy(template_alignments[col - 1])

        report_path = self.work_dir / "reports" / "fastp_comparison.xlsx"
        wb.save(report_path)
        self.write_log(f"fastp comparison report written: {report_path}")

    def run_emu(self, sample):
        out_dir = self.work_dir / "emu_output" / sample
        out_dir.mkdir(parents=True, exist_ok=True)
        emu_log = out_dir / f"{sample}_emu.log"
        # Use emu_clean env's Python directly — avoids PATH resolution picking up
        # the wrong interpreter when PIPELINE_ENV has 16s_pipeline/bin first.
        emu_python = str(Path(_conda_root) / "envs" / "emu_clean" / "bin" / "python3")
        with emu_log.open("w", encoding="utf-8") as lf:
            lf.write(f"{now_iso()} ===== EMU RUN STARTED =====\n")
            lf.write(f"{now_iso()} Sample: {sample}\n")
            lf.write(f"{now_iso()} Python: {emu_python}\n")
            lf.write(f"{now_iso()} EMU CMD: {EMU_CMD}\n")
            lf.write(f"{now_iso()} Database: {EMU_DB}\n")
            lf.write("-" * 50 + "\n")
        self.step(
            f"EMU abundance: {sample}",
            [
                emu_python,
                str(EMU_CMD),
                "abundance",
                f"fastp_out/{sample}_R1.fastq.gz",
                f"fastp_out/{sample}_R2.fastq.gz",
                "--type",
                "sr",
                "--db",
                str(EMU_DB),
                "--output-dir",
                str(out_dir),
                "--min-abundance",
                "0.0001",
                "--keep-read-assignments",
                "--output-unclassified",
                "--threads",
                str(THREADS),
            ],
            output_log=emu_log,
        )
        with emu_log.open("a", encoding="utf-8") as lf:
            lf.write(f"{now_iso()} ✅ EMU COMPLETED SUCCESSFULLY\n")
            lf.write(f"{now_iso()} ===== EMU RUN FINISHED =====\n")

    def generate_emu_excel(self, pairs):
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
        except ImportError as exc:
            raise RuntimeError("openpyxl is required for EMU Excel reports") from exc

        try:
            sample_meta = json.loads(self.job["sample_metadata"] or "{}") if self.job["sample_metadata"] else {}
        except (json.JSONDecodeError, ValueError):
            sample_meta = {}

        run_number = self.job["run_number"] or "Run"
        library = self.job["library_used"] or "Library"
        # --- per-sample abundance Excel ---
        for sample in sorted(pairs):
            out_dir = self.work_dir / "emu_output" / sample
            tsv_files = sorted(out_dir.glob("*_rel-abundance.tsv"))
            if not tsv_files:
                self.write_log(f"  no rel-abundance TSV found for {sample}, skipping Excel")
                continue
            tsv_path = tsv_files[0]
            import csv
            with open(tsv_path, encoding="utf-8", newline="") as f:
                reader = csv.reader(f, delimiter="\t")
                raw_headers = next(reader)
                data_rows = [r for r in reader if any(cell.strip() for cell in r)]

            # Sort by abundance desc (column index 1)
            try:
                data_rows.sort(key=lambda r: float(r[1]) if len(r) > 1 and r[1] else 0, reverse=True)
            except ValueError:
                pass

            # New column order: tax_id, abundance, species, Abundance %, genus, family, ...
            new_headers = raw_headers[:3] + ["Abundance %"] + raw_headers[3:]

            wb = Workbook()
            ws = wb.active
            ws.title = tsv_path.name[:31]

            # Plain headers — no fill, no bold, matching user's reference file
            for col_i, h in enumerate(new_headers, 1):
                ws.cell(1, col_i, h)

            for row_i, row in enumerate(data_rows, 2):
                # tax_id: store as integer when numeric, otherwise as string
                tax_id_val = row[0] if row else ""
                try:
                    tax_id_val = int(tax_id_val)
                except (ValueError, TypeError):
                    pass
                ws.cell(row_i, 1, tax_id_val)
                try:
                    ws.cell(row_i, 2).value = float(row[1]) if len(row) > 1 and row[1] else 0
                except ValueError:
                    ws.cell(row_i, 2, row[1] if len(row) > 1 else "")
                ws.cell(row_i, 3, row[2] if len(row) > 2 else "")
                ws.cell(row_i, 4, f"=B{row_i}*100")
                for ci, val in enumerate(row[3:], 5):
                    ws.cell(row_i, ci, val)

            last_col = get_column_letter(len(new_headers))
            ws.auto_filter.ref = f"A1:{last_col}{len(data_rows) + 1}"
            ws.column_dimensions["A"].width = 10
            ws.column_dimensions["B"].width = 13
            ws.column_dimensions["C"].width = 36
            ws.column_dimensions["D"].width = 15
            for ci in range(5, len(new_headers) + 1):
                ws.column_dimensions[get_column_letter(ci)].width = 22

            excel_path = out_dir / f"{sample}_rel-abundance.xlsx"
            wb.save(excel_path)
            self.write_log(f"  EMU abundance Excel: {excel_path.name}")

        # --- classification summary Excel ---
        wb2 = Workbook()
        ws2 = wb2.active
        ws2.title = "Classification"

        ws2.merge_cells("A1:F1")
        ws2["A1"] = f"{run_number}-16S rRNA Metagenomics - {library} Library details (Platform_SURFseq 5000)"
        ws2["A1"].font = Font(bold=True, size=12)
        ws2["A1"].alignment = Alignment(horizontal="center")

        cls_hdr_fill = PatternFill(start_color="1F497D", end_color="1F497D", fill_type="solid")
        cls_hdr_font = Font(bold=True, color="FFFFFF", name="Calibri")
        cls_headers = ["Sample", "Classified Reads", "Unclassified Reads", "Total Mapped Reads", "Classified %", "Unclassified %"]
        for ci, h in enumerate(cls_headers, 1):
            cell = ws2.cell(2, ci, h)
            cell.fill = cls_hdr_fill
            cell.font = cls_hdr_font
            cell.alignment = Alignment(horizontal="center")

        for ri, sample in enumerate(sorted(pairs), 3):
            emu_log = self.work_dir / "emu_output" / sample / f"{sample}_emu.log"
            stats = parse_emu_log(emu_log)
            s_meta = sample_meta.get(sample, {})
            display_name = s_meta.get("name") or display_sample_name(sample)

            ws2.cell(ri, 1, display_name)
            ws2.cell(ri, 2, f"=D{ri}-C{ri}")
            ws2.cell(ri, 3, stats["unclassified"])
            ws2.cell(ri, 4, stats["mapped"])
            ws2.cell(ri, 5, f"=IF(D{ri}>0,(D{ri}-C{ri})/D{ri},0)")
            ws2.cell(ri, 6, f"=IF(D{ri}>0,C{ri}/D{ri},0)")
            ws2.cell(ri, 5).number_format = "0.00%"
            ws2.cell(ri, 6).number_format = "0.00%"

        for col, width in zip("ABCDEF", [28, 18, 22, 22, 15, 15]):
            ws2.column_dimensions[col].width = width

        cls_path = self.work_dir / "reports" / "emu_classification.xlsx"
        wb2.save(cls_path)
        self.write_log(f"EMU classification report: {cls_path.name}")

    def generate_krona_plot(self, sample):
        result = _rpt.generate_krona_for_sample(self.work_dir, sample, PIPELINE_ENV)
        if result:
            self.write_log(f"Krona plot: {result.name}")
        else:
            self.write_log(f"Krona plot skipped for {sample} (ktImportText unavailable or no data)")

    def generate_clinical_report_step(self, pairs):
        with db() as con:
            job = con.execute("SELECT * FROM jobs WHERE id=?", (self.job_id,)).fetchone()
        result = _rpt.generate_clinical_report(dict(job), pairs, self.work_dir)
        self.write_log(f"Clinical report: {result.name}")

    def organize_results(self, pairs):
        organize_result_folders(self.work_dir, pairs.keys())
        self.write_log(f"organized downloadable result folders: {self.work_dir / 'results'}")


class ONTPipelineRunner:
    """16S Long Read (Oxford Nanopore) pipeline runner.

    Flow per sample:
      1. nextflow epi2me-labs/wf-16s  →  host removal + alignment
      2. samtools fastq BAM            →  clean reads
      3. EMU abundance (--type map-ont)→  taxonomic classification
      4. ktImportText                  →  Krona interactive plot
    Then: clinical HTML report.
    Completely separate from PipelineRunner — no shared state.
    """

    def __init__(self, job_id):
        self.job_id = job_id
        with db() as con:
            self.job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        self.work_dir = Path(self.job["work_dir"])
        self.upload_dir = self.work_dir / "uploads"
        self.log_path = self.work_dir / "pipeline.log"
        self.started = time.time()
        self.total_steps = max(1, int(self.job["total_steps"]))
        self._cancel_event = threading.Event()
        self._current_proc = None
        self._proc_lock = threading.Lock()
        self._samples = {}

    def cancel(self):
        self._cancel_event.set()
        with self._proc_lock:
            if self._current_proc and self._current_proc.poll() is None:
                self._current_proc.kill()

    def run(self):
        _running_runners[self.job_id] = self
        self._log_header()
        try:
            self.update("running", "Starting ONT pipeline", 0)
            samples = self.find_single_files()
            self._samples = samples
            self.prepare_dirs()
            for sample, input_path in samples.items():
                self.run_nextflow(sample, input_path)
                self.bam_to_fastq(sample)
                self.run_emu_ont(sample)
                self.step(f"Krona plot: {sample}", None,
                          action=lambda s=sample: self.generate_krona_plot(s))
            self.step("EMU results report", None,
                      action=lambda: self.generate_emu_excel(samples))
            self.step("Clinical report", None,
                      action=lambda: self.generate_clinical_report_step(samples))
            self.organize_results(samples)
            self.update("completed", "Completed", self.total_steps, eta=0)
            with db() as con:
                con.execute("UPDATE jobs SET completed_at=? WHERE id=?", (now_iso(), self.job_id))
                con.commit()
            self._log_summary("COMPLETED")
        except JobCancelled:
            self.write_log("ONT pipeline cancelled by user")
            self.fail_current_step()
            with db() as con:
                con.execute(
                    "UPDATE jobs SET status='cancelled', current_step='Cancelled', error=?, completed_at=? WHERE id=?",
                    ("Cancelled by user", now_iso(), self.job_id),
                )
                con.commit()
            self._log_summary("CANCELLED")
        except Exception as exc:
            self.write_log(f"ERROR: {exc}")
            self.fail_current_step()
            with db() as con:
                con.execute(
                    "UPDATE jobs SET status='failed', current_step=?, error=?, completed_at=? WHERE id=?",
                    ("Failed", str(exc), now_iso(), self.job_id),
                )
                con.commit()
            self._log_summary("FAILED")
        finally:
            _running_runners.pop(self.job_id, None)

    # ── Pipeline steps ─────────────────────────────────────────────────────

    def find_single_files(self):
        """Return {sample_name: input_path_str} for each ONT sample.

        Folder structure (preferred):
          uploads/barcode01/file1.fastq.gz   →  sample 'barcode01', input = uploads/barcode01/
          uploads/barcode02/file1.fastq.gz   →  sample 'barcode02', input = uploads/barcode02/

        Flat files (legacy single-file upload):
          uploads/sample.fastq.gz            →  sample 'sample', input = uploads/sample.fastq.gz
        """
        samples = {}
        # First pass: collect subdirectory-based samples
        for item in sorted(self.upload_dir.iterdir()):
            if item.is_dir():
                fastqs = [f for f in item.iterdir()
                          if f.is_file() and (f.name.endswith(".fastq.gz") or f.name.endswith(".fq.gz"))]
                if fastqs:
                    samples[item.name] = str(item)  # pass the directory to nextflow --fastq
        # Second pass: flat files (if no subdirectories found)
        if not samples:
            for item in sorted(self.upload_dir.iterdir()):
                if item.is_file():
                    key = sample_key_ont(item.name)
                    if key:
                        samples[key] = str(item)
        if not samples:
            raise RuntimeError(
                "No FASTQ files found in uploads. "
                "Upload a barcode folder (containing .fastq.gz files) or individual .fastq.gz files."
            )
        return samples

    def prepare_dirs(self):
        for folder in ("nextflow_out", "emu_input", "emu_output", "reports", "results"):
            (self.work_dir / folder).mkdir(parents=True, exist_ok=True)

    def run_nextflow(self, sample, input_path):
        """Step 1 from ont_script_final.sh — run epi2me-labs/wf-16s via ont_nextflow env.

        ont_nextflow env provides Java 21 (satisfies launcher >=17 check and
        Groovy 3.x in Nextflow 23.10.1 which fails on Java 23+).
        NXF_VER=23.10.1 pins the workflow engine to be compatible with wf-16s v1.6.1.
        -c /dev/null overrides any local nextflow configs.
        """
        sample_out = self.work_dir / "nextflow_out" / sample
        sample_out.mkdir(parents=True, exist_ok=True)
        log_file   = sample_out / "nextflow.log"

        ont_nxf_bin = os.path.join(_conda_root, "envs", "ont_nextflow", "bin")

        nxf_cmd = " ".join([
            shq(NXF_CMD),
            "run", "epi2me-labs/wf-16s",
            "-profile", "standard",
            "--fastq",            shq(str(input_path)),
            "--classifier",       "minimap2",
            "--database_set",     "ncbi_16s_18s",
            "--exclude_host",     shq(str(HOST_REF)),
            "--output_unclassified",
            "--keep_bam",
            "--out_dir",          shq(str(sample_out)),
            "-c", "/dev/null",
        ])
        bash_cmd = (
            f"export PATH={shq(ont_nxf_bin)}:$PATH && "
            f"NXF_VER={NXF_VER} {nxf_cmd} 2>&1 | tee {shq(str(log_file))}"
        )
        self.step(f"Nextflow wf-16s: {sample}", ["bash", "-c", bash_cmd], nextflow_log=log_file)

    def bam_to_fastq(self, sample):
        """Step 2 from ont_script_final.sh — find *.unmapped.bam, convert to clean_host_removed.fq.gz."""
        sample_out = self.work_dir / "nextflow_out" / sample
        dst_dir    = self.work_dir / "emu_input"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / f"{sample}.fq.gz"

        # Mirror the script: find *.unmapped.bam OR *unmapped*.bam
        unmapped_bams = (
            list(sample_out.rglob("*.unmapped.bam")) +
            [f for f in sample_out.rglob("*unmapped*.bam")
             if f not in list(sample_out.rglob("*.unmapped.bam"))]
        )
        if not unmapped_bams:
            raise RuntimeError(
                f"unmapped.bam not found for {sample} in {sample_out}. "
                "Check the Nextflow wf-16s output."
            )
        unmapped_bam = unmapped_bams[0]
        self.write_log(f"  Found unmapped BAM: {unmapped_bam.name}")
        self.step(
            f"BAM to FASTQ: {sample}",
            [
                "bash", "-c",
                f"samtools fastq -@ {ONT_THREADS} {shq(str(unmapped_bam))} | gzip -c > {shq(str(dst))}",
            ],
        )
        self.write_log(f"  Clean FASTQ → emu_input/{sample}.fq.gz")

    def run_emu_ont(self, sample):
        """Step 3 from ont_script_final.sh — EMU via emu_clean conda env, map-ont."""
        out_dir  = self.work_dir / "emu_output" / sample
        out_dir.mkdir(parents=True, exist_ok=True)
        input_fq = self.work_dir / "emu_input" / f"{sample}.fq.gz"
        emu_log  = out_dir / f"{sample}_emu.log"
        conda_exe = str(Path(_conda_bin) / "conda")

        with emu_log.open("w", encoding="utf-8") as lf:
            lf.write(f"{now_iso()} ===== EMU ONT RUN STARTED =====\n")
            lf.write(f"{now_iso()} Sample  : {sample}\n")
            lf.write(f"{now_iso()} EMU CMD : conda run -n emu_clean {ONT_EMU_CMD}\n")
            lf.write(f"{now_iso()} Database: {ONT_EMU_DB}\n")
            lf.write(f"{now_iso()} Threads : {ONT_THREADS}\n")
            lf.write("-" * 50 + "\n")

        self.step(
            f"EMU abundance: {sample}",
            [
                conda_exe, "run", "--no-capture-output", "-n", "emu_clean",
                str(ONT_EMU_CMD), "abundance", str(input_fq),
                "--type",             "map-ont",
                "--db",               str(ONT_EMU_DB),
                "--output-dir",       str(out_dir),
                "--min-abundance",    "0.0001",
                "--keep-counts",
                "--keep-read-assignments",
                "--output-unclassified",
                "--threads",          str(ONT_THREADS),
                "-K",                 "200000000",
            ],
            output_log=emu_log,
        )
        with emu_log.open("a", encoding="utf-8") as lf:
            lf.write(f"\n{now_iso()} ✅ EMU ONT COMPLETED\n")
            lf.write(f"{now_iso()} ===== EMU RUN FINISHED =====\n")

    def generate_krona_plot(self, sample):
        result = _rpt.generate_krona_for_sample(self.work_dir, sample, PIPELINE_ENV)
        if result:
            self.write_log(f"Krona plot: {result.name}")
        else:
            self.write_log(f"Krona plot skipped for {sample} (ktImportText unavailable or no data)")

    def generate_emu_excel(self, samples):
        """Generate per-sample rel-abundance Excel + classification summary — identical format to short-read."""
        try:
            from openpyxl import Workbook
            from openpyxl.styles import Font, PatternFill, Alignment
            from openpyxl.utils import get_column_letter
        except ImportError as exc:
            raise RuntimeError("openpyxl is required for EMU Excel reports") from exc

        try:
            sample_meta = json.loads(self.job["sample_metadata"] or "{}") if self.job["sample_metadata"] else {}
        except (json.JSONDecodeError, ValueError):
            sample_meta = {}

        run_number = self.job["run_number"] or "Run"
        library    = self.job["library_used"] or "Library"
        import csv

        # ── Per-sample abundance Excel ────────────────────────────────────
        for sample in sorted(samples):
            out_dir   = self.work_dir / "emu_output" / sample
            tsv_files = sorted(out_dir.glob("*_rel-abundance.tsv"))
            if not tsv_files:
                self.write_log(f"  no rel-abundance TSV for {sample}, skipping Excel")
                continue
            with open(tsv_files[0], encoding="utf-8", newline="") as f:
                reader   = csv.reader(f, delimiter="\t")
                raw_hdrs = next(reader)
                data_rows = [r for r in reader if any(c.strip() for c in r)]
            try:
                data_rows.sort(key=lambda r: float(r[1]) if len(r) > 1 and r[1] else 0, reverse=True)
            except ValueError:
                pass

            new_hdrs = raw_hdrs[:3] + ["Abundance %"] + raw_hdrs[3:]
            wb = Workbook()
            ws = wb.active
            ws.title = tsv_files[0].name[:31]
            for ci, h in enumerate(new_hdrs, 1):
                ws.cell(1, ci, h)
            for ri, row in enumerate(data_rows, 2):
                tax_val = row[0] if row else ""
                try: tax_val = int(tax_val)
                except (ValueError, TypeError): pass
                ws.cell(ri, 1, tax_val)
                try: ws.cell(ri, 2).value = float(row[1]) if len(row) > 1 and row[1] else 0
                except ValueError: ws.cell(ri, 2, row[1] if len(row) > 1 else "")
                ws.cell(ri, 3, row[2] if len(row) > 2 else "")
                ws.cell(ri, 4, f"=B{ri}*100")
                for ci, val in enumerate(row[3:], 5):
                    ws.cell(ri, ci, val)
            last_col = get_column_letter(len(new_hdrs))
            ws.auto_filter.ref = f"A1:{last_col}{len(data_rows) + 1}"
            ws.column_dimensions["A"].width = 10
            ws.column_dimensions["B"].width = 13
            ws.column_dimensions["C"].width = 36
            ws.column_dimensions["D"].width = 15
            for ci in range(5, len(new_hdrs) + 1):
                ws.column_dimensions[get_column_letter(ci)].width = 22
            excel_path = out_dir / f"{sample}_rel-abundance.xlsx"
            wb.save(excel_path)
            self.write_log(f"  EMU abundance Excel: {excel_path.name}")

        # ── Classification summary Excel ──────────────────────────────────
        wb2 = Workbook()
        ws2 = wb2.active
        ws2.title = "Classification"
        ws2.merge_cells("A1:F1")
        ws2["A1"] = f"{run_number}-ONT 16S Metagenomics - {library} Library details"
        ws2["A1"].font = Font(bold=True, size=12)
        ws2["A1"].alignment = Alignment(horizontal="center")
        cls_fill = PatternFill(start_color="167D7F", end_color="167D7F", fill_type="solid")
        cls_font = Font(bold=True, color="FFFFFF", name="Calibri")
        for ci, h in enumerate(["Sample", "Classified Reads", "Unclassified Reads", "Total Mapped Reads", "Classified %", "Unclassified %"], 1):
            cell = ws2.cell(2, ci, h)
            cell.fill = cls_fill; cell.font = cls_font
            cell.alignment = Alignment(horizontal="center")
        for ri, sample in enumerate(sorted(samples), 3):
            emu_log  = self.work_dir / "emu_output" / sample / f"{sample}_emu.log"
            stats    = parse_emu_log(emu_log)
            s_meta   = sample_meta.get(sample, {})
            disp     = s_meta.get("name") or display_sample_name(sample)
            ws2.cell(ri, 1, disp)
            ws2.cell(ri, 2, f"=D{ri}-C{ri}")
            ws2.cell(ri, 3, stats["unclassified"])
            ws2.cell(ri, 4, stats["mapped"])
            ws2.cell(ri, 5, f"=IF(D{ri}>0,(D{ri}-C{ri})/D{ri},0)")
            ws2.cell(ri, 6, f"=IF(D{ri}>0,C{ri}/D{ri},0)")
            ws2.cell(ri, 5).number_format = "0.00%"
            ws2.cell(ri, 6).number_format = "0.00%"
        for col, w in zip("ABCDEF", [28, 18, 22, 22, 15, 15]):
            ws2.column_dimensions[col].width = w
        cls_path = self.work_dir / "reports" / "emu_classification.xlsx"
        wb2.save(cls_path)
        self.write_log(f"ONT EMU classification report: {cls_path.name}")

    def generate_clinical_report_step(self, samples):
        with db() as con:
            job = con.execute("SELECT * FROM jobs WHERE id=?", (self.job_id,)).fetchone()
        result = _rpt.generate_clinical_report(dict(job), {s: None for s in samples}, self.work_dir)
        self.write_log(f"Clinical report: {result.name}")

    def organize_results(self, samples):
        organize_ont_result_folders(self.work_dir, samples.keys())
        self.write_log(f"Organized ONT result folders: {self.work_dir / 'results'}")

    # ── Shared infrastructure (mirrors PipelineRunner exactly) ─────────────

    _NXF_PROGRESS_RE = re.compile(r"\[\s*\d{1,3}%\]\s*(\d+)\s+of\s+(\d+)")

    def _nextflow_progress_fraction(self, log_path):
        """Best-effort fraction (0..1) of Nextflow sub-processes completed so far.

        Parses the most recent `executor >` status block wf-16s prints (e.g.
        `[ 50%] 1 of 2`) so the progress bar can move smoothly during the long
        single "Nextflow wf-16s" step instead of sitting at 0% until it exits.
        """
        try:
            with log_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 65536))
                text = handle.read().decode("utf-8", errors="ignore")
        except OSError:
            return None
        block_start = text.rfind("executor >")
        if block_start == -1:
            return None
        matches = self._NXF_PROGRESS_RE.findall(text[block_start:])
        if not matches:
            return None
        done = sum(int(a) for a, _ in matches)
        total = sum(int(b) for _, b in matches)
        if total == 0:
            return None
        return done / total

    def update(self, status, step_name, completed, eta=None, sub_progress=0.0):
        elapsed = max(1, int(time.time() - self.started))
        effective = completed + sub_progress
        if eta is None and effective > 0:
            avg = elapsed / effective
            eta = max(0, int(avg * (self.total_steps - effective)))
        progress = round((effective / self.total_steps) * 100, 1)
        with db() as con:
            con.execute(
                "UPDATE jobs SET status=?, current_step=?, completed_steps=?, progress=?, eta_seconds=?, started_at=COALESCE(started_at, ?) WHERE id=?",
                (status, step_name, completed, progress, eta, now_iso(), self.job_id),
            )
            con.commit()

    def write_log(self, message):
        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{now_iso()}] {message}\n")

    def step(self, label, command, action=None, output_log=None, nextflow_log=None):
        if self._cancel_event.is_set():
            raise JobCancelled(f"Cancelled before {label}")
        self.mark_step(label, "running")
        self.update("running", label, self.completed_steps())
        self.write_log(f">>> START: {label}")
        if action:
            try:
                action()
            except JobCancelled:
                self.mark_step(label, "failed")
                raise
            except Exception as exc:
                self.mark_step(label, "failed")
                self.write_log(f"<<< FAILED: {label} — {exc}")
                raise
        else:
            self.write_log("$ " + " ".join(str(c) for c in command))
            log_target = Path(output_log) if output_log else self.log_path
            with log_target.open("a", encoding="utf-8") as log:
                proc = subprocess.Popen(
                    command, cwd=self.work_dir,
                    stdout=log, stderr=subprocess.STDOUT,
                    text=True, env=PIPELINE_ENV,
                )
                with self._proc_lock:
                    self._current_proc = proc
                last_poll = 0.0
                try:
                    while True:
                        try:
                            code = proc.wait(timeout=0.5)
                            break
                        except subprocess.TimeoutExpired:
                            if self._cancel_event.is_set():
                                proc.kill()
                                proc.wait()
                                self.mark_step(label, "failed")
                                self.write_log(f"<<< CANCELLED: {label}")
                                raise JobCancelled(f"{label} cancelled")
                            if nextflow_log is None:
                                continue
                            now = time.time()
                            if now - last_poll >= 2:
                                last_poll = now
                                frac = self._nextflow_progress_fraction(nextflow_log)
                                if frac is not None:
                                    self.update("running", label, self.completed_steps(), sub_progress=frac)
                finally:
                    with self._proc_lock:
                        self._current_proc = None
            if code != 0:
                self.mark_step(label, "failed")
                self.write_log(f"<<< FAILED: {label} (exit code {code})")
                raise RuntimeError(f"{label} failed with exit code {code}")
        self.mark_step(label, "completed")
        self.write_log(f"<<< DONE:   {label}")
        self.update("running", label, self.completed_steps() + 1)

    def mark_step(self, label, status):
        field = "started_at" if status == "running" else "completed_at" if status in ("completed", "failed") else None
        with db() as con:
            if field:
                con.execute(
                    f"UPDATE job_steps SET status=?, {field}=COALESCE({field}, ?) WHERE job_id=? AND label=?",
                    (status, now_iso(), self.job_id, label),
                )
            else:
                con.execute("UPDATE job_steps SET status=? WHERE job_id=? AND label=?", (status, self.job_id, label))
            con.commit()

    def fail_current_step(self):
        with db() as con:
            row = con.execute("SELECT current_step FROM jobs WHERE id=?", (self.job_id,)).fetchone()
            if row and row["current_step"]:
                con.execute(
                    "UPDATE job_steps SET status='failed', completed_at=COALESCE(completed_at, ?) WHERE job_id=? AND label=? AND status='running'",
                    (now_iso(), self.job_id, row["current_step"]),
                )
                con.commit()

    def completed_steps(self):
        with db() as con:
            row = con.execute("SELECT completed_steps FROM jobs WHERE id=?", (self.job_id,)).fetchone()
            return int(row["completed_steps"])

    def _log_header(self):
        sep = "=" * 68
        self.write_log(sep)
        self.write_log(f"JOB {self.job_id}  [ONT 16S Long Read]  STARTED")
        self.write_log(f"Run: {self.job['run_number'] or '-'}  |  Library: {self.job['library_used'] or '-'}")
        self.write_log(f"Tool PATH: {PIPELINE_ENV['PATH'].split(':')[0]}")
        self.write_log(sep)

    def _log_summary(self, final_status):
        with db() as con:
            steps = con.execute(
                "SELECT label, status FROM job_steps WHERE job_id=? ORDER BY step_order",
                (self.job_id,),
            ).fetchall()
        sep = "=" * 68
        self.write_log("")
        self.write_log(sep)
        self.write_log(f"JOB {self.job_id}  [ONT]  {final_status}")
        self.write_log("-" * 68)
        for s in steps:
            mark = "PASS" if s["status"] == "completed" else ("FAIL" if s["status"] == "failed" else s["status"].upper())
            self.write_log(f"  [{mark:8}]  {s['label']}")
        self.write_log(sep)


def shq(value):
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


class App(BaseHTTPRequestHandler):
    server_version = "ClinicalMetagenomicsWeb/1.0"

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        user = self.current_user()
        if path == "/":
            self.redirect("/dashboard" if user else "/login")
        elif path == "/login":
            self.html(login_page())
        elif path == "/logout":
            self.logout(user)
        elif path == "/dashboard":
            self.require_user(user) and self.html(app_page(user, "dashboard"))
        elif path == "/admin":
            self.require_admin(user) and self.html(app_page(user, "admin"))
        elif path == "/security":
            self.require_user(user) and self.html(app_page(user, "security"))
        elif path == "/history":
            self.require_user(user) and self.html(app_page(user, "history"))
        elif path.startswith("/api/"):
            self.api_get(path, user, urllib.parse.parse_qs(parsed.query))
        elif path.startswith("/download/jobs/"):
            self.require_user(user) and self.download_job_file(path, urllib.parse.parse_qs(parsed.query), user)
        elif path.startswith("/static/"):
            self.static(path.removeprefix("/static/"))
        else:
            self.not_found()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        user = self.current_user()
        if path == "/login":
            self.handle_login()
        elif path == "/api/upload":
            self.require_user(user) and self.handle_upload(user)
        elif path == "/api/upload_ont":
            self.require_user(user) and self.handle_upload_ont(user)
        elif path == "/api/users":
            self.require_admin(user) and self.create_user(user)
        elif path.startswith("/api/users/") and path.endswith("/delete"):
            self.require_admin(user) and self.delete_user(path, user)
        elif path.startswith("/api/jobs/") and path.endswith("/cancel"):
            self.require_user(user) and self.cancel_job(path, user)
        elif path.startswith("/api/jobs/") and path.endswith("/archive"):
            self.require_user(user) and self.archive_job(path, user)
        elif path.startswith("/api/jobs/") and path.endswith("/delete"):
            self.require_user(user) and self.delete_job(path, user)
        elif path == "/api/password":
            self.require_user(user) and self.change_password(user)
        else:
            self.not_found()

    def current_user(self):
        raw = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie(raw)
        token = jar["session"].value if "session" in jar else ""
        if not token:
            return None
        with db() as con:
            row = con.execute(
                "SELECT users.* FROM sessions JOIN users ON users.id=sessions.user_id WHERE token=? AND expires_at>? AND active=1",
                (token, int(time.time())),
            ).fetchone()
        return row

    def handle_login(self):
        length = int(self.headers.get("Content-Length", "0"))
        data = urllib.parse.parse_qs(self.rfile.read(length).decode())
        username = data.get("username", [""])[0].strip()
        password = data.get("password", [""])[0]
        with db() as con:
            user = con.execute("SELECT * FROM users WHERE username=? AND active=1", (username,)).fetchone()
            if not user or not verify_password(password, user["password_hash"]):
                audit(None, "login_failed", username, self.client_address[0])
                self.html(login_page("Invalid username or password"), status=401)
                return
            token = secrets.token_urlsafe(32)
            con.execute(
                "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user["id"], now_iso(), int(time.time()) + SESSION_SECONDS),
            )
            con.commit()
        audit(user, "login", "Successful login", self.client_address[0])
        self.send_response(303)
        self.send_header("Location", "/dashboard")
        self.send_header("Set-Cookie", f"session={token}; HttpOnly; SameSite=Lax; Path=/; Max-Age={SESSION_SECONDS}")
        self.end_headers()

    def logout(self, user):
        raw = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie(raw)
        token = jar["session"].value if "session" in jar else ""
        if token:
            with db() as con:
                con.execute("DELETE FROM sessions WHERE token=?", (token,))
                con.commit()
        if user:
            audit(user, "logout", "User logged out", self.client_address[0])
        self.send_response(303)
        self.send_header("Location", "/login")
        self.send_header("Set-Cookie", "session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")
        self.end_headers()

    def handle_upload(self, user):
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_UPLOAD_BYTES:
            self.json({"error": "Upload is too large"}, 413)
            return
        ctype = self.headers.get("Content-Type", "")
        boundary = ctype.split("boundary=", 1)[-1] if "boundary=" in ctype else ""
        if not boundary:
            self.json({"error": "Invalid multipart upload"}, 400)
            return
        # Stream body to a temp file to avoid holding large uploads in RAM
        import tempfile as _tf
        with _tf.TemporaryFile() as tmp:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(4 * 1024 * 1024, remaining))
                if not chunk:
                    break
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.seek(0)
            body = tmp.read()
        message = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + ctype.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        )
        del body  # free RAM before we start writing files to disk
        files = []
        fields = {}
        for part in message.iter_parts():
            filename = part.get_filename()
            if filename:
                files.append((safe_filename(filename), part.get_payload(decode=True) or b""))
            elif part.get_param("name", header="content-disposition"):
                fields[part.get_param("name", header="content-disposition")] = (part.get_payload(decode=True) or b"").decode().strip()
        if not files:
            self.json({"error": "No FASTQ files were uploaded"}, 400)
            return
        bad = [name for name, _ in files if not (name.endswith(".fastq.gz") or name.endswith(".fq.gz"))]
        if bad:
            self.json({"error": "Only .fastq.gz and .fq.gz files are accepted", "files": bad}, 400)
            return
        samples = {}
        for name, _ in files:
            key = sample_key(name)
            if not key:
                continue
            slot = "R1" if "_R1." in name else "R2"
            samples.setdefault(key, set()).add(slot)
        if not samples:
            self.json({"error": "Files must be named with _R1/_R2 paired-end suffixes"}, 400)
            return
        incomplete = [sample for sample, slots in samples.items() if slots != {"R1", "R2"}]
        if incomplete:
            self.json({"error": "Every sample must include both R1 and R2 files", "samples": incomplete}, 400)
            return
        if len(samples) > 10:
            self.json({"error": f"Maximum 10 sample pairs per job ({len(samples)} detected). Please split into smaller batches."}, 400)
            return
        sample_names = sorted(samples)
        step_labels = build_step_labels(sample_names)
        run_number = fields.get("run_number", "")
        library_used = fields.get("library_used", "")
        sample_type = fields.get("sample_type", "Endo tissue") or "Endo tissue"
        sample_name = fields.get("sample_name", "")
        try:
            sample_metadata = json.loads(fields.get("sample_metadata", "{}") or "{}")
        except (json.JSONDecodeError, ValueError):
            sample_metadata = {}

        created = now_iso()
        with db() as con:
            cur = con.execute(
                "INSERT INTO jobs(user_id, status, input_file_count, sample_count, total_steps, created_at, work_dir, current_step, run_number, library_used, sample_type, sample_name, sample_metadata) VALUES (?, 'queued', ?, ?, ?, ?, ?, 'Queued', ?, ?, ?, ?, ?)",
                (user["id"], len(files), len(samples), len(step_labels), created, "", run_number, library_used, sample_type, sample_name, json.dumps(sample_metadata)),
            )
            job_id = cur.lastrowid
            work_dir = JOBS_DIR / f"job_{job_id:06d}"
            upload_dir = work_dir / "uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            for name, payload in files:
                target = upload_dir / name
                target.write_bytes(payload)
                con.execute(
                    "INSERT INTO job_files(job_id, original_name, stored_name, size_bytes) VALUES (?, ?, ?, ?)",
                    (job_id, name, str(target), len(payload)),
                )
            for order, label in enumerate(step_labels, start=1):
                con.execute(
                    "INSERT INTO job_steps(job_id, step_order, label, status) VALUES (?, ?, ?, 'queued')",
                    (job_id, order, label),
                )
            con.execute("UPDATE jobs SET work_dir=? WHERE id=?", (str(work_dir), job_id))
            con.commit()
        audit(user, "job_submitted", f"Job {job_id}: {len(files)} files, {len(samples)} sample names, run={run_number}, library={library_used}, sample_name={sample_name}", self.client_address[0])
        threading.Thread(target=PipelineRunner(job_id).run, daemon=True).start()
        self.json({"job_id": job_id})

    def handle_upload_ont(self, user):
        """Accept single-end Nanopore FASTQ files and start an ONT pipeline job."""
        length = int(self.headers.get("Content-Length", "0"))
        if length > MAX_UPLOAD_BYTES:
            self.json({"error": "Upload is too large"}, 413)
            return
        ctype = self.headers.get("Content-Type", "")
        boundary = ctype.split("boundary=", 1)[-1] if "boundary=" in ctype else ""
        if not boundary:
            self.json({"error": "Invalid multipart upload"}, 400)
            return
        import tempfile as _tf
        with _tf.TemporaryFile() as tmp:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(4 * 1024 * 1024, remaining))
                if not chunk:
                    break
                tmp.write(chunk)
                remaining -= len(chunk)
            tmp.seek(0)
            body = tmp.read()
        message = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + ctype.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
        )
        del body
        files = []
        fields = {}
        for part in message.iter_parts():
            filename = part.get_filename()
            if filename:
                files.append((safe_filename(filename), part.get_payload(decode=True) or b""))
            elif part.get_param("name", header="content-disposition"):
                fields[part.get_param("name", header="content-disposition")] = (
                    part.get_payload(decode=True) or b""
                ).decode().strip()
        if not files:
            self.json({"error": "No FASTQ files were uploaded"}, 400)
            return
        # Filter to only FASTQ files (folder picker may include non-FASTQ files)
        fastq_files = [
            (n, p) for n, p in files
            if n.lower().endswith(".fastq.gz") or n.lower().endswith(".fq.gz")
        ]
        if not fastq_files:
            self.json({"error": "No .fastq.gz or .fq.gz files found in the upload."}, 400)
            return

        run_number   = fields.get("run_number", "")
        library_used = fields.get("library_used", "")
        sample_type  = fields.get("sample_type", "Nanopore") or "Nanopore"
        # sample_name field is used as the fallback name when flat files (no folder) are uploaded
        explicit_sample_name = fields.get("sample_name", "").strip()
        try:
            sample_metadata = json.loads(fields.get("sample_metadata", "{}") or "{}")
        except (json.JSONDecodeError, ValueError):
            sample_metadata = {}

        # Derive the fallback name for flat files: user-supplied → run_number → "ONT_Sample"
        flat_name_raw = explicit_sample_name or run_number or "ONT_Sample"
        flat_sample_name = re.sub(r"[^A-Za-z0-9._-]+", "_", flat_name_raw).strip("._") or "ONT_Sample"

        # Group files by folder structure.
        # safe_ont_path returns "folder/file.fastq.gz" (with folder) or "file.fastq.gz" (flat).
        # Flat files ALL go into the same flat_sample_name bucket — they are chunks of ONE sample.
        samples: dict[str, list[str]] = {}
        safe_rels: dict[str, str] = {}  # orig_name → stored relative path
        for orig_name, _ in fastq_files:
            safe_rel = safe_ont_path(orig_name)
            parts = safe_rel.split("/")
            if len(parts) >= 2:
                sample_n = parts[0]          # folder name = sample
            else:
                sample_n = flat_sample_name  # all flat files → one sample
                safe_rel = f"{flat_sample_name}/{safe_filename(parts[0])}"
            samples.setdefault(sample_n, []).append(safe_rel)
            safe_rels[orig_name] = safe_rel

        if not samples:
            self.json({"error": "Cannot detect sample names from the uploaded files."}, 400)
            return
        if len(samples) > 10:
            self.json({"error": f"Maximum 10 samples per job ({len(samples)} detected). Split into smaller batches."}, 400)
            return

        sample_names = sorted(samples)
        step_labels  = build_ont_step_labels(sample_names)
        created      = now_iso()

        with db() as con:
            cur = con.execute(
                "INSERT INTO jobs(user_id, status, input_file_count, sample_count, total_steps, "
                "created_at, work_dir, current_step, run_number, library_used, sample_type, "
                "sample_name, sample_metadata, pipeline_type) "
                "VALUES (?, 'queued', ?, ?, ?, ?, ?, 'Queued', ?, ?, ?, ?, ?, 'long_read')",
                (
                    user["id"], len(fastq_files), len(samples), len(step_labels), created,
                    "", run_number, library_used, sample_type,
                    sample_names[0] if sample_names else "",
                    json.dumps(sample_metadata),
                ),
            )
            job_id   = cur.lastrowid
            work_dir = JOBS_DIR / f"job_{job_id:06d}"
            upload_dir = work_dir / "uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            # Store each file in its sample subfolder
            for orig_name, payload in fastq_files:
                safe_rel = safe_rels[orig_name]
                target   = upload_dir / safe_rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                con.execute(
                    "INSERT INTO job_files(job_id, original_name, stored_name, size_bytes) VALUES (?, ?, ?, ?)",
                    (job_id, orig_name, str(target), len(payload)),
                )
            for order, label in enumerate(step_labels, start=1):
                con.execute(
                    "INSERT INTO job_steps(job_id, step_order, label, status) VALUES (?, ?, ?, 'queued')",
                    (job_id, order, label),
                )
            con.execute("UPDATE jobs SET work_dir=? WHERE id=?", (str(work_dir), job_id))
            con.commit()
        audit(
            user, "ont_job_submitted",
            f"Job {job_id}: {len(files)} ONT files, {len(samples)} samples, run={run_number}",
            self.client_address[0],
        )
        threading.Thread(target=ONTPipelineRunner(job_id).run, daemon=True).start()
        self.json({"job_id": job_id})

    def api_get(self, path, user, query=None):
        if not self.require_user(user):
            return
        if path == "/api/jobs":
            include_history = query and query.get("history", ["0"])[0] == "1"
            include_all = query and query.get("all", ["0"])[0] == "1"
            pipe_type = query.get("type", [None])[0] if query else None
            archived_filter = "" if include_all else "AND jobs.archived=1" if include_history else "AND jobs.archived=0"
            type_filter = "AND jobs.pipeline_type=?" if pipe_type in ("short_read", "long_read") else ""
            extra_params = [pipe_type] if pipe_type in ("short_read", "long_read") else []
            with db() as con:
                if user["role"] == "admin":
                    rows = con.execute(
                        f"SELECT jobs.*, users.username FROM jobs JOIN users ON users.id=jobs.user_id WHERE 1=1 {archived_filter} {type_filter} ORDER BY jobs.id DESC LIMIT 100",
                        extra_params,
                    ).fetchall()
                else:
                    rows = con.execute(
                        f"SELECT jobs.*, users.username FROM jobs JOIN users ON users.id=jobs.user_id WHERE user_id=? {archived_filter} {type_filter} ORDER BY jobs.id DESC LIMIT 100",
                        [user["id"]] + extra_params,
                    ).fetchall()
            self.json({"jobs": [dict(r) for r in rows]})
        elif path.startswith("/api/jobs/") and path.endswith("/report"):
            job_id = int(path.split("/")[3])
            job = self.job_for_user(job_id, user)
            if not job:
                self.json({"error": "Not found"}, 404)
                return
            report_path = Path(job["work_dir"]) / "reports" / "clinical_report.html"
            if not report_path.exists():
                self.html("<html><body><p>Clinical report not yet generated. Run the pipeline to completion.</p></body></html>", 404)
                return
            payload = report_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif path.startswith("/api/jobs/") and path.endswith("/detail"):
            job_id = int(path.split("/")[3])
            job = self.job_for_user(job_id, user)
            if not job:
                self.json({"error": "Not found"}, 404)
                return
            with db() as con:
                steps = con.execute("SELECT label, status, started_at, completed_at FROM job_steps WHERE job_id=? ORDER BY step_order", (job_id,)).fetchall()
            self.json({"job": dict(job), "steps": [dict(r) for r in steps], "outputs": output_files_for_job(job)})
        elif path.startswith("/api/jobs/") and path.endswith("/log"):
            job_id = int(path.split("/")[3])
            job = self.job_for_user(job_id, user)
            if not job:
                self.json({"error": "Not found"}, 404)
                return
            log = Path(job["work_dir"]) / "pipeline.log"
            self.text(log.read_text(encoding="utf-8")[-20000:] if log.exists() else "")
        elif path == "/api/users":
            if not self.require_admin(user):
                return
            with db() as con:
                rows = con.execute("SELECT id, username, role, created_at, active FROM users ORDER BY username").fetchall()
            self.json({"users": [dict(r) for r in rows]})
        elif path == "/api/audit":
            if not self.require_admin(user):
                return
            with db() as con:
                rows = con.execute("SELECT * FROM audit_events ORDER BY id DESC LIMIT 250").fetchall()
            self.json({"events": [dict(r) for r in rows]})
        else:
            self.not_found()

    def cancel_job(self, path, user):
        job_id = int(path.split("/")[3])
        job = self.job_for_user(job_id, user)
        if not job:
            self.json({"error": "Not found"}, 404)
            return
        if job["status"] != "running":
            self.json({"error": "Job is not currently running"}, 400)
            return
        runner = _running_runners.get(job_id)
        if runner:
            runner.cancel()
        else:
            with db() as con:
                con.execute(
                    "UPDATE jobs SET status='cancelled', current_step='Cancelled', error=?, completed_at=? WHERE id=? AND status='running'",
                    ("Cancelled by user", now_iso(), job_id),
                )
                con.commit()
        audit(user, "job_cancelled", f"Job {job_id}", self.client_address[0])
        self.json({"ok": True})

    def archive_job(self, path, user):
        job_id = int(path.split("/")[3])
        job = self.job_for_user(job_id, user)
        if not job:
            self.json({"error": "Not found"}, 404)
            return
        if job["status"] != "completed":
            self.json({"error": "Only completed jobs can be moved to history"}, 400)
            return
        with db() as con:
            con.execute("UPDATE jobs SET archived=1, archived_at=? WHERE id=?", (now_iso(), job_id))
            con.commit()
        audit(user, "job_moved_to_history", f"Job {job_id}", self.client_address[0])
        self.json({"ok": True})

    def delete_job(self, path, user):
        job_id = int(path.split("/")[3])
        job = self.job_for_user(job_id, user)
        if not job:
            self.json({"error": "Not found"}, 404)
            return
        if job["status"] == "running":
            self.json({"error": "Cannot delete a running job. Cancel it first, then delete."}, 400)
            return
        work_dir = Path(job["work_dir"])
        with db() as con:
            con.execute("DELETE FROM job_steps WHERE job_id=?", (job_id,))
            con.execute("DELETE FROM job_files WHERE job_id=?", (job_id,))
            con.execute("DELETE FROM jobs WHERE id=?", (job_id,))
            con.commit()
        if work_dir.exists():
            shutil.rmtree(work_dir, ignore_errors=True)
        audit(user, "job_deleted", f"Job {job_id}", self.client_address[0])
        self.json({"ok": True})

    def change_password(self, user):
        length = int(self.headers.get("Content-Length", "0"))
        data = urllib.parse.parse_qs(self.rfile.read(length).decode())
        current = data.get("current_password", [""])[0]
        new_password = data.get("new_password", [""])[0]
        confirm = data.get("confirm_password", [""])[0]
        if len(new_password) < 8:
            self.json({"error": "New password must be at least 8 characters"}, 400)
            return
        if new_password != confirm:
            self.json({"error": "New password and confirmation do not match"}, 400)
            return
        with db() as con:
            row = con.execute("SELECT password_hash FROM users WHERE id=?", (user["id"],)).fetchone()
            if not row or not verify_password(current, row["password_hash"]):
                self.json({"error": "Current password is incorrect"}, 400)
                return
            con.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new_password), user["id"]))
            con.execute("DELETE FROM sessions WHERE user_id=? AND token NOT IN (SELECT token FROM sessions WHERE user_id=? ORDER BY created_at DESC LIMIT 1)", (user["id"], user["id"]))
            con.commit()
        audit(user, "password_changed", "Password changed from Security tab", self.client_address[0])
        self.json({"ok": True})

    def download_job_file(self, path, query, user):
        parts = path.split("/")
        job_id = int(parts[3])
        job = self.job_for_user(job_id, user)
        if not job:
            self.send_error(404)
            return
        if path.endswith("/all.zip"):
            self.download_all_outputs(job)
            return
        rel = query.get("path", [""])[0]
        if not rel:
            self.send_error(400)
            return
        work_dir = Path(job["work_dir"]).resolve()
        target = (work_dir / rel).resolve()
        if not str(target).startswith(str(work_dir)) or not target.is_file() or "uploads" in target.relative_to(work_dir).parts:
            self.send_error(404)
            return
        self.send_file(target, download_name=target.name)

    def download_all_outputs(self, job):
        files = output_files_for_job(job)
        if not files:
            self.send_error(404)
            return
        work_dir = Path(job["work_dir"]).resolve()
        tmp = tempfile.NamedTemporaryFile(prefix=f"job_{job['id']}_outputs_", suffix=".zip", delete=False)
        tmp_path = Path(tmp.name)
        tmp.close()
        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for item in files:
                    zf.write(work_dir / item["path"], arcname=item["path"])
            self.send_file(tmp_path, download_name=f"job_{job['id']}_outputs.zip")
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass

    def send_file(self, path, download_name=None):
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{download_name or path.name}"')
        self.end_headers()
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def job_for_user(self, job_id, user):
        with db() as con:
            if user["role"] == "admin":
                return con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return con.execute("SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user["id"])).fetchone()

    def create_user(self, admin):
        length = int(self.headers.get("Content-Length", "0"))
        data = urllib.parse.parse_qs(self.rfile.read(length).decode())
        username = data.get("username", [""])[0].strip()
        password = data.get("password", [""])[0]
        role = data.get("role", ["user"])[0]
        if not re.match(r"^[A-Za-z0-9_.-]{3,40}$", username) or len(password) < 8 or role not in ("admin", "user"):
            self.json({"error": "Use a 3-40 character username and an 8+ character password"}, 400)
            return
        try:
            with db() as con:
                con.execute(
                    "INSERT INTO users(username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
                    (username, hash_password(password), role, now_iso()),
                )
                con.commit()
            audit(admin, "user_created", f"{username} ({role})", self.client_address[0])
            self.json({"ok": True})
        except sqlite3.IntegrityError:
            self.json({"error": "Username already exists"}, 409)

    def delete_user(self, path, admin):
        user_id = int(path.split("/")[3])
        if user_id == admin["id"]:
            self.json({"error": "Admin cannot remove their own active account"}, 400)
            return
        with db() as con:
            row = con.execute("SELECT username FROM users WHERE id=?", (user_id,)).fetchone()
            con.execute("UPDATE users SET active=0 WHERE id=?", (user_id,))
            con.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            con.commit()
        audit(admin, "user_removed", row["username"] if row else str(user_id), self.client_address[0])
        self.json({"ok": True})

    def require_user(self, user):
        if user:
            return True
        self.redirect("/login")
        return False

    def require_admin(self, user):
        if self.require_user(user) and user["role"] == "admin":
            return True
        self.send_error(403)
        return False

    def static(self, name):
        data = read_static(name)
        if data is None:
            self.not_found()
            return
        ctype = "text/css" if name.endswith(".css") else "application/javascript"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def html(self, content, status=200):
        payload = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def json(self, obj, status=200):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def text(self, content, status=200):
        payload = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def not_found(self):
        self.send_error(404)

    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} - {fmt % args}")


def login_page(error=""):
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Anderson Clinical Metataxonomic Pipeline Login</title>
  <link rel="stylesheet" href="/static/style.css">
</head>
<body class="login-body">
  <main class="login-shell">
    <section class="login-panel">
      <div class="brand-mark">16S</div>
      <h1>Anderson Clinical Metataxonomic Pipeline</h1>
      <p>Secure access for preprocessing, host-read removal, and EMU abundance analysis.</p>
      {'<div class="alert">' + html.escape(error) + '</div>' if error else ''}
      <form method="post" action="/login" class="login-form">
        <label>Username <input name="username" autocomplete="username" required></label>
        <label>Password <input name="password" type="password" autocomplete="current-password" required></label>
        <button type="submit">Sign in</button>
      </form>
    </section>
  </main>
</body>
</html>"""


def app_page(user, active):
    username = html.escape(user["username"])
    admin_links = """
      <a href="/admin">Users</a>
    """ if user["role"] == "admin" else ""
    titles = {
        "dashboard": "Pipeline Dashboard",
        "admin": "User Administration",
        "security": "Security",
        "history": "Analysis History",
    }
    descriptions = {
        "dashboard": "Upload paired FASTQ files and monitor active clinical analysis runs.",
        "admin": "Restricted admin controls for user access.",
        "security": "Update account credentials and protect administrator access.",
        "history": "Completed analysis jobs moved from the dashboard.",
    }
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Anderson Clinical Metataxonomic Pipeline</title>
  <link rel="stylesheet" href="/static/style.css">
</head>
<body>
  <header class="topbar">
    <div>
      <strong>Anderson Clinical Metataxonomic Pipeline</strong>
      <span>FastQC · fastp · BWA/Samtools · MultiQC · EMU</span>
    </div>
    <nav>
      <a href="/dashboard">Dashboard</a>
      <a href="/history">History</a>
      <a href="/security">Security</a>
      {admin_links}
      <span>{username}</span>
      <a href="/logout">Logout</a>
    </nav>
  </header>
  <main class="layout" data-page="{active}" data-role="{user['role']}">
    <section class="page-head">
      <h1>{titles.get(active, 'Pipeline Dashboard')}</h1>
      <p>{descriptions.get(active, '')}</p>
    </section>
    <section id="page-root"></section>
  </main>
  <script src="/static/app.js"></script>
</body>
</html>"""


if __name__ == "__main__":
    init_db()
    server = ThreadingHTTPServer((APP_HOST, APP_PORT), App)
    print(f"Anderson Clinical Metataxonomic Pipeline running at http://{APP_HOST}:{APP_PORT}")
    for ip in lan_addresses():
        print(f"LAN access: http://{ip}:{APP_PORT}")
    server.serve_forever()
