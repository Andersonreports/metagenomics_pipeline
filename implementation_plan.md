# Implementation Plan - Report Automation

This plan outlines the steps to automate metagenomics report generation (PDF/HTML) for the pipeline.

## User Review Required

> [!IMPORTANT]
> The current pipeline does not perform **De novo assembly**, **Reference-guided assembly**, or **AMR Gene Prediction**. These sections are present in the demo report but will be omitted or marked as "Not Performed" unless these tools are integrated into the pipeline.

> [!NOTE]
> 'Referring Clinician' and 'Collection Date' are not available in the Google Sheet and will require manual input or remain blank in the automated reports.

## Proposed Changes

### Metadata Extraction & Processing
Create a utility script to gather all necessary data for the report.

#### [NEW] [report_utils.py](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/report_utils.py)
*   Function to fetch metadata from the Google Sheet (export as CSV).
*   Function to query `pipeline.db` for job/sample details.
*   Data consolidation logic to create a unified context for the report template.

### Taxonomic Visualization
Integrate Krona plot generation into the pipeline.

#### [MODIFY] [server.py](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/server.py)
*   Update `PipelineRunner.run_emu` or add a new method `generate_krona_plot` to run `ktImportText` on EMU abundance results.
*   Ensure the Krona HTML is saved in the job's result directory.

### Report Generation Engine
Implement a template-based report generator.

#### [NEW] [report_template.html](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/templates/report_template.html)
*   A premium HTML/CSS template mirroring the demo PDF.
*   Dynamic sections for Patient Info, QC Summary, Taxonomic Classification, and Krona plot embedding.

#### [NEW] [generate_report.py](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/generate_report.py)
*   Uses `Jinja2` (or a simple string replacement if not available) to populate `report_template.html`.
*   Includes logic to embed Krona plots and other assets (images, stats).

### Integration
#### [MODIFY] [server.py](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/server.py)
*   Add a final step in `PipelineRunner.run()` to trigger `generate_report.py` after all other steps are complete.

## Verification Plan

### Automated Tests
*   Run a mock pipeline job and verify that `report.html` and `krona.html` are generated in the [results](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/server.py#901-904) folder.
*   Verify data accuracy: Compare stats in the generated report with `fastp.json` and [emu](file:///home/biogenetics/Documents/metagenomics_pipeline/metagenomics_web/server.py#749-783) output.

### Manual Verification
*   Open the generated HTML report in a browser to check layout, styling, and interactivity of the Krona plot.
*   Compare the final output against the `METACSF001` demo report for consistency.
