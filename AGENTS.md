# Agent notes for System Steward

## Python on this Mac: broken pyexpat (read before running Python)

Homebrew's Python bottles (3.13, 3.15) are built against a newer libexpat than macOS 26.0.1 ships
(it lacks `_XML_SetAllocTrackerActivationThreshold`). So `import pyexpat` fails, and with it
`plistlib` and `platform.mac_ver()`, which returns `''`. The visible symptoms point elsewhere:

- `pip install` crashes with `ValueError: invalid literal for int() with base 10: ''`
  (in `_mac_version.split(".")`).
- `python3 -m venv` fails with `ensurepip ... returned non-zero exit status 1`.
- `import pyexpat` shows `Symbol not found ... Expected in: /usr/lib/libexpat.1.dylib`.

This is not a sandbox, network or permission problem, and switching Python versions does not help.
**Fix:** put Homebrew's expat first on the library path for every Python step:

```sh
export DYLD_LIBRARY_PATH=/opt/homebrew/opt/expat/lib   # brew install expat, if it is missing
python3 -c "import pyexpat, platform; print(platform.mac_ver()[0])"   # prints 26.0.1 when fixed
```

The shipped installers use the same workaround: `Formula/system-steward.rb` (and its template in
`packaging/templates/`) and `docs/install.sh` (`with_expat`). The launcher applies it only when
`import pyexpat` fails. Keep all three in step when changing it.

## Running the tests

Requires Python 3.15 to match the release; CI pins `PYTHON_VERSION` in `.github/workflows/release.yml`.

```sh
export DYLD_LIBRARY_PATH=/opt/homebrew/opt/expat/lib
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -p "test_*.py"   # everything should pass; skips are platform-only
.venv/bin/ruff check .
```

- CI does not run the tests, so a failure is a regression unless it is a platform skip. Debug it;
  don't record it as a known failure.
- Tests that run Windows code paths on macOS/Linux must not depend on the host OS. Use
  `PureWindowsPath` for Windows paths and `ntpath` to split them. Mark code that needs real Windows
  (the `oem` codec, `_winapi`, which Python 3.15's `shutil.which` calls when `sys.platform` is
  `"win32"`) with `@unittest.skipUnless(sys.platform == "win32", ...)`.
- Patching `subprocess.Popen` affects every subprocess, including the `ps` calls that
  `platforms/darwin.py` makes for process identity. Assert on the specific call, not the call count.
