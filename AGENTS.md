# aiskillsync contributor notes

## Versioning and pipx releases

`aiskillsync` is consumed as a pipx-installed CLI. **Every commit that changes
this repository must bump the patch version by one** in `pyproject.toml` →
`[project].version`. That is the only place the version is written:
`aiskillsync/__init__.py` derives `__version__` from the installed package
metadata or, in a checkout, from `pyproject.toml`, and
`tests/test_version_consistency.py` fails if a literal comes back. Versioning is
simple patch-only increments: `0.1.0` → `0.1.1` → `0.1.2`.

Before committing, check that the checkout and the built package metadata both
report the new version. Do not assume the ambient Python has the `build`
module; `uv build` brings its own isolated build environment:

```bash
python3 -m aiskillsync --version             # run from the checkout root
out=$(mktemp -d)
uv build --wheel --out-dir "$out"            # or: uvx --from build pyproject-build --wheel --outdir "$out"
unzip -p "$out"/aiskillsync-*.whl '*.dist-info/METADATA' | grep '^Version:'
rm -rf build aiskillsync.egg-info            # a stale egg-info in the checkout shadows pyproject's version
```

## Activating a lane

The `aiskillsync` command on PATH is a pipx venv installed from GitHub. A source
build, a worktree, or `python3 -m aiskillsync` from a checkout never updates
it. A change is active only after it is merged and pushed to the lane branch the
CLI was installed from, and the CLI is updated. Because every commit bumps the
version, the normal update path is:

```bash
pipx upgrade aiskillsync
aiskillsync --version                        # must print the version you just pushed
```

Use `pipx install --force` only for a first install or a deliberate lane
switch; do not use it as the routine update mechanism:

```bash
pipx install --force git+https://github.com/ghostonbutterbread/aiskillsync.git@beta   # beta lane
pipx install --force git+https://github.com/ghostonbutterbread/aiskillsync.git        # default branch
```

To see which lane a host runs, read `package_or_url` in
`~/.local/share/pipx/venvs/aiskillsync/pipx_metadata.json`.

## Change discipline

- Keep CLI/config changes backward compatible unless a migration is documented.
- Add focused tests for every changed behavior and run the full unittest suite.
- Do not edit a user's `~/.config/aiskillsync/config.yaml` while developing the tool.
