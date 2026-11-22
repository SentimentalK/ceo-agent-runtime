import argparse
import os
import sys
from .converter import PDFToTextConverter


def main():
    parser = argparse.ArgumentParser(description="Convert PDF to plain text using native extraction and RapidOCR fallback.")
    parser.add_argument("pdf_path", help="Path to input PDF file")
    parser.add_argument("-o", "--output", default=None, help="Output path for .txt file (default: same directory as PDF)")
    parser.add_argument("--force-ocr", action="store_true", help="Force OCR extraction even if native text is found")
    parser.add_argument("--confidence", type=float, default=0.5, help="OCR confidence threshold (0.0 to 1.0, default: 0.5)")

    args = parser.parse_args()

    pdf_path = os.path.abspath(args.pdf_path)
    if not os.path.exists(pdf_path):
        print(f"Error: File '{pdf_path}' does not exist.", file=sys.stderr)
        sys.exit(1)

    output_path = args.output
    if not output_path:
        base, _ = os.path.splitext(pdf_path)
        output_path = f"{base}.txt"
    output_path = os.path.abspath(output_path)

    converter = PDFToTextConverter(
        confidence_threshold=args.confidence,
        force_ocr=args.force_ocr
    )

    print(f"Starting conversion for: {pdf_path}")
    print(f"Output will be saved to: {output_path}")

    def progress(current, total):
        print(f"[{current}/{total}] Processed page {current}...", flush=True)

    try:
        converter.convert(pdf_path, output_path=output_path, progress_callback=progress)
        print(f"\nDone! Extracted text successfully saved to:\n{output_path}")
    except Exception as e:
        print(f"Error converting PDF: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
