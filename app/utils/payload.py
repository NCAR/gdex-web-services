"""Utilities for generating and uploading transformation payloads to Boreas."""

import json
from typing import Dict, Any

from app.schemas.models import TransformRequest
from app.utils.boreas import _OBJECT_STORE_ENDPOINT, s3_client

_BUCKET = "gdex-services"
_PAYLOAD_PREFIX = "services_tmp/payloads"


def _transform_request_to_payload(request: TransformRequest) -> Dict[str, Any]:
    """Turn a TransformRequest (Pydantic object) into the payload dict for the HPC side.

    The output differs from the model in
    two ways:

    - Keys are renamed to the PascalCase wire format the HPC side expects
      ("ChainTasks", "Files", "Commands"). Command entries keep their own keys
      as sent.
    - CallbackUrl is dropped on purpose; the HPC side never needs it.

    Parameters
    ----------
    request : TransformRequest
        The transformation request object.

    Returns
    -------
    dict
        JSON-serializable dictionary with a "ChainTasks" key: a list of
        {"Files": [...], "Commands": [...]} entries.
    """
    chain_tasks = []
    for task in request.chain_tasks:
        commands = []
        for cmd in task.commands:
            commands.append(cmd.model_dump())
        chain_tasks.append({"Files": task.files, "Commands": commands})
    return {"ChainTasks": chain_tasks}


def _upload_payload(
    payload_dict: Dict[str, Any],
    filename: str = "transform.payload.json",
    prefix: str = _PAYLOAD_PREFIX
) -> str:
    """Upload payload dictionary to Boreas object store.

    Parameters
    ----------
    payload_dict : dict
        The payload dictionary to upload.
    filename : str, optional
        Name of the file in the object store. Default: "transform.payload.json"
    prefix : str, optional
        S3 prefix/directory for payload storage. Default: "services_tmp/payloads"

    Returns
    -------
    str
        Public HTTPS URL to the uploaded payload.
    """
    payload_json = json.dumps(payload_dict, indent=2)

    key = f"{prefix}/{filename}"
    s3_client().put_object(
        Bucket=_BUCKET,
        Key=key,
        Body=payload_json.encode("utf-8"),
        ContentType="application/json",
        ACL="public-read",
    )

    return f"{_OBJECT_STORE_ENDPOINT}/{_BUCKET}/{key}"


def create_transform_payload(
    request: TransformRequest,
    request_id: str,
    prefix: str = _PAYLOAD_PREFIX
) -> str:
    """Serialize TransformRequest and upload to Boreas object store.

    Parameters
    ----------
    request : TransformRequest
        The transformation request object to upload.
    request_id : str
        Unique request identifier (UUID) used in filename.
    prefix : str, optional
        S3 prefix/directory for payload storage. Default: "services_tmp/payloads"

    Returns
    -------
    str
        Public HTTPS URL to the uploaded payload.
    """
    filename = f"transform.payload.{request_id}.json"
    payload_dict = _transform_request_to_payload(request)
    return _upload_payload(payload_dict, filename=filename, prefix=prefix)
