"""Pydantic models for request/response schemas across all endpoints."""

from typing import Annotated, List, Optional
from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def validate_files(file_paths: List[str]) -> List[str]:
    """Validate that all file paths are relative and don't escape base directory.

    Parameters
    ----------
    file_paths : List[str]
        List of file paths to validate.

    Returns
    -------
    List[str]
        The validated file paths.

    Raises
    ------
    ValueError
        If any path is absolute or contains path traversal attempts.
    """
    for file_path in file_paths:
        if file_path.startswith('/'):
            raise ValueError(f"File paths must be relative, got absolute path: {file_path}")
        if ".." in file_path:
            raise ValueError(f"Path traversal not allowed: {file_path}")
    return file_paths


class Command(BaseModel):
    """Model for a transformation command with flexible attributes.

    Allows any key-value pairs in addition to the required 'command' field.
    This enables support for different command types and their specific parameters.
    """
    command: str

    model_config = ConfigDict(extra='allow')

class ChainTask(BaseModel):
    """One step of a transform chain: a list of files and the commands to run on them.

    Each command runs once per file, in order. With an empty Files list, each
    command runs once with no file (e.g. create_exchange_dir, copy_files).
    """
    # validate_files is used to ensure that all file paths are relative and do not contain path traversal attempts.
    files: Annotated[List[str], AfterValidator(validate_files)] = Field(alias="Files")
    commands: List[Command] = Field(alias="Commands")


class TransformRequest(BaseModel):
    """Request model for transformation operations.

    demo json payload format :
    {
        "ChainTasks": [
            {
                "Files": ["Web-services/test.nc"],
                "Commands": [
                    {
                    "command": "add_global_meta",
                    "global-attr-name": "gdex_dsid",
                    "global-attr-value": "dPayLoadTest",
                    "debug": true
                    }
                ]
            },
            {
                "Files": [],
                "Commands": [
                    {"command": "create_exchange_dir", "username": "jdoe", "dirname": "d999999"}
                ]
            }
        ],
        "CallbackUrl": "https://portal.example/api/gdex-services-event"
    }

    All ChainTasks run in order inside one PBS job; the job stops at the first
    failing command, so later ChainTasks do not run.

    CallbackUrl is optional. When provided, the final job result is POSTed to
    it once, after the whole chain finishes (or fails). It is never written
    into the HPC payload.
    """
    # Default example shown (and prefilled by "Try it out") in the OpenAPI docs:
    # the most common chain, create an exchange directory, then copy into it.
    # copy_files' target is relative to the exchange root, so it names the
    # directory the first task created.
    model_config = ConfigDict(json_schema_extra={
        "examples": [
            {
                "ChainTasks": [
                    {
                        "Files": [],
                        "Commands": [
                            {
                                "command": "create_exchange_dir",
                                "username": "<UcarAccount>/<username>",
                                "dirname": "<UcarAccount>-<ProjAbbreviation>"
                            }
                        ]
                    },
                    {
                        "Files": [],
                        "Commands": [
                            {
                                "command": "copy_files",
                                "source": "/glade/derecho/scratch/jdoe/run1",
                                "target": "exchange_space_folder('<UcarAccount>-<ProjAbbreviation>')"
                            }
                        ]
                    }
                ],
                "CallbackUrl": "https://gdex.ucar.edu/submitportal/gdex-services-event/"
            }
        ]
    })

    chain_tasks: List[ChainTask] = Field(alias="ChainTasks", min_length=1)
    callback_url: Optional[str] = Field(default=None, alias="CallbackUrl")

    def all_files(self) -> List[str]:
        """Return every file path across all ChainTasks, in order."""
        files = []
        for task in self.chain_tasks:
            files.extend(task.files)
        return files

class ComplianceRequest(BaseModel):
    """Request model for POST /files/check-compliance.

    demo json payload format :
    {
        "Path": "/glade/campaign/collections/gdex/data/d999999/",
        "Recursive": true,
        "CallbackUrl": "https://gdex.ucar.edu/submitportal/gdex-services-event/"
    }

    Path is an absolute path to a file or directory under /glade/ (the router
    enforces the root). Recursive only matters for a directory: when false,
    only the files directly inside it are scanned. CallbackUrl is optional and
    must be one of the allowlisted portal URLs.
    """
    path: str = Field(alias="Path", min_length=1)
    recursive: bool = Field(default=True, alias="Recursive")
    callback_url: Optional[str] = Field(default=None, alias="CallbackUrl")
