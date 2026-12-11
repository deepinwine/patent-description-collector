"""Google Cloud REST client for `full-export` (BigQuery metadata + extract jobs, Cloud Storage objects).

No SQL is ever submitted through this module: the full-export path only reads table metadata, runs free
extract jobs and moves objects in and out of a Cloud Storage bucket.
"""
import os
import random
import threading
import time
import urllib.parse

import google.auth.transport.requests
import requests
from google.auth import exceptions as gauth_exceptions
from google.oauth2 import service_account

BQ_API = 'https://bigquery.googleapis.com/bigquery/v2'
GCS_API = 'https://storage.googleapis.com/storage/v1'
SCOPES = ('https://www.googleapis.com/auth/cloud-platform',)
USER_AGENT = 'patent-description-collector/full-export'
RETRYABLE_STATUSES = (408, 429, 500, 502, 503, 504)


def error_message(response):
    try:
        return response.json()['error']['message']
    except Exception:
        return response.text[:300]


class GcpHttpError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(f'HTTP {status}: {message[:300]}')
        self.status = status
        self.message = message

    @property
    def retryable(self):
        return self.status in RETRYABLE_STATUSES


class GcpRest:
    """One service-account credential, one HTTP session per thread, exponential backoff on transient errors."""

    def __init__(self, credentials_path=None, project=None):
        path = credentials_path or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
        if not path or not os.path.exists(path):
            raise FileNotFoundError('service account key not found; pass --credentials or set GOOGLE_APPLICATION_CREDENTIALS')
        self.credentials_path = path
        self._credentials = service_account.Credentials.from_service_account_file(path, scopes=SCOPES)
        self.project = project or self._credentials.project_id
        self.service_account = self._credentials.service_account_email
        self._local = threading.local()

    @property
    def session(self):
        session = getattr(self._local, 'session', None)
        if session is None:
            session = google.auth.transport.requests.AuthorizedSession(self._credentials)
            session.headers['User-Agent'] = USER_AGENT
            self._local.session = session
        return session

    def request(self, method, url, params=None, json_body=None, ok_statuses=(200, 201, 204), retries=6, timeout=120):
        delay, last = 1.0, None
        for attempt in range(retries + 1):
            try:
                response = self.session.request(method, url, params=params, json=json_body, timeout=timeout)
                if response.status_code in ok_statuses:
                    return response
                last = GcpHttpError(response.status_code, error_message(response))
                if not last.retryable or attempt == retries:
                    raise last
                retry_after = response.headers.get('Retry-After')
                if retry_after and retry_after.isdigit():
                    delay = max(delay, min(int(retry_after), 120))
            except (gauth_exceptions.TransportError, requests.exceptions.RequestException) as exc:
                last = GcpHttpError(0, repr(exc)[:300])
                if attempt == retries:
                    raise last
            time.sleep(delay * (0.5 + random.random()))
            delay = min(delay * 2, 60)
        raise last

    def warm_up(self):
        """Fetch the access token now so the first timed request does not pay for it."""
        delay = 1.0
        for attempt in range(8):
            try:
                self._credentials.refresh(google.auth.transport.requests.Request())
                return
            except (gauth_exceptions.TransportError, requests.exceptions.RequestException):
                if attempt == 7:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 30)

    @staticmethod
    def _json(response):
        return response.json()

    # ---- BigQuery: metadata and extract jobs only -------------------------------------------
    def table(self, table):
        project, dataset, table_id = table
        return self._json(self.request('GET', f'{BQ_API}/projects/{project}/datasets/{dataset}/tables/{table_id}'))

    def start_extract_job(self, source, destination_uri, job_id, compression='ZSTD', destination_format='PARQUET', labels=None):
        body = {
            'jobReference': {'projectId': self.project, 'location': 'US', 'jobId': job_id},
            'configuration': {
                'extract': {
                    'sourceTable': {'projectId': source[0], 'datasetId': source[1], 'tableId': source[2]},
                    'destinationUri': destination_uri,
                    'destinationFormat': destination_format,
                    'compression': compression,
                },
                'labels': labels or {},
            },
        }
        return self._json(self.request('POST', f'{BQ_API}/projects/{self.project}/jobs', json_body=body))

    def job(self, job_id, location='US', timeout_ms=None):
        params = {'location': location, 'projection': 'full'}
        if timeout_ms:
            params['timeoutMs'] = timeout_ms
        return self._json(self.request('GET', f'{BQ_API}/projects/{self.project}/jobs/{job_id}', params=params, timeout=180))

    def cancel_job(self, job_id, location='US'):
        return self._json(self.request('POST', f'{BQ_API}/projects/{self.project}/jobs/{job_id}/cancel',
                                       params={'location': location}, json_body={}))

    def wait_job(self, job_id, location='US', poll_seconds=30, on_poll=None, on_error=None):
        while True:
            try:
                job = self.job(job_id, location, timeout_ms=min(poll_seconds * 1000, 60000))
            except GcpHttpError as exc:
                if exc.status:
                    raise  # definitive API error; status 0 means the network kept failing
                if on_error:
                    on_error(exc)
                time.sleep(max(poll_seconds, 60))
                continue
            if job.get('status', {}).get('state') == 'DONE':
                return job
            if on_poll:
                on_poll(job)
            time.sleep(poll_seconds)

    # ---- Cloud Storage: objects only --------------------------------------------------------
    def list_objects(self, bucket, prefix=None):
        params = {'maxResults': 1000, 'fields': 'nextPageToken,items(name,size,md5Hash,crc32c,generation,timeCreated)'}
        if prefix:
            params['prefix'] = prefix
        while True:
            body = self._json(self.request('GET', f'{GCS_API}/b/{bucket}/o', params=params))
            for obj in body.get('items', []):
                yield obj
            token = body.get('nextPageToken')
            if not token:
                return
            params = dict(params, pageToken=token)

    def delete_object(self, bucket, name):
        self.request('DELETE', f'{GCS_API}/b/{bucket}/o/{urllib.parse.quote(name, safe="")}')

    def object_url(self, bucket, name):
        return f'{GCS_API}/b/{bucket}/o/{urllib.parse.quote(name, safe="")}'
