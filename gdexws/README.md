# gdexws

Service tools for data processing and management.

## Installation

### Release version (PyPI)

Install the latest published release:

```bash
pip install gdexws
```

Upgrade an existing install to the newest release:

```bash
pip install --upgrade gdexws
```

Runtime dependencies (`netCDF4`, `httpx`) are installed automatically.

### Developer version (GitHub)

Clone the repository and install `gdexws` in editable mode, so changes to the source take effect without reinstalling:

```bash
git clone https://github.com/NCAR/gdex-web-services.git
cd gdex-web-services
pip install -e ./gdexws
```

The version is derived from the repository's git tags, so install from a git clone (not a copied folder) to get a meaningful version number.

## HPC setup and continuous update

The HPC environment that PBS jobs use lives at `/glade/u/home/gdexdata/gdexwsenv`. It installs `gdexws[hpc]`: the `hpc` extra in [pyproject.toml](pyproject.toml) adds the `rda-python-*` packages that provide `gdexcp`, `dsarch` and `pywrapper-install`. ([requirements_hpc.txt](requirements_hpc.txt) is deprecated.)

- **Python:** 3.11 from `ncarenv/25.10` (`/glade/u/apps/casper/25.10/opt/view/bin/python3`).
- **User:** run every command below as `gdexdata` (`sudo -iu gdexdata`).
- **System tools:** `setfacl`/`getfacl` (OS package `acl`) must be on `PATH`.

### 1. Create the virtual environment

```bash
python3 -m venv /glade/u/home/gdexdata/gdexwsenv
source /glade/u/home/gdexdata/gdexwsenv/bin/activate        # bash/zsh
source /glade/u/home/gdexdata/gdexwsenv/bin/activate.csh    # csh/tcsh
```

### 2. Install the packages

```bash
/glade/u/home/gdexdata/gdexwsenv/bin/python -m pip install "gdexws[hpc]>=0.1.1"
```

### 3. Install the setuid wrappers (once per environment)

These let specialists run tools such as `gdexcp` as `gdexdata`, so copied files get the right owner and permissions.

**Important:** Run all of the following commands as `gdexdata`. Start a login shell as that user with `sudo -u gdexdata -i`, then run the commands below in that shell within the `gdexwsenv` env activated.

```bash
pywrapper-install -c                              # compile pywrapper (owned by gdexdata, setuid, mode 4750)
pywrapper-install --pgstart --username gdexdata   # create pgstart_gdexdata
pywrapper-install -l all                          # create the dsarch/gdexcp... symlinks through pgstart_gdexdata
```

`-c` and `--pgstart` are needed only once, when the environment is first set up. Don't repeat them when adding or upgrading packages; see [Adding or upgrading a package](#adding-or-upgrading-a-package).

### Daily automatic upgrade (gdexws only)

Add this to the `gdexdata` crontab to upgrade `gdexws` every day at 03:00:

```cron
0 3 * * * (date; /glade/u/home/gdexdata/gdexwsenv/bin/python -m pip install --upgrade --disable-pip-version-check "gdexws>=0.1.1") >> /glade/u/home/gdexdata/gdexwsenv-upgrade.log 2>&1
```

Check `/glade/u/home/gdexdata/gdexwsenv-upgrade.log` for the result of each run.

### Manual upgrade (gdexws only)

To upgrade just `gdexws` right away without waiting for the cron job, run as `gdexdata` (`sudo -iu gdexdata`):

```bash
/glade/u/home/gdexdata/gdexwsenv/bin/python -m pip install --upgrade "gdexws>=0.1.1"
```

Leaving out `[hpc]` and keeping pip's default upgrade strategy (`only-if-needed`) leaves the installed `rda-python-*` packages at their current versions; they are upgraded only if the new `gdexws` requires a newer version.

### Manual upgrade (all packages)

When the other packages (`rda-python-*`) need upgrading, run as `gdexdata` (`sudo -iu gdexdata`):

