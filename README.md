# 纸间 · 本地 PDF 转 Word

PaperSpace / 纸间 is an experimental local-first PDF-to-Word project. It contains a legacy desktop converter and an optional semantic reconstruction workflow for paragraphs, tables, figures, and editable Word math. The semantic workflow is experimental: formula correctness and layout fidelity still require human review.

## Privacy and limitations

- PDF content and extracted crops are processed locally; the application does not upload documents to a conversion service.
- Model weights are not included. First-time setup downloads public dependencies and models; fully offline use requires those assets to already be installed.
- The semantic workflow may reflow pages. It does not promise page-for-page reproduction.
- A native Word math object is not evidence that the recognized formula is correct. Review model warnings and check the exported document against the source.
- Copyrighted and user-provided validation PDFs, private annotation records, internal holdout material, and local model weights are intentionally not distributed in this repository.

## Windows quick start

Use 64-bit Python and a compatible NVIDIA driver for CUDA 12.8 GPU inference. CPU mode is available for compatibility and troubleshooting.

```powershell
Set-Location '<clone-directory>/zhijian'
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ./setup_semantic.ps1 -Python python
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ./launch_semantic.ps1
```

The local web interface defaults to `http://127.0.0.1:8391/`. It binds to loopback only. Do not expose the service to a public network without independently reviewing the security and deployment model.

CLI example:

```powershell
& ./.venv-gpu/Scripts/python.exe ./scripts/semantic_convert.py 'C:/Documents/input.pdf' --out 'C:/Documents/output.docx' --engine paddle --device cuda --json
```

Supported semantic engines: `paddle`, `docling`. Devices: `auto`, `cuda`, `cpu`.

Optional formula cross-checking uses a separate environment; see `setup_semantic.ps1` and the `requirements-semantic-formula*.txt` files.

## Tests

```powershell
& ./.venv-gpu/Scripts/python.exe -B -m unittest discover -s tests -p 'test*.py'
& ./.venv-gpu/Scripts/python.exe -B -m unittest discover -s tests_semantic -p 'test*.py'
```

Tests in this public snapshot cover software behavior and synthetic fixtures. Private source documents and withheld validation labels are not part of the repository.

## License

This project is distributed under GNU AGPL-3.0. Review `LICENSE` and `THIRD-PARTY-NOTICES.md`, including component-specific and bundled KaTeX notices.
