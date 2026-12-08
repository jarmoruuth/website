# Website and PixInsight repository deployment

One Python script deploys a local site copy to one or more Ubuntu servers over SSH/SFTP. Each site
(ai, am, main, map, ...) has its own JSON file. Changes are detected with SHA-256 hashes stored in a
manifest on each server, and every command supports `--dry-run`.

## Install

1. Python 3.10+ and `python -m pip install -r requirements.txt` (Paramiko).
2. SSH keys must be in OpenSSH format (Paramiko can't read PuTTY `.ppk`). Each server's host key
   must be in `%USERPROFILE%\.ssh\known_hosts`; unknown hosts are rejected.
3. The JSON files here are templates with placeholder values. Copy the tool to your working
   location and fill in real hosts, users, key paths and folders there. Don't commit real values.

## Configuration

- `servers.json` holds the shared servers. Site files pull it in with `"include": "servers.json"`.
- `deploy.json` is the default config, an example AutoIntegrate site with environments `product`,
  `test` and `debug`. Its `"name"` (`ai`) keeps its server manifests separate from other sites.
  - `debug` is limited to the `autointegrate` and `v8` components by its `"components"` list.
- For other sites, copy it (e.g. `am.json`) and pick it with `--config am`, which means `am.json`
  next to `deploy.py`, or give a full path. Without `--config`, `deploy.json` is used.

Environment keys:

| Key | Meaning |
|---|---|
| `local_root` | Local folder of this environment |
| `remote_root` | Absolute folder on the server |
| `servers` | Optional subset of server names (default: all) |
| `components` | Optional allow-list of components for this environment |
| `manifest_path` | Optional; default `deploy-state/<site>-<env>.json` in the SSH user's home |

Components list `files`, which can be exact names or wildcards (`*.html` is top level only; use
`dir/**/*.html` for nested files), plus optional `exclude` patterns. **Name release files exactly.**
The server is case-sensitive, so exact names in the config are always published with the config's
spelling, whatever their case on the Windows disk. For example, the local `AutoIntegrate-v8.zip` is
published as `autointegrate-v8.zip`, the name the XRI uses.

Optional `transforms` render a file before upload without changing the local source. Each
`replacements` entry swaps a token for the contents of a key file (absolute path, or relative to
`local_root`) or of an environment variable (`"env": "NAME"`). Replacements run in the listed
order. `destinations` publishes the result under one or more names. Example for a map site, where
`map.html` is also published as `map2.html` for historical reasons:

```json
"transforms": [
  {
    "source": "map.html",
    "destinations": ["map.html", "map2.html"],
    "replacements": [
      { "find": "GOOGLE_API_KEY", "file": "/replace-path-to-your-map.key" },
      { "find": "MML_API_KEY",    "file": "/replace-path-to-your-mml.key" }
    ]
  }
]
```

The source must be matched by a component (`*.html` does it). Both names are tracked separately in
the manifest, and `verify` compares the rendered content. If a token isn't in the file, the tool
prints a note and leaves that part unchanged. Leave out `replacements` to only publish copies.
Never list key files in components. Keys embedded in HTML are public anyway, so restrict them by
domain.

## Commands

Every command takes `--config` to choose the site file. A bare file name (`--config ai.json`, or
just `--config ai`) is looked for in the current directory first, then next to `deploy.py`, so it
works from any folder. A path such as `--config ..\deploy_tool\ai.json` also works. If `--config`
is left out, `deploy.json` next to `deploy.py` is used. Folders inside the config (`local_root`)
are absolute, so the current directory doesn't matter for them.

```bat
python deploy.py status  --config ai.json --env test --component all
python deploy.py publish --config ai.json --env test --component website --dry-run
python deploy.py publish --config ai.json --env test --component website
python deploy.py publish --config ai.json --env product --component autointegrate --server server1
python deploy.py init    --config ai.json --env product --component all
python deploy.py verify  --config ai.json --env product --component website
python deploy.py prepare --config ai.json --env test
```

| Command | What it does |
|---|---|
| `publish` | Uploads files whose hash differs from the server manifest, on every server of the environment. `--force` uploads all selected files. |
| `status` | `publish --dry-run`. It still connects to read the manifests. |
| `init` | Hashes the existing remote files and records **exact matches only** in the manifest. Uploads nothing. Run it once per environment before the first publish. |
| `verify` | Ignores the manifest and compares the real remote file hashes with the local ones. |
| `prepare` | Checks the packages and generates the PixInsight `updates.xri` from its template (see below). |
| `check-deps` | Checks the current package and the dependency copies of signed packages (see Signed packages). |
| `new-package` | Creates the next signed package folder `pN` with copies of the installed dependencies. `--pi-version 1.9.6.1950` gives the first PixInsight version and build, otherwise it is asked. |

By default the output lists only files that will be uploaded (`publish`/`status`) or that are
missing or different (`init`/`verify`), followed by counts. Add `--verbose` (`-v`) to list every
file, including unchanged ones and each transfer step.

Remote hashes are computed with `sha256sum` on the server in one SSH command, which is fast. If
that isn't allowed, the tool falls back to reading the files over SFTP.

Local hashes are cached in `.deploy-hash-cache.json` in each `local_root`. A file is hashed again
only when its size or modification time changes, which keeps large image sites fast. The cache is
updated even on `--dry-run`/`status`, is never deployed (`.deploy-` prefix), and can be deleted at
any time. Use `--no-hash-cache` to rehash everything, for example if a tool edits files while
keeping their timestamps.

## PixInsight release workflow

1. Build the signed ZIP as before.
2. Run `prepare --env <env>`. It reads versions from `version_source`
   (`autointegrate_version`/`autointegrate_info`, configurable with `version_var`/`info_var`),
   computes the ZIP SHA-1 and renders the template.
   - A package whose ZIP SHA-1 equals the one in the current XRI keeps its `releaseDate`. Changed
     packages get the current local time (`yyyymmddhhmmss`, as before).
   - If the result is the same XML as the current XRI, the file is **left untouched**, so its
     PixInsight signature survives. The comparison ignores the whitespace and layout changes
     PixInsight makes when signing.
   - Otherwise the XRI is rewritten unsigned.
3. Sign `updates.xri` in PixInsight.
4. `publish --component autointegrate`. Publishing refuses an XRI that is unsigned or whose SHA-1s
   don't match the ZIPs (`--dry-run` only warns). ZIPs are always published before the XRI.

`--component v8` publishes the ZIP and the XRI together. If more packages are added to
`pixinsight.packages` later, the XRI is published with any one of them only when every other
package on the server already matches its local ZIP. The PixInsight signature itself is not
cryptographically verified.

In the example, test and debug share one local folder, so they use the same signed XRI.

## Signed packages

A signature made with PixInsight CodeSign covers the signed script and every file it includes,
except `<pjsr/...>` system includes. Up to `p1`, AutoIntegrate included ImageSolver and
AnnotateImage, so a PixInsight update that changed them made the signatures invalid. Each set of
these dependencies therefore gets its own package (`p1`, `p2`, ...), its own zip and its own
`<platform>` block in the template, with a PixInsight version range such as `1.9.6.1950:1.9.99`.
Old packages are frozen.

From `p2` (PixInsight 1.9.6.1723) AutoIntegrate includes only `<pjsr/...>` libraries, among them
`<pjsr/astrometry/ImageSolverEngine.js>`. `p2` has no dependencies, so PixInsight updates no longer
invalidate its signatures and need no new package. The section default `dependencies` is `[]`, and
`p1` keeps its own list so that its archived copies are still checked.

Package folder, laid out like a PixInsight installation so that `../ImageSolver` resolves while
signing:

```
autointegrate/p1/deps.txt                     PixInsight version, dependency versions and SHA-1s
autointegrate/p1/src/scripts/AutoIntegrate/   scripts and .xsgn signatures, zipped
autointegrate/p1/src/scripts/ImageSolver/     copy for signing only, not zipped, kept as archive
autointegrate/p1/src/scripts/AnnotateImage/   copy for signing only, not zipped, kept as archive
```

Config keys in `pixinsight`:

| Key | Meaning |
|---|---|
| `dependencies` | Dependency folders of new packages, e.g. `["ImageSolver", "AnnotateImage"]`, or `[]`. The key turns the checks on, also when the list is empty. |
| `dependencies_source` | Installed PixInsight scripts folder, e.g. `C:/Program Files/PixInsight/src/scripts` |
| `current_package` | File naming the current package, e.g. `autointegrate/current_package.txt`. Bat files read it too. |
| `package_dir` / `package_zip` | Name patterns for new packages: `autointegrate/{name}`, `autointegrate/autointegrate-{name}.zip` |
| `script_folder` | Script folder inside `src/scripts`, default `AutoIntegrate` |

Package keys:
- `dir`: the package folder, required for a signed package.
- `dependencies`: the package's own dependency folders, overrides the section default. `p1` has
  `["ImageSolver", "AnnotateImage"]`.
- `frozen: true`: the zip must stay identical to the one in the existing XRI.
- `unsigned: true`: an old package without signatures. It skips the dependency and signature
  checks.

The environment key `sign_scripts: true` marks the environment where scripts are signed (test).
The dependency copies are checked only there.

Checks, in `check-deps` and at the start of `prepare`:
- `current_package.txt` names a package in the config, and every other package is frozen.
- In a signing environment, each package's dependency copies match its `deps.txt`, and the
  installed dependencies still match the current package's `deps.txt`. If they don't, create a
  new package. A current package without dependencies skips the installed check.

`prepare` also checks the current package's zip:
- Every `.js` in the package folder is in the zip, with identical content.
- There are no stale scripts in the zip.
- Every `#feature-id` script has its `.xsgn` in the zip, newer than the newest script in the zip.

Frozen zips must be unchanged. Only `.js` and `.jsh` files are hashed in `deps.txt`. Other files in
the dependency folders are copied but not checked.

`new-package` does the following:
- Creates the next `pN` folder and copies the section default dependencies into it, if any.
- Writes `deps.txt` and `current_package.txt`.
- Prints the manual edits: the config entry, the platform block for the template, the range to
  close in the previous block, and the scripts to add to the CodeSign list.

Run it only in the signing environment. Release copies the signed zip, the package's
`src/scripts/AutoIntegrate` folder and `deps.txt` from test.

## Safety and limitations

- Each upload goes to a temporary name, is hash-checked on the server, then renamed into place. Any
  leftover temp files are removed on failure. The manifest is written last, and also after a
  partial failure, so it records whatever was published.
- Servers are deployed one after another. A deployment is not atomic across files or servers. Rerun
  to continue.
- Remote files are never deleted.
- Manifests describe the last deployment by this tool. Use `verify` to detect manual server edits,
  and `publish --force` or `init` to resync.
- Local files whose names start with `.deploy-` are never deployed.
