"""Utility functions for the boreas object store."""

import boto3
import botocore.session
from botocore.exceptions import ClientError

OBJECT_STORE_ENDPOINT = "https://boreas.hpc.ucar.edu"

# gdexdata's AWS credentials on the HPC (group-readable by decs), profile [boreas].
# The path is set explicitly so it does not depend on $HOME of whoever runs the tool.
CREDENTIALS_FILE = "/glade/u/home/gdexdata/.aws/credentials"
CREDENTIALS_PROFILE = "boreas"

# error codes boto3 returns when a key is not in the bucket
_NOT_FOUND_CODES = ("404", "NoSuchKey", "NotFound")


def s3_client():
    """Build a boto3 S3 client for the boreas object store using gdexdata's boreas profile."""
    core_session = botocore.session.Session(profile=CREDENTIALS_PROFILE)
    core_session.set_config_variable("credentials_file", CREDENTIALS_FILE)
    session = boto3.Session(botocore_session=core_session)
    return session.client("s3", endpoint_url=OBJECT_STORE_ENDPOINT)

def object_exists(bucket: str, key: str, client=None) -> bool:
    """Check if an object exists on boreas.

    Parameters
    ----------
    bucket : str
        Bucket name, e.g. ``gdex-data``.
    key : str
        Object key, e.g. ``d123456/runA/file.nc``.
    client : botocore client, optional
        S3 client to reuse. A new one is built when not given.

    Returns
    -------
    bool
        True if the object exists, False if it does not.

    Raises
    ------
    botocore.exceptions.ClientError
        For any error other than not found (e.g. access denied).
    """
    if client is None:
        client = s3_client()
    try:
        client.head_object(Bucket=bucket, Key=key)
    except ClientError as err:
        code = err.response["Error"]["Code"]
        if code in _NOT_FOUND_CODES:
            return False
        raise
    return True
