import io
import os
import logging
from typing import Optional, Callable
import pypdf
from PIL import Image

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


class PDFToTextConverter:
    def __init__(self, confidence_threshold: float = 0.5, force_ocr: bool = False):
        self.confidence_threshold = confidence_threshold
        self.force_ocr = force_ocr
        self._ocr = None

    def _get_ocr(self):
        if self._ocr is None:
            try:
                from rapidocr_onnxruntime import RapidOCR
                self._ocr = RapidOCR()
            except ImportError:
                raise ImportError(
                    "rapidocr_onnxruntime is required for OCR. Please install with: pip install rapidocr_onnxruntime"
                )
        return self._ocr

    def _ocr_image_bytes(self, img_bytes: bytes) -> str:
        """Run OCR on raw image bytes and return sorted text lines."""
        try:
            image = Image.open(io.BytesIO(img_bytes))
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            
            ocr = self._get_ocr()
            results, _ = ocr(image)
            if not results:
                return ""

            extracted = []
            for item in results:
                box, text, score = item[0], item[1], float(item[2])
                if score < self.confidence_threshold:
                    continue
                text = text.strip()
                if not text:
                    continue
                # lonely noise filter
                if len(text) == 1 and text in "|-._~`^:;,/\\":
                    continue

                top_y = min(pt[1] for pt in box)
                left_x = min(pt[0] for pt in box)
                extracted.append({"text": text, "confidence": score, "y": top_y, "x": left_x})

            # Sort top to bottom, then left to right
            extracted.sort(key=lambda item: (item["y"], item["x"]))
            return "\n".join(item["text"] for item in extracted)
        except Exception as e:
            logger.warning(f"OCR failed for image: {e}")
            return ""

    def convert(
        self,
        pdf_path: str,
        output_path: Optional[str] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
    ) -> str:
        """
        Convert a PDF file to plain text.
        If output_path is provided, writes the content to the file.
        """
        if not os.path.exists(pdf_path):
            raise FileNotFoundError(f"PDF file not found: {pdf_path}")

        reader = pypdf.PdfReader(pdf_path)
        num_pages = len(reader.pages)
        logger.info(f"Processing PDF '{os.path.basename(pdf_path)}' ({num_pages} pages)...")

        page_texts = []
        for i, page in enumerate(reader.pages):
            page_idx = i + 1
            extracted_text = ""

            # 1. Try native text extraction unless force_ocr is set
            if not self.force_ocr:
                extracted_text = (page.extract_text() or "").strip()

            # 2. If no text found or force_ocr, fall back to OCR on page images
            if not extracted_text or self.force_ocr:
                ocr_lines = []
                images = getattr(page, "images", [])
                if images:
                    for img in images:
                        txt = self._ocr_image_bytes(img.data)
                        if txt:
                            ocr_lines.append(txt)
                if ocr_lines:
                    extracted_text = "\n\n".join(ocr_lines)

            header = f"--- Page {page_idx} / {num_pages} ---"
            content = f"{header}\n\n{extracted_text}" if extracted_text else f"{header}\n\n[Blank Page / No Text]"
            page_texts.append(content)

            if progress_callback:
                progress_callback(page_idx, num_pages)
            else:
                logger.info(f"Page {page_idx}/{num_pages} completed ({len(extracted_text)} chars).")

        full_text = "\n\n".join(page_texts)

        if output_path:
            out_dir = os.path.dirname(os.path.abspath(output_path))
            if out_dir and not os.path.exists(out_dir):
                os.makedirs(out_dir, exist_ok=True)
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(full_text)
            logger.info(f"Saved extracted text to: {output_path}")

        return full_text
