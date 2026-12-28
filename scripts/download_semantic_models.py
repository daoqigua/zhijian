"""Download pinned public local models, without sending any documents."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.request
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
# HuggingFace is unreachable from some networks; set HF_ENDPOINT to a mirror
# such as https://hf-mirror.com to download the same pinned revisions.
HF_ENDPOINT = os.environ.get('HF_ENDPOINT', 'https://huggingface.co').rstrip('/')
MODELS = {
    'layout': ('PaddlePaddle/PP-DocLayoutV3_safetensors',
               'e4f489dc536556fc1be02b973ba06756e0d4a2ac'),
    'vision': ('PaddlePaddle/PaddleOCR-VL-1.6',
               'c5630abae1d940eafe0697512a0325494b02ab42'),
}


def safe_target(directory, filename):
    if not isinstance(filename, str) or '\\' in filename or filename.startswith('/'):
        raise ValueError('Invalid model path')
    parts = filename.split('/')
    if any(part in ('', '.', '..') or ':' in part for part in parts):
        raise ValueError('Invalid model path')
    target = directory.joinpath(*parts)
    if not target.resolve().is_relative_to(directory.resolve()):
        raise ValueError('Model path escapes target directory')
    return target


def valid_file(path, metadata):
    if not path.is_file() or type(metadata.get('size')) is not int or path.stat().st_size != metadata['size']:
        return False
    lfs = metadata.get('lfs') or {}
    expected = lfs.get('sha256')
    if expected:
        digest = hashlib.sha256()
    else:
        expected = metadata.get('blobId')
        if not expected:
            return False
        digest = hashlib.sha1()
        digest.update(f"blob {metadata['size']}\0".encode())
    with path.open('rb') as stream:
        while chunk := stream.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest() == expected


def download_model(name):
    repo, revision = MODELS[name]
    directory = ROOT / 'models' / name
    directory.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        HF_ENDPOINT + '/api/models/' + repo + '/revision/' + revision + '?blobs=true',
        headers={'User-Agent': 'Mozilla/5.0 (zhijian-model-downloader)'})
    info = json.load(urllib.request.urlopen(request, timeout=60))
    files = [x for x in info['siblings'] if not x['rfilename'].startswith('.')]

    def fetch(metadata):
        filename = metadata['rfilename']
        target = safe_target(directory, filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        if valid_file(target, metadata):
            return filename
        temp = target.with_suffix(target.suffix + '.part')
        url = HF_ENDPOINT + '/' + repo + '/resolve/' + revision + '/' + quote(filename, safe='/')
        request = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (zhijian-model-downloader)'})
        with urllib.request.urlopen(request, timeout=180) as response, temp.open('wb') as stream:
            while chunk := response.read(4 * 1024 * 1024):
                stream.write(chunk)
        if not valid_file(temp, metadata):
            raise ValueError('Downloaded model failed integrity check: ' + filename)
        os.replace(temp, target)
        print(name + '/' + filename + ' downloaded', flush=True)
        return filename

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(fetch, files))
    hashes = {}
    for metadata in files:
        filename = metadata['rfilename']
        h = hashlib.sha256()
        with (directory / filename).open('rb') as stream:
            while chunk := stream.read(8 * 1024 * 1024):
                h.update(chunk)
        hashes[filename] = h.hexdigest()
    (directory/'download-manifest.json').write_text(json.dumps(
        {'repo': repo, 'revision': revision, 'sha256': hashes}, indent=2), encoding='utf-8')
    return str(directory)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        for path in pool.map(download_model, MODELS):
            print(path, flush=True)