```bash
/glade/u/home/gdexdata/gdexwsenv/bin/python -m pip install --upgrade --upgrade-strategy eager "gdexws[hpc]>=0.1.1"
```

`eager` moves every `rda-python-*` package to its latest version too. Then check whether the setuid wrappers need anything, as described in [Adding or upgrading a package](#adding-or-upgrading-a-package).

### Adding or upgrading a package

When you add a package to the environment or upgrade one, `pip install` is usually all that is needed. Run the setuid wrapper commands below only in these cases (as `gdexdata`):

| What changed | Also run | Why |
|---|---|---|
| The package brings a new `setuid_*` program (check for a new `setuid_*` file in `/glade/u/home/gdexdata/gdexwsenv/bin/`) | `pywrapper-install -l all` | Links the new program through `pgstart_gdexdata`. Programs already linked are reported as "Already exists". |
| `rda-python-setuid` itself was upgraded (it shows in pip's "Successfully installed" line) | `pywrapper-install -u` | Rebuilds `pywrapper` and reinstalls every `pgstart_*` copy, including `pgstart_gdexdata`, so they all stay on the same version. |
| Anything else | nothing | |

```bash
/glade/u/home/gdexdata/gdexwsenv/bin/pywrapper-install -l all   # only for a new setuid_* program
/glade/u/home/gdexdata/gdexwsenv/bin/pywrapper-install -u       # only after rda-python-setuid is upgraded
```

Notes:

- Use `-u`, not `-c`, after upgrading `rda-python-setuid`: `-c` rebuilds only `pywrapper` and leaves the `pgstart_*` copies on the old version.
- Don't rerun `pywrapper-install --pgstart --username gdexdata`: `pgstart_gdexdata` is installed once per environment, and `-u` keeps it up to date.
- A package with only plain commands needs no wrapper step. For example, `rda-python-dbms` provides `pgddl`, which has no `setuid_*` entry. `dsarch` already runs as `gdexdata` through `pywrapper`, so the `pgddl` it starts runs as `gdexdata` too; it only has to be in the environment's `bin/`, which `pip install` takes care of.
- Running `-l all` or `-c` when they aren't needed does no harm; it is just unnecessary.

## CLI Commands

All tools run through the single `gdexws` command: `gdexws <tool> [options]`. Run `gdexws --help` to list tools and `gdexws <tool> --help` for a tool's options. `-d/--debug` is available on every tool.

Adding a tool: drop a module into `tools/` or `composers/` that defines `DESCRIPTION`, `add_arguments(parser)` and `run(args)`; it is discovered automatically as `gdexws <module-name-with-hyphens>`.

### add-global-meta

Add a global attribute to a netCDF file.

```bash
gdexws add-global-meta -f /path/to/file.nc -n "attribute_name" -v "attribute_value"
```

### create-exchange-dir

Create a directory directly under `/glade/campaign/collections/gdex/data/exchange` and grant an HPC user read/write access (`rwx`, plus a default ACL so new contents inherit it) via POSIX ACLs. The directory's group (`decs`, which includes `gdexdata`) also gets `rwx` the same way, so `copy-files`/`gdexcp` can write into it; the directory is setgid (mode `2775`) so new contents stay in that group, and others can read (`r-x`). Requires `setfacl`/`getfacl`.

```bash
gdexws create-exchange-dir --username <username> --dirname <dirname>
```

The directory name must be a single path component (`[A-Za-z0-9._-]`, starting with a letter or digit), the user must exist on the machine (and not be uid 0), and if the directory already exists the command logs a WARNING, changes nothing (no ACL is granted) and exits 0. If the name exists as anything other than a real directory (a file, or a symlink even to a directory), the command fails. If the ACL cannot be applied and verified, the new directory is removed.

## Development

From the repository root, with the developer version installed:

```bash
pip install pytest
pytest tests/gdexws_tests -v
```
