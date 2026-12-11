"""Extract-job stage: snapshot the source table, run the free Parquet export, list what it produced."""
import datetime
import json
import pathlib

import requests

from .cost import utcnow
from .gcp import GcpHttpError

SOURCE_TABLE = ('patents-public-data', 'patents', 'publications')
SNAPSHOT_FIELDS = ('projectId', 'datasetId', 'tableId', 'location', 'numRows', 'numBytes', 'lastModifiedTime', 'etag')


def table_snapshot(gcp, table=SOURCE_TABLE):
    resource = gcp.table(table)
    snapshot = {key: resource.get(key) for key in SNAPSHOT_FIELDS}
    snapshot.update(resource.get('tableReference', {}))
    return snapshot


def save_json(path, data):
    path = pathlib.Path(path)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


def load_json(path, default=None):
    path = pathlib.Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def job_ok(job):
    status = job.get('status', {})
    return status.get('state') == 'DONE' and not status.get('errorResult')


class Export:
    """One extract job of ``table`` into ``gs://bucket/<folder>/<export_id>/part-*.parquet``.

    The job id and the export folder are written to disk *before* the job is submitted. After a network
    failure the same job id is looked up and waited for, so a full export can never be started twice.
    """

    def __init__(self, root, gcp, bucket, table=SOURCE_TABLE, folder='publications', compression='ZSTD'):
        self.meta = pathlib.Path(root) / '_meta'
        self.meta.mkdir(parents=True, exist_ok=True)
        self.gcp = gcp
        self.bucket = bucket
        self.table = tuple(table)
        self.folder = folder
        self.compression = compression

    @property
    def record_path(self):
        return self.meta / f'{self.folder}_export.json'

    @property
    def record(self):
        return load_json(self.record_path)

    def prefix(self, record=None):
        record = record or self.record
        return f"{self.folder}/{record['export_id']}/"

    def _submit(self, record):
        def submit():
            return self.gcp.start_extract_job(self.table, record['destination_uri'], record['job_id'],
                                              compression=self.compression,
                                              labels={'tool': 'patent-description-collector', 'stage': self.folder})
        try:
            return submit()
        except (GcpHttpError, requests.exceptions.RequestException) as exc:
            if getattr(exc, 'status', 0):
                raise  # BigQuery answered: a real error, not a lost request
            try:
                return self.gcp.job(record['job_id'])  # no answer: the job may exist already
            except GcpHttpError as lookup:
                if lookup.status == 404:
                    return submit()  # it does not; the same job id keeps a duplicate from being created
                raise

    def run(self, wait=True, on_poll=None, on_error=None, before_submit=None):
        record = self.record
        if record and job_ok(record.get('job', {})):
            return record
        if record is None:
            if before_submit is not None and not before_submit():
                raise RuntimeError('export not allowed by the budget gate')
            export_id = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            record = {
                'export_id': export_id,
                'job_id': f'patents_full_export_{export_id}',
                'destination_uri': f'gs://{self.bucket}/{self.folder}/{export_id}/part-*.parquet',
                'compression': self.compression,
                'bucket': self.bucket,
                'source_table': self.table,
                'source_before': table_snapshot(self.gcp, self.table),
                'started_at': utcnow(),
                'phase': 'submitting',
            }
            save_json(self.record_path, record)
        if not record.get('job'):
            record['job'] = self._submit(record)
            record['phase'] = 'submitted'
            save_json(self.record_path, record)
        if not wait:
            return record
        job = self.gcp.wait_job(record['job_id'], on_poll=on_poll, on_error=on_error)
        record.update(job=job, finished_at=utcnow(), source_after=table_snapshot(self.gcp, self.table),
                      phase='done' if job_ok(job) else 'failed')
        save_json(self.record_path, record)
        return record

    def collect(self):
        """List the exported objects; returns (record, objects) and stores both under _meta."""
        record = self.record
        if not record or not job_ok(record.get('job', {})):
            raise RuntimeError('no finished export job; run the export first')
        objects = sorted(self.gcp.list_objects(self.bucket, prefix=self.prefix(record)), key=lambda o: o['name'])
        path = self.meta / f'{self.folder}_objects.jsonl'
        with path.open('w', encoding='utf-8') as fh:
            for obj in objects:
                fh.write(json.dumps(obj, ensure_ascii=False) + '\n')
        return record, objects
