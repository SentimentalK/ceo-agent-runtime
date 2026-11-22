# document.pdf_to_txt

Converts a PDF file to plain text. It uses the PDF text layer first. It uses local OCR for pages without a text layer.

## Run

```bash
capabilities/document.pdf_to_txt/run "<PDF_FILE>" [-o <OUTPUT_FILE>] [--force-ocr] [--confidence <0-1>]
```

- `--force-ocr`: OCR every page. Use it when the text layer is wrong or empty.
- `--confidence`: OCR confidence threshold. Default is `0.5`.

## Output

- Without `-o`: `<name>.txt` next to the input file.
- With `-o`: the text file at that path.
- Each page starts with `--- Page N / M ---`.
- A page without text contains `[Blank Page / No Text]`.

## Rules

1. If the command says that the Python environment is missing, run `capabilities/document.pdf_to_txt/setup`.
2. If the exit code is not 0, read the error message. Report it.
3. Read the output file. Do not write the text yourself.

## Limits

- OCR runs on the CPU. Large scanned PDFs can take several minutes.
- Encrypted PDFs fail.
- The text layer can have the wrong reading order. Use `--force-ocr` if needed.
