"""File formats a dataset can hold: what a user enters, which files to look for,
and what dsarch calls the format.

How to change the formats
-------------------------
Everything you edit is the ``FORMATS`` list in the block marked ``EDIT HERE`` below:

- **New format**: add one ``FileFormat(...)`` entry to ``FORMATS``.
- **New extension for a format**: add it to that entry's ``extensions``
  (all of them are looked for when the format is entered).

Nothing else needs changing: ``dsarch-archived --data-format`` and its help text
read ``FORMATS`` at start-up.

Examples
--------
>>> get_file_format("netcdf4").extensions
('.nc', '.nc4')
>>> get_file_format("zarr").dsarch_format
'zarr'
"""
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class FileFormat:
    """One file format.

    Attributes
    ----------
    name : str
        Name the user enters, e.g. ``netcdf4``. Lower case.
    dsarch_format : str
        Data format dsarch records for the file (``dsarch -df`` and the input
        file's ``DataFormat`` column).
    extensions : tuple of str
        Lower case extensions, with the dot, to look for, e.g. ``(".nc", ".nc4")``.
    is_directory : bool
        True when one "file" is a folder (a Zarr store, ``*.zarr``). Plain
        files are then skipped, and folders with a matching name are taken.
    """

    name: str
    dsarch_format: str
    extensions: Tuple[str, ...]
    is_directory: bool = False

    def matches(self, path: Path) -> bool:
        """Whether ``path`` has one of the extensions and is a file or a folder as expected.

        The path must exist; symlinks are left to the caller.
        """
        if self.is_directory:
            if not path.is_dir():
                return False
        else:
            if not path.is_file():
                return False
        return self.matches_name(path.name, self.is_directory)

    def matches_name(self, name: str, is_dir: bool) -> bool:
        """Whether an entry called ``name`` has one of the extensions and the right kind.

        For entries that are not local paths, e.g. object storage keys, where
        ``is_dir`` tells whether the name is a prefix (folder) or an object (file).
        """
        if PurePosixPath(name).suffix.lower() not in self.extensions:
            return False
        return is_dir == self.is_directory


# =============================================================================
# EDIT HERE: the supported formats
# =============================================================================

FORMATS: List[FileFormat] = [
    FileFormat(
        name="netcdf3",             # what the user enters (--data-format netcdf3)
        dsarch_format="cfnetcdf",   # what dsarch/gatherxml records
        extensions=(".nc",),        # every extension to look for
    ),
    FileFormat(
        name="netcdf4",
        dsarch_format="hdf5nc4",
        extensions=(".nc", ".nc4"),
    ),
    FileFormat(
        name="csv",
        dsarch_format="csv",
        extensions=(".csv",),
    ),
    FileFormat(
        name="zarr",
        dsarch_format="zarr",
        extensions=(".zarr",),
        is_directory=True,          # a Zarr store is a folder, not a file
    ),
]

# =============================================================================
# No need to edit below this line.
# =============================================================================


def _build_lookup(formats: Sequence[FileFormat]) -> Dict[str, FileFormat]:
    """Format name -> FileFormat. Checks the block above for mistakes."""
    lookup: Dict[str, FileFormat] = {}
    for file_format in formats:
        if file_format.name in lookup:
            raise ValueError(f"Format '{file_format.name}' is listed twice in FORMATS")
        for ext in file_format.extensions:
            if not ext.startswith(".") or ext != ext.lower():
                raise ValueError(f"Format '{file_format.name}': extension '{ext}' must be lower case "
                                 "and start with a dot")
        lookup[file_format.name] = file_format
    return lookup


# Format name a user may enter -> FileFormat.
FILE_FORMATS: Dict[str, FileFormat] = _build_lookup(FORMATS)


def get_file_format(name: str) -> FileFormat:
    """Return the ``FileFormat`` for an entered name (case is ignored).

    Raises
    ------
    ValueError
        If the name is not in ``FILE_FORMATS``.
    """
    key = name.strip().lower()
    if key not in FILE_FORMATS:
        known = ", ".join(sorted(FILE_FORMATS))
        raise ValueError(f"Unknown data format '{name}'; known formats: {known}")
    return FILE_FORMATS[key]


def get_file_formats(names: Sequence[str]) -> List[FileFormat]:
    """Return the ``FileFormat`` for each entered name, each format once.

    Raises
    ------
    ValueError
        If a name is unknown, no name is given, or two of the formats look for the
        same extension (e.g. ``netcdf3`` and ``netcdf4`` both want ``.nc``), since a
        file could then not be given one format.
    """
    if not names:
        raise ValueError("At least one data format is needed")
    formats: List[FileFormat] = []
    owner: Dict[str, str] = {}
    for name in names:
        file_format = get_file_format(name)
        if file_format in formats:
            continue
        for ext in file_format.extensions:
            if ext in owner:
                raise ValueError(
                    f"Data formats '{owner[ext]}' and '{file_format.name}' both look for '{ext}'; "
                    "enter only one of them")
            owner[ext] = file_format.name
        formats.append(file_format)
    return formats


def find_file_format(path: Path, formats: Sequence[FileFormat]) -> Optional[FileFormat]:
    """Return the first format in ``formats`` that ``path`` matches, or None."""
    for file_format in formats:
        if file_format.matches(path):
            return file_format
    return None


def find_name_format(name: str, is_dir: bool, formats: Sequence[FileFormat]) -> Optional[FileFormat]:
    """Return the first format in ``formats`` that the entry ``name`` matches, or None.

    Like ``find_file_format`` for entries that are not local paths (object storage).
    """
    for file_format in formats:
        if file_format.matches_name(name, is_dir):
            return file_format
    return None
