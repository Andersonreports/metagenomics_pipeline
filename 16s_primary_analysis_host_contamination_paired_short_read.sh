#!/bin/bash
set -euo pipefail

THREADS=4
REF="/home/biogenetics/TOOL/GATK_FILES/Homo_sapiens_assembly38.fasta"

mkdir -p \
    qc_raw/fastqc \
    qc_clean/fastqc \
    fastp_out \
    host_removed \
    host_bam \
    multiqc_reports/raw \
    multiqc_reports/clean

echo -e "Sample\tTotal_Reads\tMapped_to_Host\tPercent_Host" > host_contamination.tsv

# =========================
# Step 1: FastQC on RAW data
# =========================
fastqc -t $THREADS *_R1.fq.gz *_R2.fq.gz -o qc_raw/fastqc
multiqc qc_raw/fastqc -o multiqc_reports/raw

# =========================
# Step 2: fastp filtering
# =========================
for fq in *_R1.fq.gz; do
    base="${fq%_R1.fq.gz}"

    echo "Running fastp for $base"

    fastp -w $THREADS \
        -i "${base}_R1.fq.gz" \
        -I "${base}_R2.fq.gz" \
        -o "fastp_out/${base}_R1.fastq.gz" \
        -O "fastp_out/${base}_R2.fastq.gz" \
        -h "fastp_out/${base}.html" \
        -j "fastp_out/${base}.json"
done

# =========================
# Step 3: Host removal with BWA
# =========================
for fq in fastp_out/*_R1.fastq.gz; do
    base=$(basename "${fq%_R1.fastq.gz}")

    echo "Removing host reads for $base"

    # Align to human genome
    bwa mem -t $THREADS $REF \
        fastp_out/${base}_R1.fastq.gz \
        fastp_out/${base}_R2.fastq.gz \
        | samtools view -bS -@ $THREADS - \
        > host_bam/${base}.bam

    # Sort and index
    samtools sort -@ $THREADS -o host_bam/${base}.sorted.bam host_bam/${base}.bam
    samtools index host_bam/${base}.sorted.bam

    # Extract reads that are UNMAPPED (FLAG 4)
    samtools view -b -f 4 host_bam/${base}.sorted.bam > host_bam/${base}.unmapped.bam

    # Convert unmapped BAM back to FASTQ
    samtools fastq -@ $THREADS \
        -1 host_removed/${base}_R1.fastq.gz \
        -2 host_removed/${base}_R2.fastq.gz \
        -0 /dev/null -s /dev/null -n \
        host_bam/${base}.unmapped.bam

    # Calculate host contamination statistics
    total=$(samtools flagstat host_bam/${base}.sorted.bam | grep "in total" | awk '{print $1}')
    mapped=$(samtools flagstat host_bam/${base}.sorted.bam | grep "mapped (" | head -1 | awk '{print $1}')
    percent=$(awk -v m=$mapped -v t=$total 'BEGIN {printf "%.2f", (m/t)*100}')

    echo -e "${base}\t${total}\t${mapped}\t${percent}" >> host_contamination.tsv
done

# ==================================
# Step 4: FastQC on HOST-REMOVED reads
# ==================================
fastqc -t $THREADS host_removed/*.fastq.gz -o qc_clean/fastqc
multiqc qc_clean/fastqc host_removed -o multiqc_reports/clean

echo "Pipeline finished successfully"

