#!/bin/bash

# ================== CONFIGURATION ==================
INPUT_BASE="/home/biogenetics/TOOL/ONT/INPUT"
OUTPUT_BASE="/home/biogenetics/TOOL/ONT/OUTPUT"
EMU_BASE="/home/biogenetics/TOOL/ONT/emu_abundance"

EMU_CMD="/home/biogenetics/TOOL/EMU/emu-master/emu"
EMU_DB="/home/biogenetics/TOOL/EMU/emu-master/emu_database/emu_db_mar2026"

THREADS=8
export NXF_VER=23.10.1
# ===================================================

mkdir -p "$OUTPUT_BASE" "$EMU_BASE"
echo "=== Starting ONT 16S + EMU Pipeline ==="

for SAMPLE_DIR in "$INPUT_BASE"/*/ ; do
    if [ ! -d "$SAMPLE_DIR" ]; then continue; fi

    SAMPLE_NAME=$(basename "$SAMPLE_DIR")
    echo "=================================================="
    echo "🚀 Processing Sample: $SAMPLE_NAME"
    echo "=================================================="

    SAMPLE_OUT="$OUTPUT_BASE/$SAMPLE_NAME"
    EMU_OUT="$EMU_BASE/$SAMPLE_NAME"
    mkdir -p "$SAMPLE_OUT" "$EMU_OUT"

    LOG_FILE="$SAMPLE_OUT/nextflow.log"

    # 1. Run Nextflow wf-16s
    echo "→ Running Nextflow wf-16s..."
    nextflow run epi2me-labs/wf-16s \
        -profile standard \
        --fastq "$SAMPLE_DIR" \
        --classifier minimap2 \
        --database_set ncbi_16s_18s \
        --exclude_host /home/biogenetics/TOOL/GATK_FILES/Homo_sapiens_assembly38.fasta \
        --output_unclassified \
        --keep_bam \
        --out_dir "$SAMPLE_OUT" \
        -c /dev/null 2>&1 | tee "$LOG_FILE"

    # 2. Find and convert unmapped BAM → clean fastq
    echo "→ Converting unmapped BAM to clean_host_removed.fq.gz..."
    UNMAPPED_BAM=$(find "$SAMPLE_OUT" -name "*.unmapped.bam" -o -name "*unmapped*.bam" | head -n 1)

    if [ -z "$UNMAPPED_BAM" ] || [ ! -f "$UNMAPPED_BAM" ]; then
        echo "❌ ERROR: unmapped.bam not found for $SAMPLE_NAME"
        continue
    fi

    CLEAN_FQ="$SAMPLE_OUT/clean_host_removed.fq.gz"
    samtools fastq -@ $THREADS "$UNMAPPED_BAM" | gzip -c > "$CLEAN_FQ"

    # Copy to EMU folder as requested
    cp "$CLEAN_FQ" "$EMU_OUT/clean_host_removed.fq.gz"

    echo "✅ Clean FASTQ ready: $CLEAN_FQ"

    # 3. Run EMU
    echo "→ Running EMU abundance..."
    cd "$EMU_OUT" || continue

    $EMU_CMD abundance "$EMU_OUT/clean_host_removed.fq.gz" \
        --type map-ont \
        --db "$EMU_DB" \
        --output-dir "$EMU_OUT" \
        --min-abundance 0.0001 \
        --keep-counts \
        --keep-read-assignments \
        --output-unclassified \
        --threads $THREADS \
        -K 200000000 \
        2>&1 | tee "$EMU_OUT/emu_run.log"

    echo "✅ Finished sample: $SAMPLE_NAME"
    echo "   Nextflow → $SAMPLE_OUT"
    echo "   EMU       → $EMU_OUT"
    echo ""
done

echo "=== ALL SAMPLES PROCESSED SUCCESSFULLY ==="
