"""Batch formula inference in an isolated Paddle environment."""
import json
import os
from pathlib import Path
import sys
import shutil
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def worker_device():
    """Return the explicitly requested Paddle device for the secondary worker.

    CPU remains the safe default because the primary OCR process may already
    occupy most of an 8 GB GPU.  ``cuda`` is accepted as a convenience alias
    for Paddle's ``gpu`` device name.
    """
    value = os.environ.get('ZHIJIAN_FORMULA_DEVICE', 'cpu').strip().lower()
    if value not in {'cpu', 'gpu', 'cuda', 'auto'}:
        raise ValueError('ZHIJIAN_FORMULA_DEVICE must be cpu, gpu, or auto')
    return 'gpu' if value == 'cuda' else value


def select_device(requested, paddle_module):
    """Resolve a requested secondary device and report any safe CPU fallback."""
    if requested == 'cpu':
        return 'cpu', None
    try:
        available = (paddle_module.device.is_compiled_with_cuda()
                     and paddle_module.device.cuda.device_count() > 0)
    except Exception as exc:
        return 'cpu', f'CUDA capability check failed: {type(exc).__name__}: {exc}'
    if available:
        return 'gpu', None
    return 'cpu', 'Paddle runtime has no CUDA support'


def recognize_items(model, items, batch_size=1, *, stats=None, checkpoint=None):
    """Attempt batches, falling back to isolated calls on any batch failure."""
    output, errors = {}, {}
    if batch_size < 1:
        raise ValueError('batch_size must be positive')
    if stats is None:
        stats = {}
    stats.update(successful_batches=0, batch_fallbacks=0)
    def predict(batch):
        inputs = [item['crop'] for item in batch]
        values = list(model.predict(input=inputs if len(batch) > 1 else inputs[0], batch_size=len(batch)))
        if len(values) != len(batch):
            raise RuntimeError('formula recognizer returned an unexpected result count')
        parsed = []
        for value in values:
            data = value.json
            if isinstance(data, str):
                data = json.loads(data)
            result = data.get('res', data) if isinstance(data, dict) else None
            latex = result.get('rec_formula', '') if isinstance(result, dict) else ''
            if not isinstance(latex, str) or not latex.strip():
                raise ValueError('formula recognizer returned empty LaTeX')
            parsed.append(latex.strip())
        return parsed
    valid = []
    for item in items:
        item_id = str(item.get('id', ''))
        if not item_id or not item.get('crop'):
            errors[item_id or '<missing-id>'] = 'ValueError: formula item must contain id and crop'
        else:
            valid.append(item)
    for offset in range(0, len(valid), batch_size):
        batch = valid[offset:offset + batch_size]
        try:
            for item, latex in zip(batch, predict(batch)):
                output[str(item['id'])] = latex
            if len(batch) > 1:
                stats['successful_batches'] += 1
        except Exception as batch_error:
            if len(batch) > 1:
                stats['batch_fallbacks'] += 1
                for item in batch:
                    try:
                        output[str(item['id'])] = predict([item])[0]
                    except Exception as exc:
                        errors[str(item['id'])] = f'{type(exc).__name__}: {exc}'
            else:
                errors[str(batch[0]['id'])] = f'{type(batch_error).__name__}: {batch_error}'
        if checkpoint:
            checkpoint(output, errors)
    return output, errors

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    from semantic.pipeline import atomic_json, configure_runtime
    configure_runtime()
    os.environ.setdefault('PADDLE_PDX_MODEL_SOURCE', 'BOS')
    import paddle
    from paddleocr import FormulaRecognition
    request = Path(sys.argv[1])
    items = json.loads(request.read_text(encoding='utf-8'))
    # Paddle's native reader cannot open model files beneath some Unicode paths.
    source = Path(os.environ['PADDLE_PDX_CACHE_HOME'])/'official_models'/'PP-FormulaNet_plus-L'
    kwargs = {}
    if source.is_dir():
        cache = Path(tempfile.gettempdir())/'zhijian-models'/'PP-FormulaNet_plus-L'
        cache.mkdir(parents=True, exist_ok=True)
        for item in source.iterdir():
            dest = cache/item.name
            if item.is_file() and (not dest.exists() or dest.stat().st_size != item.stat().st_size):
                shutil.copy2(item, dest)
        kwargs['model_dir'] = str(cache)
    started = time.perf_counter()
    requested_device = worker_device()
    device, device_fallback = select_device(requested_device, paddle)
    model = FormulaRecognition(model_name='PP-FormulaNet_plus-L', device=device, **kwargs)
    load_seconds = time.perf_counter() - started
    batch_size = max(1, min(16, int(os.environ.get('ZHIJIAN_FORMULA_BATCH_SIZE', '1'))))
    stats = {'batch_size': batch_size, 'requested_device': requested_device,
             'device': device, 'model_load_seconds': load_seconds}
    if device_fallback:
        stats['device_fallback'] = device_fallback
    def checkpoint(output, errors):
        atomic_json(request.parent/'secondary-results.json', output)
        atomic_json(request.parent/'secondary-errors.json', errors)
    started = time.perf_counter()
    output, errors = recognize_items(model, items, batch_size, stats=stats, checkpoint=checkpoint)
    stats['recognition_seconds'] = time.perf_counter() - started
    atomic_json(request.parent/'secondary-results.json', output)
    atomic_json(request.parent/'secondary-errors.json', errors)
    atomic_json(request.parent/'secondary-timing.json', stats)
