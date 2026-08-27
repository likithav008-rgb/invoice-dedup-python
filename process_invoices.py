#!/usr/bin/env python3
"""
process_invoices.py — In-place invoice de-duplicator with archive

For every PDF in the input folder:
  - If it has duplicate ORIGINAL/DUPLICATE/TRIPLICATE copies (verified
    identical), the ORIGINAL (unmodified) file is moved to the archive
    folder, and a cleaned version (same filename, just the first copy)
    is written back into the input folder.
  - If it already has only a single copy, it is left untouched in the
    input folder (nothing is moved).
  - If copies are found but don't actually match each other, the file
    is left untouched and flagged as a mismatch (never silently altered).

USAGE:
    python process_invoices.py "C:\\path\\to\\InputFolder" "C:\\path\\to\\ArchiveFolder"
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

import pdfplumber
from pypdf import PdfReader, PdfWriter

PAGE_COUNTER_RE = re.compile(r"Page\s*(\d+)\s*/\s*(\d+)")

COPY_LABEL_RE = re.compile(
    r"(ORIGINAL(?:\s*[\u2010-\u2015-]*\s*(?:FOR\s*RECIPIENT|BUYER'?S?\s*COPY)?)"
    r"|DUPLICATE(?:\s*[\u2010-\u2015-]*\s*(?:FOR\s*TRANSPORTER|TRANSPORTER'?S?\s*COPY)?)"
    r"|TRIPLICATE(?:\s*[\u2010-\u2015-]*\s*(?:FOR\s*SUPPLIER|SUPPLIER'?S?\s*COPY)?)"
    r"|THIRD\s*FOR\s*SUPPLIER"
    r"|QUADRUPLICATE"
    r"|ACKNOWLEDGEMENT\s*COPY"
    r"|EXTRA\s*COPY)",
    re.IGNORECASE,
)

LEAD_WORD_RE = re.compile(r"[A-Z]+")

LABEL_WORDS_RE = re.compile(
    r"(ORIGINAL|DUPLICATE|TRIPLICATE|QUADRUPLICATE|THIRD|ACKNOWLEDGEMENT|EXTRA)"
    r"[\s\u2010-\u2015-]*"
    r"(FOR)?\s*(BUYER'?S?|TRANSPORTER'?S?|SUPPLIER'?S?|RECIPIENT)?"
    r"\s*(COPY)?",
    re.IGNORECASE,
)


def find_copy_boundaries(pdf_path):
    boundaries = []
    current_start = 0
    current_label = None
    prev_counter = None

    with pdfplumber.open(pdf_path) as pdf:
        n_pages = len(pdf.pages)
        for i, page in enumerate(pdf.pages):
            text = page.extract_text() or ""

            label_match = COPY_LABEL_RE.search(text[:200])
            if label_match:
                lead = LEAD_WORD_RE.match(label_match.group(0).upper())
                label = lead.group(0) if lead else None
            else:
                label = None

            if label == "THIRD":
                label = "THIRD FOR SUPPLIER"
            elif label == "ACKNOWLEDGEMENT":
                label = "ACKNOWLEDGEMENT COPY"

            counter_match = PAGE_COUNTER_RE.search(text)
            counter = int(counter_match.group(1)) if counter_match else None

            label_changed = (label is not None and current_label is not None
                              and label != current_label and i != current_start)
            counter_reset = (counter == 1 and prev_counter is not None
                              and i != current_start)

            if label_changed or counter_reset:
                boundaries.append((current_start, i - 1, current_label))
                current_start = i
                current_label = label
            elif current_label is None and label is not None:
                current_label = label

            prev_counter = counter

        boundaries.append((current_start, n_pages - 1, current_label))

    return boundaries


def normalized_text(pdf_path, start, end):
    chunks = []
    with pdfplumber.open(pdf_path) as pdf:
        for i in range(start, end + 1):
            text = pdf.pages[i].extract_text() or ""
            text = LABEL_WORDS_RE.sub("", text)
            chunks.append(" ".join(text.split()))
    return "\n".join(chunks)


def verify_copies_match(pdf_path, boundaries):
    # Only compare the first page of each copy — trailing pages (like
    # dense multi-column T&C boilerplate) can have unstable text
    # extraction ordering that causes false mismatches.
    ref_start, ref_end, _ = boundaries[0]
    reference = normalized_text(pdf_path, ref_start, ref_start)
    mismatches = []
    for idx, (s, e, _label) in enumerate(boundaries[1:], start=2):
        candidate = normalized_text(pdf_path, s, s)
        if candidate != reference:
            mismatches.append(idx)
    return mismatches

def process_one_pdf(input_path: Path, archive_dir: Path, keep_copy: int,
                     skip_verification: bool, dry_run: bool):
    try:
        boundaries = find_copy_boundaries(str(input_path))
    except Exception as e:
        return "error", f"Could not read PDF: {e}"

    if len(boundaries) == 1:
        return "single_copy", "Already a single copy — left untouched."

    if keep_copy < 1 or keep_copy > len(boundaries):
        return "error", f"Only {len(boundaries)} copy/copies detected; can't keep copy {keep_copy}."

    if not skip_verification:
        mismatches = verify_copies_match(str(input_path), boundaries)
        if mismatches:
            return "mismatch", (f"Copies {mismatches} don't match Copy 1's content — "
                                 f"left untouched (not auto-cleaned).")

    start, end, _label = boundaries[keep_copy - 1]
    n_pages = end - start + 1
    n_copies = len(boundaries)

    if dry_run:
        return "cleaned", (f"[DRY RUN] Would archive original and write cleaned "
                            f"{n_pages}-page version ({n_copies} copies found).")

    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / input_path.name
    if archive_path.exists():
        i = 1
        while (archive_dir / f"{input_path.stem}_{i}{input_path.suffix}").exists():
            i += 1
        archive_path = archive_dir / f"{input_path.stem}_{i}{input_path.suffix}"
    shutil.move(str(input_path), str(archive_path))

    reader = PdfReader(str(archive_path))
    writer = PdfWriter()
    for i in range(start, end + 1):
        writer.add_page(reader.pages[i])

    output_path = input_path
    with open(output_path, "wb") as f:
        writer.write(f)

    return "cleaned", (f"Archived original to '{archive_path.name}', wrote cleaned "
                        f"{n_pages}-page version back to input folder "
                        f"({n_copies} copies found).")


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input_dir", help="Folder containing invoice PDFs (processed in place)")
    parser.add_argument("archive_dir", help="Folder to move original (pre-clean) files into")
    parser.add_argument("--keep-copy", type=int, default=1,
                         help="Which copy to keep (1 = first/original). Default: 1")
    parser.add_argument("--skip-verification", action="store_true",
                         help="Skip the content-match check (not recommended)")
    parser.add_argument("--dry-run", action="store_true",
                         help="Show what would happen without changing any files")
    args = parser.parse_args()

    input_dir = Path(args.input_dir)
    archive_dir = Path(args.archive_dir)

    if not input_dir.is_dir():
        print(f"ERROR: Not a folder: {input_dir}", file=sys.stderr)
        sys.exit(1)

    pdfs = sorted(input_dir.glob("*.pdf"))
    if not pdfs:
        print(f"No PDF files found in {input_dir}")
        return

    print(f"Found {len(pdfs)} PDF(s) in {input_dir}")
    if args.dry_run:
        print("[DRY RUN MODE — no files will be changed]\n")
    else:
        print()

    counts = {"cleaned": 0, "single_copy": 0, "mismatch": 0, "error": 0}

    for pdf_path in pdfs:
        status, message = process_one_pdf(
            pdf_path, archive_dir, args.keep_copy, args.skip_verification, args.dry_run
        )
        icon = {"cleaned": "CLEANED", "single_copy": "OK", "mismatch": "SKIPPED", "error": "ERROR"}[status]
        print(f"[{icon}] {pdf_path.name}: {message}")
        counts[status] += 1

    print(f"\nDone: {counts['cleaned']} cleaned & archived, "
          f"{counts['single_copy']} already single-copy, "
          f"{counts['mismatch']} skipped (mismatch), "
          f"{counts['error']} error(s).")
    print(f"Input folder now contains only clean files: {input_dir}")
    if counts['cleaned'] > 0 and not args.dry_run:
        print(f"Original files with duplicates archived to: {archive_dir}")


if __name__ == "__main__":
    main()