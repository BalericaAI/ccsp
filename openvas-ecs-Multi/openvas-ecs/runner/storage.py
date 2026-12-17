"""Tiny object-store shim so the same runner works on AWS (s3://) and GCP (gs://)."""

from urllib.parse import urlparse


def split(url):
    u = urlparse(url)
    if u.scheme not in ("s3", "gs") or not u.netloc:
        raise ValueError(f"unsupported storage URL: {url!r} (use s3://bucket/prefix or gs://bucket/prefix)")
    return u.scheme, u.netloc, u.path.lstrip("/")


class ObjectStore:
    def __init__(self):
        self._s3 = None
        self._gcs = None

    def _client(self, scheme):
        if scheme == "s3":
            if self._s3 is None:
                import boto3

                self._s3 = boto3.client("s3")
            return self._s3
        if self._gcs is None:
            from google.cloud import storage

            self._gcs = storage.Client()
        return self._gcs

    def put(self, url, body, content_type):
        scheme, bucket, key = split(url)
        if scheme == "s3":
            self._client("s3").put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)
        else:
            self._client("gs").bucket(bucket).blob(key).upload_from_string(body, content_type=content_type)

    def exists(self, url):
        scheme, bucket, key = split(url)
        if scheme == "s3":
            client = self._client("s3")
            try:
                client.head_object(Bucket=bucket, Key=key)
                return True
            except client.exceptions.ClientError:
                return False
        return self._client("gs").bucket(bucket).blob(key).exists()


def join(base, *parts):
    return "/".join([base.rstrip("/")] + [p.strip("/") for p in parts])
