#!/bin/bash

set -euo pipefail

# ---- paths ----
INPUT_DIR="./INPUT"
OUTPUT_DIR="./output"
EMU_DB="./emu_database/emu_db_mar2026"
EMU_CMD="./emu"

mkdir -p "$OUTPUT_DIR"

for R1 in "$INPUT_DIR"/*_R1.fastq.gz; do
    R2="${R1/_R1.fastq.gz/_R2.fastq.gz}"

    if [[ ! -f "$R2" ]]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') R2 missing for $R1 — skipping"
        continue
    fi

    SAMPLE=$(basename "$R1" _R1.fastq.gz)
    SAMPLE_OUT="$OUTPUT_DIR/$SAMPLE"
    LOG_FILE="$SAMPLE_OUT/${SAMPLE}_emu.log"

    mkdir -p "$SAMPLE_OUT"

    echo "$(date '+%Y-%m-%d %H:%M:%S') ===== EMU RUN STARTED =====" | tee "$LOG_FILE"
    echo "$(date '+%Y-%m-%d %H:%M:%S') Sample: $SAMPLE" | tee -a "$LOG_FILE"
    echo "$(date '+%Y-%m-%d %H:%M:%S') R1: $R1" | tee -a "$LOG_FILE"
    echo "$(date '+%Y-%m-%d %H:%M:%S') R2: $R2" | tee -a "$LOG_FILE"
    echo "$(date '+%Y-%m-%d %H:%M:%S') Database: $EMU_DB" | tee -a "$LOG_FILE"
    echo "$(date '+%Y-%m-%d %H:%M:%S') --------------------------" | tee -a "$LOG_FILE"

    $EMU_CMD abundance "$R1" "$R2" \
        --type sr \
        --db "$EMU_DB" \
        --output-dir "$SAMPLE_OUT" \
        --min-abundance 0.0001 \
        --keep-read-assignments \
        --output-unclassified \
        --threads 4 \
        2>&1 | tee -a "$LOG_FILE"

    EXIT_CODE=${PIPESTATUS[0]}

    if [[ $EXIT_CODE -ne 0 ]]; then
        echo "$(date '+%Y-%m-%d %H:%M:%S') ❌ EMU FAILED (exit code: $EXIT_CODE)" | tee -a "$LOG_FILE"
    else
        echo "$(date '+%Y-%m-%d %H:%M:%S') ✅ EMU COMPLETED SUCCESSFULLY" | tee -a "$LOG_FILE"
    fi

    echo "$(date '+%Y-%m-%d %H:%M:%S') ===== EMU RUN FINISHED =====" | tee -a "$LOG_FILE"
    echo "" | tee -a "$LOG_FILE"

done
