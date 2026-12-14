import json
from pathlib import Path
import shutil
import time
import subprocess
import sys

root = Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else Path(__file__).resolve().parent
workspace = root / 'work'
snapshot = '/mnt/backup/patents-public-data'
worker = int(sys.argv[1])
worker_count = int(sys.argv[2]) if len(sys.argv) > 2 else 2
if not 1 <= worker <= worker_count:
    raise ValueError("Worker index must be between 1 and the worker count")
manifest = json.loads((workspace / 'shards_manifest.json').read_text())
pause = root / 'PAUSED-access'
for shard in manifest['shards'][worker - 1::worker_count]:
    out = root / 'parquet' / shard['name']
    if (root / 'hpc-reservations' / shard['name']).exists():
        continue
    if (out / 'patents.duckdb').is_file():
        continue
    if pause.exists() or not root.parent.is_mount():
        sys.exit(75)
    if shutil.disk_usage(root).free < 100 * 1024**3:
        print('Disk space below 100 GiB; worker paused.', flush=True)
        sys.exit(75)
    db_workspace = workspace / shard['name']
    progress = db_workspace / 'progress.json'
    with (root / 'logs' / (shard['name'] + '.log')).open('a') as log:
        status = subprocess.run([
            sys.executable, '-m', 'patent_collector', 'batch', '--workspace', str(workspace),
            '--chunk-size', str(manifest['chunk_size']), '--shards', str(shard['index']),
            '--delay', '5', '--retry-rounds', '2', '--max-access-pauses', '1',
            '--max-network-pauses', '2', '--no-save-html',
        ], stdout=log, stderr=subprocess.STDOUT, timeout=6 * 3600).returncode
    state = json.loads(progress.read_text())['state'] if progress.exists() else ''
    if state == 'paused_access_limit':
        pause.touch()
        print(f'{shard["name"]}: access limited; automatic restart disabled.', flush=True)
        sys.exit(75)
    if status:
        print(f'{shard["name"]}: failed with {status} ({state}); will resume.', flush=True)
        sys.exit(1)
    if out.exists():
        out.rename(root / f'{shard["name"]}.incomplete-{time.time_ns()}')
    subprocess.run([
        sys.executable, '-m', 'patent_collector.warehouse', '--workspace', str(db_workspace),
        '--snapshot', snapshot, '--output', str(out),
    ], check=True, timeout=900)
    print(f'{shard["name"]}: {state}; Parquet exported.', flush=True)
