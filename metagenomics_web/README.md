# Anderson Clinical Metataxonomic Pipeline

Local web interface for the paired-end 16S metagenomics workflow in this repository.

## Run

```bash
python3 metagenomics_web/server.py
```

Open from this machine:

```text
http://127.0.0.1:8080
```

Open from another computer on the same LAN using the mother system IP address, for example:

```text
http://192.168.2.54:8080
```

The website runs only on this mother system. Other LAN computers use the browser interface, but FastQC, fastp, BWA, samtools, MultiQC, and EMU still execute locally on this machine.

The first startup creates a default admin account if no admin exists:

```text
username: admin
password: admin123
```

For production use, remove `metagenomics_web/data/pipeline.db` before first launch and start with a stronger admin password:

```bash
PIPELINE_ADMIN_USER=admin PIPELINE_ADMIN_PASSWORD='change-this-password' python3 metagenomics_web/server.py
```

## Pipeline

Uploaded paired files must be named like:

```text
Sample_R1.fastq.gz
Sample_R2.fastq.gz
```

The server runs the same local tools used by the primary and secondary scripts:

- FastQC and MultiQC on raw reads
- fastp paired-end filtering
- BWA MEM alignment against the configured human reference
- samtools host-read removal and contamination summary
- FastQC and MultiQC on host-removed reads
- EMU short-read abundance using the local March 2026 database

## Configuration

Optional environment variables:

- `PIPELINE_WEB_HOST`, default `0.0.0.0` for LAN access
- `PIPELINE_WEB_PORT`, default `8080`
- `PIPELINE_THREADS`, default `4`
- `HOST_REF`, default `/home/biogenetics/TOOL/GATK_FILES/Homo_sapiens_assembly38.fasta`
- `EMU_CMD`, default `EMU/emu-master/emu`
- `EMU_DB`, default `EMU/emu-master/emu_database/emu_db_mar2026`
- `MAX_UPLOAD_BYTES`, default `80 GB`

## Data

Runtime data is stored locally:

- SQLite database: `metagenomics_web/data/pipeline.db`
- Uploaded files and analysis outputs: `metagenomics_web/jobs/job_XXXXXX`

Admins can create and remove users from the Users page.

The dashboard includes:

- Step-by-step pipeline status
- Drag-and-drop FASTQ.GZ upload
- Workflow tab with the graphical pipeline view
- History page for completed jobs moved out of the active dashboard
- Security page for changing the signed-in account password, including admin passwords
- Downloadable per-file outputs
- Download-all output ZIP files
- Organized result folders such as `<sample>_fastp`, `<sample>_emuresults`, and `multiqc`
- Automated `reports/fastp_comparison.xlsx` generation from fastp JSON summaries
