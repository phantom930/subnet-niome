#!/usr/bin/env bash
# Download GRCh38 (1000 Genomes analysis set with decoys and HLA) with its bwa index and .alt file.
# About 11 GB. Set UC04_REF to the .fa path afterwards.
#
#   scripts/get_reference.sh [TARGET_DIR]      (default ./grch38)
set -euo pipefail
DIR="/data/uc04/grch38"
BASE="https://1000genomes.s3.amazonaws.com/technical/reference/GRCh38_reference_genome"
NAME="GRCh38_full_analysis_set_plus_decoy_hla.fa"
mkdir -p "$DIR"
for ext in "" .fai .alt .amb .ann .bwt .pac .sa; do
  f="$DIR/$NAME$ext"
  [[ -s "$f" ]] && { echo "have $f"; continue; }
  echo "download $NAME$ext"
  curl -fL --retry 5 -C - -o "$f.part" "$BASE/$NAME$ext" && mv "$f.part" "$f"
done
echo "export UC04_REF=$(realpath "$DIR/$NAME")"
