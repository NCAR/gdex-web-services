import pytest

from gdexws.schemas import file_format as ff
from gdexws.schemas.file_format import (FileFormat, find_file_format, find_name_format, get_file_format,
                                        get_file_formats)

NETCDF3 = get_file_format("netcdf3")
NETCDF4 = get_file_format("netcdf4")
CSV = get_file_format("csv")
ZARR = get_file_format("zarr")


class TestFileFormat:
    def test_matches_extension_case_insensitive(self, tmp_path):
        (tmp_path / "a.NC").touch()
        (tmp_path / "b.nc4").touch()
        (tmp_path / "c.csv").touch()
        assert NETCDF4.matches(tmp_path / "a.NC")
        assert NETCDF4.matches(tmp_path / "b.nc4")
        assert not NETCDF4.matches(tmp_path / "c.csv")
        assert NETCDF3.matches(tmp_path / "a.NC")
        assert not NETCDF3.matches(tmp_path / "b.nc4")

    def test_file_format_skips_folders(self, tmp_path):
        (tmp_path / "folder.nc").mkdir()
        assert not NETCDF4.matches(tmp_path / "folder.nc")

    def test_zarr_takes_folders_only(self, tmp_path):
        (tmp_path / "store.zarr").mkdir()
        (tmp_path / "file.zarr").touch()
        assert ZARR.matches(tmp_path / "store.zarr")
        assert not ZARR.matches(tmp_path / "file.zarr")

    def test_missing_path(self, tmp_path):
        assert not CSV.matches(tmp_path / "missing.csv")


class TestLookup:
    def test_every_format_is_enterable(self):
        for file_format in ff.FORMATS:
            assert ff.FILE_FORMATS[file_format.name] is file_format

    def test_get_file_format(self):
        assert get_file_format(" NetCDF4 ") is NETCDF4
        with pytest.raises(ValueError, match="known formats"):
            get_file_format("grib")

    def test_get_file_formats_dedupes(self):
        assert get_file_formats(["csv", "netcdf4", "CSV"]) == [CSV, NETCDF4]

    def test_get_file_formats_rejects_shared_extension(self):
        with pytest.raises(ValueError, match="'netcdf3' and 'netcdf4' both look for '.nc'"):
            get_file_formats(["netcdf3", "netcdf4"])

    def test_get_file_formats_needs_one(self):
        with pytest.raises(ValueError, match="At least one"):
            get_file_formats([])

    def test_find_file_format_none(self, tmp_path):
        (tmp_path / "x.txt").touch()
        assert find_file_format(tmp_path / "x.txt", [NETCDF4, CSV]) is None


class TestBuildLookup:
    """What adding to FORMATS does."""

    def test_new_format_with_several_extensions(self, tmp_path):
        grib = FileFormat(name="grib", dsarch_format="grib", extensions=(".grb", ".grib", ".grb2"))
        lookup = ff._build_lookup([NETCDF4, grib])
        (tmp_path / "x.grb2").touch()
        assert find_file_format(tmp_path / "x.grb2", [lookup["netcdf4"], lookup["grib"]]) is grib

    @pytest.mark.parametrize("formats, message", [
        ([NETCDF4, NETCDF4], "listed twice"),
        ([FileFormat(name="x", dsarch_format="x", extensions=("nc",))], "start with a dot"),
        ([FileFormat(name="x", dsarch_format="x", extensions=(".NC",))], "lower case"),
    ])
    def test_mistakes_are_caught(self, formats, message):
        with pytest.raises(ValueError, match=message):
            ff._build_lookup(formats)


@pytest.mark.parametrize("name, is_dir, expected", [
    ("runA/diag.1.nc", False, "netcdf4"),
    ("runA/DIAG.NC4", False, "netcdf4"),
    ("runA/store.zarr", True, "zarr"),
    ("runA/file.zarr", False, None),   # a Zarr store is a prefix, not one object
    ("runA/folder.nc", True, None),    # a NetCDF file is an object, not a prefix
    ("runA/notes.txt", False, None),
])
def test_find_name_format(name, is_dir, expected):
    formats = get_file_formats(["netcdf4", "zarr"])
    found = find_name_format(name, is_dir, formats)
    if expected is None:
        assert found is None
    else:
        assert found.name == expected
