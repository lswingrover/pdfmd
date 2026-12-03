"""PDF to structured data with IBM's Granite Docling V2 vision-language model.

This is a second engine beside pdfmd's own text-layer pipeline. It renders each page
to an image, asks Granite Docling V2 (run locally through MLX on Apple silicon) for
DocLang markup, and converts that with docling-core into:

    <stem>.md     Markdown, tables kept as Markdown tables
    <stem>.json   a DoclingDocument: every text, table cell, form item, and picture,
                  with its type, bounding box, and page number
    <stem>.doclang  the raw model output (only with --keep-doclang)

Why a second engine: the model reads the page as an image, so scans, photographed
pages, multi-row table headers, and checkboxes come out right where a text-layer
extractor garbles them. It is slower (about 1 to 10 seconds a page on an M3 Max,
against well under a second for the text-layer pipeline).

Privacy: inference is local. The model is loaded with the Hugging Face hub in
offline mode, so a normal run makes no network request. Only ``--download``
(one time, to fetch the weights from the ibm-granite organization) goes online.

Install (Apple silicon only; the dependencies are kept out of pdfmd's core):

    pip install "pdfmd[granite]"
    pdfmd-granite --download --model 500m      # one time, about 1.1 GB
    pdfmd-granite report.pdf -o out/

Model weights: https://huggingface.co/ibm-granite/granite-docling-v2-500m-mlx
(Apache 2.0). The 2B sibling (``--model 2b``, about 2.8 GB) is more accurate and
slower.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional

MODELS = {
    "500m": "ibm-granite/granite-docling-v2-500m-mlx",
    "2b": "ibm-granite/granite-docling-v2-2b-mlx",
}
DEFAULT_HOME = Path.home() / ".local" / "share" / "pdfmd-docling" / "hf"
RENDER_DPI = 144  # the DPI the model card recommends for PDF pages
MAX_TOKENS = 16384


def _home() -> Path:
    return Path(os.environ.get("PDFMD_GRANITE_HOME", DEFAULT_HOME)).expanduser()


def parse_pages(spec: Optional[str], count: int) -> List[int]:
    """Turn '1,3-5' into zero-based page indexes, clipped to the document."""
    if not spec:
        return list(range(count))
    out: List[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            lo, hi = int(a), int(b) if b else count
        else:
            lo = hi = int(part)
        if lo < 1 or hi < lo:
            raise ValueError(f"bad page range: {part!r}")
        out.extend(i - 1 for i in range(lo, min(hi, count) + 1))
    return sorted(set(out))


def download(model_key: str) -> Path:
    """Fetch the model weights once (the only step that goes online)."""
    os.environ.pop("HF_HUB_OFFLINE", None)
    os.environ["HF_HOME"] = str(_home())
    from huggingface_hub import snapshot_download

    return Path(snapshot_download(MODELS[model_key]))


class GraniteEngine:
    """Loads the model once and converts any number of PDFs with it."""

    def __init__(self, model_key: str = "500m"):
        # Offline before any hub import, so loading never reaches the network.
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["HF_HOME"] = str(_home())
        try:
            from mlx_vlm import load
            from mlx_vlm.prompt_utils import apply_chat_template
        except ImportError as e:  # pragma: no cover - depends on the host
            raise SystemExit(
                "pdfmd-granite needs the granite extra on Apple silicon: "
                'pip install "pdfmd[granite]"  (' + str(e) + ")"
            )
        try:
            self.model, self.processor = load(MODELS[model_key])
        except Exception as e:
            raise SystemExit(
                f"model {MODELS[model_key]} is not downloaded under {_home()}; "
                f"run: pdfmd-granite --download --model {model_key}  ({e})"
            )
        self.prompt = apply_chat_template(
            self.processor, self.model.config, "<doclang>", num_images=1
        )

    def page_doclang(self, png: Path) -> str:
        import mlx.core as mx
        from mlx_vlm import generate
        from PIL import Image

        # The density router decides whether the page needs the fine (256 tokens/tile) pass.
        tiles = self.processor.image_processor(Image.open(png), return_tensors="np")
        fine = self.model.predict_fine_route(
            mx.array(tiles["pixel_values"]), mx.array(tiles["pixel_attention_mask"])
        ).item()
        result = generate(
            self.model, self.processor, self.prompt, image=[str(png)],
            max_tokens=MAX_TOKENS, temperature=0.0, fine_route=fine, verbose=False,
        )
        return result.text

    def convert(self, pdf: Path, outdir: Path, pages: Optional[str] = None,
                keep_doclang: bool = False, password: Optional[str] = None) -> dict:
        import pymupdf
        from docling_core.transforms.deserializer.doclang import DocLangDocDeserializer
        from docling_core.types.doc import DoclingDocument

        doc = pymupdf.open(pdf)
        if doc.needs_pass and not doc.authenticate(password or ""):
            raise SystemExit(f"{pdf}: encrypted; pass --password")
        indexes = parse_pages(pages, doc.page_count)
        started = time.time()
        raw: List[str] = []
        with tempfile.TemporaryDirectory(prefix="pdfmd-granite-") as td:
            for i in indexes:
                png = Path(td) / f"p{i + 1}.png"
                doc[i].get_pixmap(dpi=RENDER_DPI).save(png)
                raw.append(self.page_doclang(png))
                png.unlink()
        per_page = [DocLangDocDeserializer().deserialize_str(t) for t in raw]
        merged = DoclingDocument.concatenate(per_page) if per_page else DoclingDocument(name=pdf.stem)
        merged.name = pdf.stem

        outdir.mkdir(parents=True, exist_ok=True)
        md_path, json_path = outdir / f"{pdf.stem}.md", outdir / f"{pdf.stem}.json"
        md_path.write_text(merged.export_to_markdown(), encoding="utf-8")
        json_path.write_text(json.dumps(merged.export_to_dict(), ensure_ascii=False), encoding="utf-8")
        summary = {
            "input": str(pdf),
            "markdown": str(md_path),
            "json": str(json_path),
            "pages": len(indexes),
            # The JSON numbers pages 1..n in the order converted; this maps them back.
            "source_pages": [i + 1 for i in indexes],
            "tables": len(merged.tables),
            "seconds": round(time.time() - started, 1),
        }
        if keep_doclang:
            dl_path = outdir / f"{pdf.stem}.doclang"
            dl_path.write_text("\n".join(raw), encoding="utf-8")
            summary["doclang"] = str(dl_path)
        return summary


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pdfmd-granite",
        description="PDF to Markdown + JSON with Granite Docling V2, run locally (Apple silicon).",
    )
    p.add_argument("inputs", nargs="*", metavar="INPUT_PDF", help="PDF file(s) to convert.")
    p.add_argument("-o", "--outdir", default=None,
                   help="Output directory (default: next to each input).")
    p.add_argument("--model", choices=sorted(MODELS), default="500m",
                   help="500m (fast, default) or 2b (more accurate, slower).")
    p.add_argument("--pages", default=None, help="Pages to convert, e.g. '1,3-5' (default: all).")
    p.add_argument("--password", default=None, help="Password for an encrypted PDF.")
    p.add_argument("--keep-doclang", action="store_true", help="Also write the raw DocLang.")
    p.add_argument("--download", action="store_true",
                   help="Fetch the model weights (the only step that goes online), then exit.")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.download:
        print(download(args.model))
        return 0
    if not args.inputs:
        build_parser().print_usage(sys.stderr)
        return 2
    engine = GraniteEngine(args.model)
    rc = 0
    for name in args.inputs:
        pdf = Path(name).expanduser().resolve()
        if not pdf.is_file():
            print(json.dumps({"input": name, "error": "not found"}))
            rc = 1
            continue
        outdir = Path(args.outdir).expanduser() if args.outdir else pdf.parent
        print(json.dumps(engine.convert(pdf, outdir, args.pages, args.keep_doclang, args.password)),
              flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
