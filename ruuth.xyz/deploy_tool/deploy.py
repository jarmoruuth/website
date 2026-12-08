#!/usr/bin/env python3
"""Website/PixInsight repository deployment with explicit sites, environments and components.

One JSON file per site (deploy.json by default, others e.g. am.json). Shared server settings can live in a
separate file referenced with "include". Requires: pip install paramiko
"""
import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import sys
import tempfile
import uuid
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = 'deploy.json'
DEFAULT_STATE_DIR = 'deploy-state'  # Relative SFTP paths resolve to the SSH user's home directory.
HASH_BATCH = 200
XRI_END = re.compile(rb'</xri\s*>', re.IGNORECASE)
XRI_SIGNATURE = re.compile(rb'<Signature\b')


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def digest(path, algorithm='sha256'):
    h = hashlib.new(algorithm)
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


class HashCache:
    """Local SHA-256 cache in <local_root>/.deploy-hash-cache.json.

    A cached hash is reused while the file's size and modification time are unchanged, so
    only new or edited files are read. Files outside local_root (rendered transforms) are
    always hashed. Use --no-hash-cache to rehash everything.
    """
    FILE = '.deploy-hash-cache.json'

    def __init__(self, root, enabled=True):
        self.root = Path(root)
        self.path = self.root / self.FILE
        self.enabled = enabled
        self.dirty = False
        self.hits = self.misses = 0
        try:
            data = read_json(self.path, {}) if enabled else {}
            self.entries = data.get('files', {}) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            self.entries = {}

    def _key(self, path):
        try:
            return Path(path).resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return None

    def get(self, path):
        key = self._key(path)
        if key is None:
            return digest(path)
        st = os.stat(path)
        entry = self.entries.get(key)
        if self.enabled and entry and entry.get('size') == st.st_size and entry.get('mtime_ns') == st.st_mtime_ns:
            self.hits += 1
            return entry['sha256']
        self.misses += 1
        value = digest(path)
        self.entries[key] = {'size': st.st_size, 'mtime_ns': st.st_mtime_ns, 'sha256': value}
        self.dirty = True
        return value

    def save(self):
        if self.hits or self.misses:
            print(f'Local hashes: {self.misses} computed, {self.hits} from cache.')
        if not self.dirty:
            return
        # Drop entries for files that no longer exist.
        self.entries = {k: v for k, v in self.entries.items() if (self.root / k).is_file()}
        tmp = self.path.with_name(self.path.name + '.tmp')
        try:
            tmp.write_text(json.dumps({'files': self.entries}, indent=1, sort_keys=True) + '\n', encoding='utf-8')
            os.replace(tmp, self.path)
            self.dirty = False
        except OSError as e:
            print(f'WARNING: cannot save local hash cache {self.path}: {e}', file=sys.stderr)


def read_json(path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def relpath(value):
    p = PurePosixPath(value.replace('\\', '/'))
    if p.is_absolute() or not p.parts or any(part in ('..', '.') for part in p.parts):
        raise ValueError(f'Unsafe relative path: {value!r}')
    return p.as_posix()


def has_wildcard(pattern):
    return any(c in pattern for c in '*?[')


def is_local_state(rel):
    return any(part.startswith('.deploy-') for part in rel.split('/'))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def resolve_config_path(value):
    """--config accepts a path, or a bare file name (am or am.json) found in the current directory
    or next to deploy.py."""
    if value is None:
        return SCRIPT_DIR / DEFAULT_CONFIG
    p = Path(value).expanduser()
    if p.exists():
        return p
    if len(p.parts) == 1:  # Bare name: ai or ai.json next to deploy.py.
        candidate = SCRIPT_DIR / (value if p.suffix else value + '.json')
        if candidate.exists():
            return candidate
    return p


def load_config(value):
    path = resolve_config_path(value)
    config = read_json(path)
    if not isinstance(config, dict):
        raise ValueError(f'Cannot load configuration: {path}' + ('' if value else ' (use --config <site>)'))
    include = config.get('include')
    if include:
        inc_path = Path(include).expanduser()
        if not inc_path.is_absolute():
            inc_path = path.resolve().parent / inc_path
        base = read_json(inc_path)
        if not isinstance(base, dict):
            raise ValueError(f'Cannot load included configuration: {inc_path}')
        merged = dict(base)
        merged.update(config)
        config = merged
    config['_dir'] = path.resolve().parent
    config.setdefault('name', path.stem)
    return config


class Site:
    """One site configuration bound to one environment."""

    def __init__(self, config, env_name, hash_cache=True):
        envs = config.get('environments', {})
        if env_name not in envs:
            raise ValueError(f'Unknown environment {env_name!r}; choices: {", ".join(envs) or "(none)"}')
        self.config = config
        self.name = config['name']
        self.env_name = env_name
        self.env = envs[env_name]
        root = Path(self.env['local_root']).expanduser()
        if not root.is_absolute():
            root = config['_dir'] / root
        self.root = root.resolve()
        self.remote_root = self.env['remote_root'].rstrip('/') or '/'
        if not self.remote_root.startswith('/'):
            raise ValueError(f'remote_root must be absolute: {self.remote_root}')
        self.hashes = HashCache(self.root, enabled=hash_cache)
        self.tag = f'[{env_name}]'

    def target(self, server):
        return f'{self.env_name} ({server["host"]}:{self.remote_root})'

    def local_hashes(self, chosen):
        hashes = {rel: self.hashes.get(path) for rel, path in chosen.items()}
        self.hashes.save()
        return hashes

    @property
    def repo(self):
        return self.config.get('pixinsight')

    def servers(self, only=None):
        servers = self.config.get('servers')
        if servers is None and 'server' in self.config:
            servers = {'default': self.config['server']}
        if not servers:
            raise ValueError('No "servers" configured')
        names = self.env.get('servers', list(servers))
        for n in names:
            if n not in servers:
                raise ValueError(f'Environment {self.env_name} refers to unknown server {n!r}')
        if only:
            if only not in names:
                raise ValueError(f'Server {only!r} not used by environment {self.env_name}; choices: {", ".join(names)}')
            names = [only]
        return [(n, servers[n]) for n in names]

    def manifest_path(self, server):
        if self.env.get('manifest_path'):
            return self.env['manifest_path']
        state_dir = server.get('state_dir', DEFAULT_STATE_DIR).rstrip('/')
        return f'{state_dir}/{self.name}-{self.env_name}.json'

    def remote_file(self, rel):
        return self.remote_root.rstrip('/') + '/' + relpath(rel)

    def local_file(self, value):
        """Resolve a local helper file (e.g. API key): absolute, ~, or relative to local_root."""
        p = Path(value).expanduser()
        return p if p.is_absolute() else self.root / relpath(value)


def select_components(config, env, selection):
    components = config.get('components', {})
    allowed = env.get('components', list(components))
    for a in allowed:
        if a not in components:
            raise ValueError(f'Environment component list refers to unknown component {a!r}')
    if selection == 'all':
        return list(allowed)
    if selection not in components:
        raise ValueError(f'Unknown component {selection!r}; choices: all, {", ".join(allowed)}')
    if selection not in allowed:
        raise ValueError(f'Component {selection!r} is not enabled for this environment; choices: all, {", ".join(allowed)}')
    return [selection]


def canonical_names(config):
    """Exact (case-sensitive) remote spellings for every literal file name in the config.

    Windows matches names case-insensitively, the Linux server does not. A local
    AutoIntegrate-v8.zip must still be published as autointegrate-v8.zip when that is
    the name the config and the XRI use.
    """
    names = {}

    def add(value):
        if value and not has_wildcard(value):
            r = relpath(value)
            names[r.lower()] = r

    for spec in config.get('components', {}).values():
        for pattern in spec.get('files', []):
            add(pattern)
    repo = config.get('pixinsight')
    if repo:
        add(repo.get('xri'))
        add(repo.get('template'))
        for p in repo.get('packages', {}).values():
            add(p.get('zip'))
    for rule in config.get('transforms', []):
        add(rule.get('source'))
        for d in rule.get('destinations', []):
            add(d)
    return names


def component_paths(config, root, selected):
    """Return {remote-relative name: local Path} for the selected component names."""
    components = config['components']
    canon = canonical_names(config)
    found = {}
    for name in selected:
        spec = components[name]
        excludes = [relpath(x).lower() for x in spec.get('exclude', [])]
        count = 0
        for pattern in spec['files']:
            pattern = relpath(pattern)
            if has_wildcard(pattern):
                matches = [(f.relative_to(root).as_posix(), f) for f in root.glob(pattern) if f.is_file()]
            else:
                f = root / pattern
                matches = [(pattern, f)] if f.is_file() else []
                if not matches:
                    print(f'WARNING: {name}: file not found: {pattern}', file=sys.stderr)
            for rel, f in matches:
                rel = canon.get(rel.lower(), rel)
                if is_local_state(rel) or any(fnmatch.fnmatchcase(rel.lower(), x) for x in excludes):
                    continue
                disk = f.resolve().name if f.exists() else f.name
                if disk != PurePosixPath(rel).name and disk.lower() == PurePosixPath(rel).name.lower():
                    print(f'NOTE: local {disk} is published as {PurePosixPath(rel).name}')
                found[rel] = f
                count += 1
        if not count:
            print(f'WARNING: component {name} matched no files', file=sys.stderr)
    return found


# ---------------------------------------------------------------------------
# PixInsight XRI
# ---------------------------------------------------------------------------

def split_xri(raw):
    """Return (xml body up to </xri>, trailing bytes). PixInsight appends <Signature> after </xri>."""
    m = XRI_END.search(raw)
    if not m:
        raise ValueError('No closing </xri> found')
    return raw[:m.end()], raw[m.end():]


def xri_root(path):
    body, _ = split_xri(Path(path).read_bytes())
    try:
        return ET.fromstring(body)
    except ET.ParseError as e:
        raise ValueError(f'Invalid XRI XML {path}: {e}') from e


def xri_is_signed(path):
    return bool(XRI_SIGNATURE.search(Path(path).read_bytes()))


def xri_normalized(element):
    """Structure-only form: PixInsight reformats whitespace and attribute layout when signing."""
    text = lambda s: ' '.join((s or '').split())
    return (element.tag, tuple(sorted(element.attrib.items())), text(element.text), text(element.tail),
            tuple(xri_normalized(c) for c in element))


def get_xri_packages(path):
    packages = {}
    for platform in xri_root(path).findall('platform'):
        for package in platform.findall('package'):
            name = package.get('fileName')
            if not name:
                continue
            if name in packages:
                raise ValueError(f'Duplicate package filename in XRI: {name}')
            packages[name] = package
    return packages


def check_release(root, repo, strict=True):
    """Check ZIP SHA-1s against the XRI and that the XRI is signed. strict=False only warns."""
    problems = []
    xri_path = root / relpath(repo['xri'])
    if not xri_path.exists():
        problems.append(f'Missing release catalog: {xri_path}')
    else:
        entries = get_xri_packages(xri_path)
        for variant, package in repo['packages'].items():
            zip_rel = relpath(package['zip'])
            zip_path = root / zip_rel
            filename = PurePosixPath(zip_rel).name
            if not zip_path.is_file():
                problems.append(f'Missing signed ZIP for {variant}: {zip_path}')
            elif filename not in entries:
                problems.append(f'{filename} absent from {xri_path} (names are case-sensitive on the server)')
            else:
                expected = entries[filename].get('sha1', '').lower()
                actual = digest(zip_path, 'sha1')
                if expected != actual:
                    problems.append(f'XRI SHA-1 mismatch for {filename}: XRI {expected}, ZIP {actual}. Run prepare and sign again.')
                if not entries[filename].get('releaseDate'):
                    problems.append(f'Missing releaseDate for {filename}')
        if not xri_is_signed(xri_path):
            problems.append(f'{xri_path} is not signed. Sign it in PixInsight before publishing.')
    for p in problems:
        if strict:
            raise ValueError(p)
        print(f'WARNING: {p}', file=sys.stderr)
    if not problems:
        print(f'XRI verified: signed, {len(repo["packages"])} package checksum(s) match.')
        print('NOTE: the PixInsight signature itself is not cryptographically verified by this tool.')
    return not problems


def extract_version(path, spec=None):
    spec = spec or {}
    data = Path(path).read_text(encoding='utf-8')

    def assignment(name):
        match = re.search(r'\b' + re.escape(name) + r'\s*=\s*["\']([^"\']*)["\']', data)
        if not match:
            raise ValueError(f'Cannot find quoted {name} assignment in {path}')
        return match.group(1)

    version = assignment(spec.get('version_var', 'autointegrate_version'))
    info_var = spec.get('info_var', 'autointegrate_info')
    info = assignment(info_var) if info_var else ''
    # Keep everything from the version number on: "AutoIntegrate v1.88.3 test1" -> "v1.88.3 test1".
    m = re.search(r'(?<!\w)v\d', version)
    return (version[m.start():].strip() if m else version), info


def render_xri(root, repo, existing_entries, now=None):
    """Fill the template. A package whose ZIP SHA-1 is unchanged keeps its existing releaseDate."""
    out = (root / relpath(repo['template'])).read_text(encoding='utf-8')
    now = now or dt.datetime.now().strftime('%Y%m%d%H%M%S')
    for name, spec in repo['packages'].items():
        zip_rel = relpath(spec['zip'])
        zip_path = root / zip_rel
        source = root / relpath(spec['version_source'])
        if not zip_path.is_file():
            raise ValueError(f'Package {name}: ZIP not found: {zip_path}')
        if not source.is_file():
            raise ValueError(f'Package {name}: version source not found: {source}')
        sha1 = digest(zip_path, 'sha1')
        version, info = extract_version(source, spec)
        old = existing_entries.get(PurePosixPath(zip_rel).name)
        reuse = old is not None and old.get('sha1', '').lower() == sha1 and old.get('releaseDate')
        release_date = old.get('releaseDate') if reuse else now
        token = spec['placeholder']
        values = {'SHA1': sha1, 'RELEASE DATE': release_date, 'VERSION': version, 'INFO': info}
        for field, value in values.items():
            marker = f'XXX {field} {token} XXX'
            if marker not in out:
                if field in ('SHA1', 'RELEASE DATE'):
                    raise ValueError(f'Missing template placeholder {marker}')
                continue
            out = out.replace(marker, escape(value, {'"': '&quot;'}))
        print(f'  {name}: {version} - {info} / releaseDate {release_date}{" (unchanged ZIP)" if reuse else " (new)"} / SHA1 {sha1[:12]}...')
    if re.search(r'XXX [A-Z0-9 ]+ XXX', out):
        raise ValueError('Unresolved XXX placeholders remain in template')
    try:
        ET.fromstring(out.encode('utf-8'))
    except ET.ParseError as e:
        raise ValueError(f'Rendered XRI is not valid XML: {e}') from e
    return out


# ---------------------------------------------------------------------------
# Signed packages: dependency copies, script signatures, frozen packages
# ---------------------------------------------------------------------------
#
# A signed package has a folder ("dir") laid out like a PixInsight installation:
#   <dir>/deps.txt                      PixInsight version and SHA-1s of the dependency copies
#   <dir>/src/scripts/<script_folder>/  the package scripts and their .xsgn signatures (zipped)
#   <dir>/src/scripts/<dependency>/     copies of PixInsight scripts, used only for signing
# A signature covers every #included file except <pjsr/...> system includes, so it is valid only
# with the exact dependency versions it was made with.
#
# "dependencies" in the "pixinsight" section turns the checks on and lists the dependencies of new
# packages. A package can have its own "dependencies" list, which overrides it. A package with an
# empty list includes only <pjsr/...> libraries, so PixInsight updates never invalidate it.

DEPS_FILE = 'deps.txt'
DEPENDENCY_EXTENSIONS = ('.js', '.jsh')
FEATURE_ID = re.compile(rb'^[ \t]*#feature-id\b', re.MULTILINE)
DEFINE_VERSION = re.compile(r'^[ \t]*#define[ \t]+VERSION[ \t]+"([^"]*)"', re.MULTILINE)
PACKAGE_NAME = re.compile(r'p(\d+)', re.IGNORECASE)
PI_VERSION = re.compile(r'\d+\.\d+\.\d+\.\d+')


def script_folder(repo):
    return repo.get('script_folder', 'AutoIntegrate')


def package_root(root, name, spec):
    if not spec.get('dir'):
        raise ValueError(f'Package {name}: "dir" is required for a signed package (or set "unsigned": true)')
    return root / relpath(spec['dir'])


def signing_enabled(repo):
    """The "dependencies" key turns the checks on, also when it is an empty list."""
    return 'dependencies' in repo


def package_dependencies(repo, spec):
    """The package's own "dependencies", else the section default."""
    deps = spec.get('dependencies')
    return list(deps) if deps is not None else list(repo.get('dependencies') or [])


def signed_packages(repo):
    """Packages whose scripts are signed. Without "dependencies" in the config nothing is checked."""
    if not signing_enabled(repo):
        return []
    return [(name, spec) for name, spec in repo['packages'].items() if not spec.get('unsigned')]


def dependency_hashes(scripts_root, dependencies):
    """{'ImageSolver/ImageSolver.js': sha1} for the includable files of each dependency folder."""
    hashes = {}
    for dep in dependencies:
        folder = Path(scripts_root) / dep
        if not folder.is_dir():
            continue
        for f in sorted(folder.rglob('*')):
            if f.is_file() and f.suffix.lower() in DEPENDENCY_EXTENSIONS:
                hashes[f'{dep}/{f.relative_to(folder).as_posix()}'] = digest(f, 'sha1')
    return hashes


def dependency_version(scripts_root, dep):
    main = Path(scripts_root) / dep / f'{dep}.js'
    m = DEFINE_VERSION.search(main.read_text(encoding='utf-8', errors='replace')) if main.is_file() else None
    return m.group(1) if m else 'unknown'


def read_deps(path):
    """Return (metadata, hashes) from deps.txt: 'key=value' and 'sha1 <file>=<hex>' lines."""
    meta, hashes = {}, {}
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, value = line.partition('=')
        if not sep:
            raise ValueError(f'{path}: invalid line {line!r}')
        key, value = key.strip(), value.strip()
        if key.startswith('sha1 '):
            hashes[key[5:].strip()] = value.lower()
        else:
            meta[key] = value
    return meta, hashes


def write_deps(path, name, pi_version, scripts_root, dependencies):
    lines = [f'# AutoIntegrate package {name}, written by deploy.py new-package. Do not edit.',
             f'package={name}',
             f'pixinsight={pi_version}',
             f'created={dt.date.today().isoformat()}']
    lines += [f'{dep}={dependency_version(scripts_root, dep)}' for dep in dependencies]
    lines += [f'sha1 {rel}={h}' for rel, h in dependency_hashes(scripts_root, dependencies).items()]
    Path(path).write_text('\n'.join(lines) + '\n', encoding='utf-8')


def hash_differences(expected, actual):
    changed = sorted(k for k in expected if k in actual and expected[k] != actual[k])
    missing = sorted(k for k in expected if k not in actual)
    added = sorted(k for k in actual if k not in expected)
    parts = [f'{label}: {", ".join(names)}' for label, names in
             (('changed', changed), ('missing', missing), ('new', added)) if names]
    return '; '.join(parts)


def read_current_package(site):
    rel = site.repo.get('current_package')
    if not rel:
        return None
    path = site.root / relpath(rel)
    return path.read_text(encoding='utf-8').strip() if path.is_file() else None


def check_dependencies(site):
    """Check current_package.txt against the config, and in a signing environment the dependency
    copies of every package and the installed PixInsight scripts. Returns a list of problems."""
    repo = site.repo
    if not signing_enabled(repo):
        return []
    problems = []
    current = read_current_package(site)
    if current is None and repo.get('current_package') and signed_packages(repo):
        problems.append(f'Missing {site.root / relpath(repo["current_package"])}: it names the current package.')
    if current is not None:
        packages = repo['packages']
        if current not in packages:
            problems.append(f'Current package {current} is not in the config. Add it to "packages".')
        elif packages[current].get('frozen'):
            problems.append(f'Current package {current} is frozen.')
        others = [n for n, s in packages.items() if n != current and not s.get('frozen')]
        if others:
            problems.append(f'Only the current package {current} may be non-frozen. '
                            f'Add "frozen": true to: {", ".join(others)}')
    if not site.env.get('sign_scripts'):
        return problems  # Release copies signed files; it has no dependency copies.
    expected_current, current_deps = None, []
    for name, spec in signed_packages(repo):
        try:
            folder = package_root(site.root, name, spec)
        except ValueError as e:
            problems.append(str(e))
            continue
        deps_path = folder / DEPS_FILE
        if not deps_path.is_file():
            problems.append(f'Package {name}: missing {deps_path}')
            continue
        _, expected = read_deps(deps_path)
        deps = package_dependencies(repo, spec)
        if name == current:
            expected_current, current_deps = expected, deps
        diff = hash_differences(expected, dependency_hashes(folder / 'src/scripts', deps))
        if diff:
            problems.append(f'Package {name}: the dependency copies in {folder} differ from {DEPS_FILE} ({diff}). '
                            f'Restore them from backup, they are needed to sign this package.')
    if expected_current is not None and current_deps:
        source = Path(repo['dependencies_source']).expanduser()
        diff = hash_differences(expected_current, dependency_hashes(source, current_deps))
        if diff:
            problems.append(f'{"/".join(current_deps)} in {source} changed since package {current} was created ({diff}). '
                            f'Create a new package with new-package.')
    return problems


def check_signatures(root, repo, name, spec):
    """The zip must hold the package folder's current .js files and an .xsgn for every #feature-id
    script, made after the newest .js in the zip. Returns a list of problems."""
    folder = package_root(root, name, spec) / 'src/scripts' / script_folder(repo)
    zip_path = root / relpath(spec['zip'])
    if not folder.is_dir():
        return [f'Package {name}: script folder not found: {folder}']
    if not zip_path.is_file():
        return [f'Package {name}: ZIP not found: {zip_path}']
    scripts = sorted(f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == '.js')
    features = [f for f in scripts if FEATURE_ID.search(f.read_bytes())]
    if not features:
        return [f'Package {name}: no #feature-id scripts in {folder}']
    prefix = f'src/scripts/{script_folder(repo)}/'.lower()
    problems = []
    with zipfile.ZipFile(zip_path) as z:
        entries = {i.filename.replace('\\', '/').lower(): i for i in z.infolist() if not i.is_dir()}
        newest_js = None
        for f in scripts:
            info = entries.get(prefix + f.name.lower())
            if info is None:
                problems.append(f'{f.name} is missing from the zip')
                continue
            if z.read(info) != f.read_bytes():
                problems.append(f'{f.name} in the zip differs from {folder}')
            newest_js = max(newest_js or info.date_time, info.date_time)
        names = {prefix + f.name.lower() for f in scripts}
        stale = sorted(k[len(prefix):] for k in entries if k.startswith(prefix) and k.endswith('.js') and k not in names)
        if stale:
            problems.append(f'the zip has scripts that are no longer in {folder}: {", ".join(stale)}. Rebuild the zip.')
        for f in features:
            info = entries.get(prefix + f.stem.lower() + '.xsgn')
            if info is None:
                problems.append(f'{f.stem}.xsgn is missing from the zip')
            elif newest_js and info.date_time < newest_js:
                problems.append(f'{f.stem}.xsgn in the zip is older than the scripts in the zip')
    if problems:
        problems = [f'Package {name}: {p}' for p in problems]
        problems.append(f'Package {name}: sign the #feature-id scripts in {folder} with CodeSign, then rebuild the zip.')
    return problems


def check_frozen(root, repo, existing_entries, xri_path):
    problems = []
    for name, spec in repo['packages'].items():
        if not spec.get('frozen'):
            continue
        zip_path = root / relpath(spec['zip'])
        filename = PurePosixPath(relpath(spec['zip'])).name
        old = existing_entries.get(filename)
        if not zip_path.is_file():
            problems.append(f'Frozen package {name}: ZIP not found: {zip_path}')
        elif old is None:
            problems.append(f'Frozen package {name}: {filename} is not in {xri_path}')
        elif old.get('sha1', '').lower() != digest(zip_path, 'sha1'):
            problems.append(f'Frozen package {name}: {filename} has changed since {xri_path} was made. '
                            f'A frozen zip must not be rebuilt: restore it, or remove "frozen" to release it.')
    return problems


def raise_problems(problems):
    if problems:
        raise ValueError('\n  '.join(['Package checks failed:'] + problems))


def check_deps_command(site):
    if not site.repo:
        raise ValueError(f'Configuration {site.name} has no "pixinsight" section')
    if not signing_enabled(site.repo):
        raise ValueError('No "dependencies" in the "pixinsight" section')
    raise_problems(check_dependencies(site))
    current = read_current_package(site)
    print('Dependencies OK' + (f', current package {current}.' if current else '.'))
    if not site.env.get('sign_scripts'):
        print('NOTE: not a signing environment ("sign_scripts"), dependency copies were not checked.')


def platform_range(template_path, zip_name):
    """version="a:b" of the template <platform> that holds zip_name, or None."""
    try:
        root = ET.fromstring(Path(template_path).read_bytes())
    except (OSError, ET.ParseError):
        return None
    for platform in root.findall('platform'):
        if any(p.get('fileName') == zip_name for p in platform.findall('package')):
            return platform.get('version')
    return None


def previous_build(version):
    parts = version.split('.')
    if len(parts) == 4 and parts[3].isdigit() and int(parts[3]) > 0:
        return '.'.join(parts[:3] + [str(int(parts[3]) - 1)])
    return f'<last build before {version}>'


def new_package(site, pi_version=None):
    """Create the next package folder pN with copies of the installed dependencies, write deps.txt
    and current_package.txt, and print the manual steps."""
    repo = site.repo
    if not repo:
        raise ValueError(f'Configuration {site.name} has no "pixinsight" section')
    if not site.env.get('sign_scripts'):
        raise ValueError(f'Environment {site.env_name} does not sign scripts ("sign_scripts": true). '
                         f'Create packages in the signing environment.')
    for key in ('dependencies', 'dependencies_source', 'package_dir', 'package_zip', 'current_package'):
        if key not in repo or (key != 'dependencies' and not repo[key]):
            raise ValueError(f'"{key}" is missing from the "pixinsight" section')
    deps = list(repo['dependencies'])
    source = Path(repo['dependencies_source']).expanduser()
    for dep in deps:
        if not (source / dep).is_dir():
            raise ValueError(f'Dependency folder not found: {source / dep}')

    packages = repo['packages']
    # The next number after the existing package folders. A config entry may already be there for
    # it, added before the folder was created.
    parent = (site.root / relpath(repo['package_dir'].format(name='p0'))).parent
    numbers = [int(m.group(1)) for d in parent.iterdir()
               if d.is_dir() and (m := PACKAGE_NAME.fullmatch(d.name))] if parent.is_dir() else []
    name = f'p{max(numbers, default=0) + 1}'

    current_path = site.root / relpath(repo['current_package'])
    previous = current_path.read_text(encoding='utf-8').strip() if current_path.is_file() else None
    if previous is None or previous == name:
        open_packages = [n for n, s in packages.items() if not s.get('frozen') and n != name]
        previous = open_packages[0] if len(open_packages) == 1 else None
    dir_rel = relpath(repo['package_dir'].format(name=name))
    zip_rel = relpath(repo['package_zip'].format(name=name))
    folder = site.root / dir_rel
    if folder.exists():
        raise ValueError(f'{folder} already exists')

    if pi_version is None:
        pi_version = input('PixInsight version and build of the first release this package supports '
                           '(e.g. 1.9.6.1950): ').strip()
    if not PI_VERSION.fullmatch(pi_version or ''):
        raise ValueError(f'PixInsight version must be like 1.9.6.1950, got {pi_version!r}')

    scripts_root = folder / 'src/scripts'
    for dep in deps:
        shutil.copytree(source / dep, scripts_root / dep)
    (scripts_root / script_folder(repo)).mkdir(parents=True)
    write_deps(folder / DEPS_FILE, name, pi_version, scripts_root, deps)
    print(f'Created {folder}')
    for dep in deps:
        print(f'  {dep} {dependency_version(scripts_root, dep)} copied from {source / dep}')
    if not deps:
        print('  No dependencies: the scripts include only <pjsr/...> libraries.')

    # Printed help for the manual steps.
    prev_spec = packages.get(previous, {}) if previous else {}
    entry = {'placeholder': name.upper(), 'zip': zip_rel, 'dir': dir_rel}
    version_file = PurePosixPath(prev_spec.get('version_source', 'AutoIntegrateGlobal.js')).name
    entry['version_source'] = f'{dir_rel}/src/scripts/{script_folder(repo)}/{version_file}'
    for key in ('version_var', 'info_var'):
        if key in prev_spec:
            entry[key] = prev_spec[key]
    step = 1
    if name in packages:
        print(f'\nPackage {name} is already in the config.')
    else:
        print(f'\n{step}. In the config, add to "packages":\n  "{name}": ' + json.dumps(entry, indent=4).replace('\n', '\n  '))
        step += 1
    template = site.root / relpath(repo['template'])
    upper = '1.9.99'
    in_template = platform_range(template, PurePosixPath(zip_rel).name)
    if previous and not prev_spec.get('frozen'):
        print(f'\n{step}. Add "frozen": true to package {previous}.')
        step += 1
    if in_template:
        print(f'Package {name} is already in {template}, version="{in_template}".')
    elif previous:
        prev_range = platform_range(template, PurePosixPath(relpath(prev_spec['zip'])).name) if prev_spec else None
        if prev_range and ':' in prev_range:
            lower, upper = prev_range.split(':', 1)
            print(f'\n{step}. In {template}, close the range of {previous}:\n'
                  f'   version="{lower}:{previous_build(pi_version)}"')
            step += 1
    token = name.upper()
    if not in_template:
        print(f'\n{step}. In {template}, add a platform block for {name} (copy <remove> and <description> from the previous block):\n'
              f'   <platform os="all" arch="noarch" version="{pi_version}:{upper}">\n'
              f'      <package fileName="{PurePosixPath(zip_rel).name}"\n'
              f'               sha1="XXX SHA1 {token} XXX"\n'
              f'               type="script"\n'
              f'               releaseDate="XXX RELEASE DATE {token} XXX">\n'
              f'         <title>\n'
              f'            AutoIntegrate XXX VERSION {token} XXX - XXX INFO {token} XXX\n'
              f'         </title>\n'
              f'         ...\n'
              f'      </package>\n'
              f'   </platform>')
        step += 1
    elif not in_template.startswith(pi_version + ':'):
        print(f'NOTE: the template range of {name} does not start at {pi_version}.')
    features = []  # Script names from the previous package, else from any package with scripts.
    for spec in [prev_spec] + list(packages.values()):
        scripts = (site.root / relpath(spec['version_source'])).parent if spec.get('version_source') else None
        if scripts and scripts.is_dir():
            features = sorted(f.name for f in scripts.iterdir()
                              if f.is_file() and f.suffix.lower() == '.js' and FEATURE_ID.search(f.read_bytes()))
        if features:
            break
    script_dir = scripts_root / script_folder(repo)
    print(f'\n{step}. In PixInsight CodeSign, add these scripts to the list:')
    for f in features or ['<every #feature-id script>']:
        print(f'   {script_dir / f}')
    current_path.parent.mkdir(parents=True, exist_ok=True)
    current_path.write_text(name + '\n', encoding='utf-8')
    print(f'\nCurrent package is now {name} ({current_path}). Copy the scripts into {script_dir} '
          f'before signing. check-deps fails until the config is updated.')
    return name


def prepare(site, dry_run):
    repo = site.repo
    if not repo:
        raise ValueError(f'Configuration {site.name} has no "pixinsight" section')
    target = site.root / relpath(repo['xri'])
    existing, current = {}, None
    if target.exists():
        try:
            existing = get_xri_packages(target)
            current = xri_normalized(xri_root(target))
        except ValueError as e:
            print(f'WARNING: existing XRI unreadable, it will be regenerated: {e}', file=sys.stderr)
    problems = check_dependencies(site)
    for name, spec in signed_packages(repo):
        if not spec.get('frozen'):
            try:
                problems += check_signatures(site.root, repo, name, spec)
            except ValueError as e:
                problems.append(str(e))
    problems += check_frozen(site.root, repo, existing, target)
    raise_problems(problems)
    out = render_xri(site.root, repo, existing)
    if current is not None and current == xri_normalized(ET.fromstring(out.encode('utf-8'))):
        signed = xri_is_signed(target)
        print(f'UNCHANGED: {target}' + ('' if signed else '  (NOT SIGNED yet: sign it in PixInsight)'))
        return False
    print(f'{"WOULD WRITE" if dry_run else "WRITE"}: {target}')
    if dry_run:
        return True
    tmp = target.with_name(target.name + '.deploy-tmp')
    tmp.write_bytes(out.encode('utf-8'))
    os.replace(tmp, target)
    print('Prepare complete. Sign updates.xri in PixInsight before publishing.')
    return True


# ---------------------------------------------------------------------------
# Transforms
# ---------------------------------------------------------------------------

def apply_transforms(site, selected, staging_root):
    """Render configured text assets into staging_root without modifying their sources."""
    for rule in site.config.get('transforms', []):
        original = relpath(rule['source'])
        if original not in selected:
            continue
        content = selected[original].read_text(encoding='utf-8')
        for replacement in rule.get('replacements', []):
            token = replacement['find']
            if token not in content:
                print(f'NOTE: {original}: token {token!r} not present')
                continue
            if 'file' in replacement:
                key_path = site.local_file(replacement['file'])
                if not key_path.is_file():
                    raise ValueError(f'Key file for {original} not found: {key_path}')
                value = key_path.read_text(encoding='utf-8').strip()
            elif 'env' in replacement:
                value = os.environ.get(replacement['env'])
                if not value:
                    raise ValueError(f'Missing environment variable {replacement["env"]} needed for {original}')
            else:
                raise ValueError(f'Transform for {original} must specify file or env')
            content = content.replace(token, value)
        for target in rule.get('destinations', [original]):
            dest = relpath(target)
            path = Path(staging_root) / dest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode('utf-8'))
            selected[dest] = path
    return selected


def collect(site, component, staging_root):
    chosen = component_paths(site.config, site.root, select_components(site.config, site.env, component))
    if not chosen:
        raise ValueError('No matching files')
    return apply_transforms(site, chosen, staging_root)


# ---------------------------------------------------------------------------
# SSH / SFTP
# ---------------------------------------------------------------------------

def connect(server):
    try:
        import paramiko
    except ImportError as ex:
        raise RuntimeError('Paramiko not installed. Run: python -m pip install -r requirements.txt') from ex
    kwargs = dict(hostname=server['host'], username=server['user'], port=server.get('port', 22),
                  timeout=20, auth_timeout=20, look_for_keys=True, allow_agent=True)
    if server.get('ssh_key'):
        key = Path(server['ssh_key']).expanduser()
        if not key.is_file():
            raise ValueError(f'SSH key not found: {key}')
        kwargs['key_filename'] = str(key)
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    if server.get('known_hosts'):
        client.load_host_keys(str(Path(server['known_hosts']).expanduser()))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(**kwargs)
    return client


def remote_exists(sftp, path):
    try:
        sftp.stat(path)
        return True
    except FileNotFoundError:
        return False


def remote_mkdirs(sftp, target):
    if target in ('', '.'):
        return
    current = ''
    for part in PurePosixPath(target).parts:
        if part == '/':
            current = '/'
            continue
        current = (current.rstrip('/') + '/' + part) if current else part
        if not remote_exists(sftp, current):
            sftp.mkdir(current)


def remote_sha256(sftp, path):
    """Read the real remote bytes over SFTP; None only for a missing file."""
    try:
        stream = sftp.open(path, 'rb')
    except FileNotFoundError:
        return None
    h = hashlib.sha256()
    with stream:
        stream.prefetch()
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def remote_hashes(client, sftp, paths):
    """{absolute remote path: sha256 or None}. Hashes on the server with sha256sum; SFTP fallback."""
    paths = list(paths)
    result = {}
    simple = [p for p in paths if '\\' not in p and '\n' not in p]
    try:
        for i in range(0, len(simple), HASH_BATCH):
            batch = simple[i:i + HASH_BATCH]
            _, stdout, stderr = client.exec_command('sha256sum -- ' + ' '.join(shlex.quote(p) for p in batch), timeout=600)
            out = stdout.read().decode('utf-8', 'replace')
            stderr.read()
            status = stdout.channel.recv_exit_status()
            if status not in (0, 1):
                raise RuntimeError(f'sha256sum exit status {status}')
            got = {}
            for line in out.splitlines():
                h, sep, name = line.partition('  ')
                if sep and len(h) == 64:
                    got[name] = h
            for p in batch:
                result[p] = got.get(p)  # Missing or unreadable -> None.
    except Exception as e:  # Exec not permitted, no coreutils, ...
        print(f'NOTE: server-side sha256sum unavailable ({e}); reading files over SFTP instead.')
        result = {}
    for p in paths:
        if p not in result:
            result[p] = remote_sha256(sftp, p)
    return result


def load_manifest(sftp, path):
    try:
        with sftp.open(path, 'rb') as f:
            data = json.loads(f.read().decode('utf-8'))
    except FileNotFoundError:
        return {}, False
    return dict(data.get('files', {})), True


def write_manifest(sftp, path, files, site):
    remote_mkdirs(sftp, str(PurePosixPath(path).parent))
    tmp = path + '.deploy-' + uuid.uuid4().hex + '.tmp'
    payload = {'site': site.name, 'environment': site.env_name, 'remote_root': site.remote_root,
               'updated': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'files': files}
    try:
        with sftp.open(tmp, 'wb') as f:
            f.write((json.dumps(payload, indent=2, sort_keys=True) + '\n').encode('utf-8'))
        sftp.posix_rename(tmp, path)
    finally:
        if remote_exists(sftp, tmp):
            sftp.remove(tmp)


def for_each_server(site, args, action):
    failures = 0
    for name, server in site.servers(args.server):
        print(f'\n=== Server {name}: {server["user"]}@{server["host"]}  manifest {site.manifest_path(server)}')
        client = connect(server)
        try:
            sftp = client.open_sftp()
            try:
                failures += action(client, sftp, server) or 0
            finally:
                sftp.close()
        finally:
            client.close()
    return failures


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def deploy(args, site):
    with tempfile.TemporaryDirectory(prefix='website-deploy-') as staging:
        chosen = collect(site, args.component, staging)
        repo = site.repo
        xri_rel = relpath(repo['xri']) if repo else None
        all_zips = {relpath(p['zip']) for p in repo['packages'].values()} if repo else set()
        if repo and set(chosen) & all_zips:
            # The XRI describes the shared package catalog and always follows any ZIP publication.
            chosen[xri_rel] = site.root / xri_rel
        if repo and xri_rel in chosen:
            check_release(site.root, repo, strict=not args.dry_run)
        local_hashes = site.local_hashes(chosen)

        def publish(client, sftp, server):
            mpath = site.manifest_path(server)
            manifest, exists = load_manifest(sftp, mpath)
            if not exists:
                print(f'WARNING: no manifest on this server yet; every file counts as changed. '
                      f'Run "init" first to avoid re-uploading identical files.')
            changes = [rel for rel in chosen if args.force or manifest.get(rel) != local_hashes[rel]]
            for rel in sorted(chosen):
                if rel in changes:
                    print(f'UPLOAD  {site.tag} {rel}')
                elif args.verbose:
                    print(f'SAME    {site.tag} {rel}')
            print(f'{len(changes)} file(s) to upload to {site.target(server)}, {len(chosen) - len(changes)} unchanged.')
            # A shared XRI must never announce a package version that is not on the server.
            if repo and xri_rel in changes:
                for zip_rel in sorted(all_zips):
                    if zip_rel not in changes and manifest.get(zip_rel) != site.hashes.get(site.root / zip_rel):
                        raise ValueError(f'Cannot publish XRI: {zip_rel} differs from deployed state. '
                                         f'Publish the whole autointegrate component.')
            if args.dry_run or not changes:
                return 0
            ordered = sorted(changes, key=lambda f: (f == xri_rel, f))  # XRI last.
            pending = []  # (rel, tmp, final) uploaded but not yet published
            published = False
            try:
                for rel in ordered:
                    final = site.remote_file(rel)
                    remote_mkdirs(sftp, str(PurePosixPath(final).parent))
                    tmp = final + '.deploy-' + uuid.uuid4().hex + '.tmp'
                    if args.verbose:
                        print(f'TRANSFER {site.tag} {rel}')
                    pending.append((rel, tmp, final))
                    sftp.put(str(chosen[rel]), tmp, confirm=True)
                hashes = remote_hashes(client, sftp, [tmp for _, tmp, _ in pending])
                for rel, tmp, _ in pending:
                    if hashes.get(tmp) != local_hashes[rel]:
                        raise ValueError(f'Uploaded file hash mismatch: {rel}')
                print(f'Transferred and verified {len(pending)} file(s); publishing.')
                while pending:
                    rel, tmp, final = pending[0]
                    if args.verbose:
                        print(f'PUBLISH  {site.tag} {rel}')
                    sftp.posix_rename(tmp, final)
                    pending.pop(0)
                    manifest[rel] = local_hashes[rel]
                    published = True
            finally:
                for _, tmp, _ in pending:
                    try:
                        sftp.remove(tmp)
                    except OSError:
                        pass
                if published:
                    # Record whatever was published, even after a partial failure.
                    write_manifest(sftp, mpath, manifest, site)
            print(f'Deployment to {site.target(server)} completed successfully.')
            return 0

        for_each_server(site, args, publish)


def classify_initial_files(chosen, remote_hashes_by_rel, local_hashes=None, verbose=False, tag=''):
    """Return matching hashes only; never trust stale manifest values."""
    matches = {}
    for rel, path in sorted(chosen.items()):
        local_hash = local_hashes[rel] if local_hashes else digest(path)
        actual = remote_hashes_by_rel.get(rel)
        state = 'MISSING' if actual is None else ('SAME' if actual == local_hash else 'DIFF')
        if state != 'SAME' or verbose:
            print(f'{state:<7} {tag + " " if tag else ""}{rel}')
        if state == 'SAME':
            matches[rel] = local_hash
    print(f'{len(matches)} matching file(s); {len(chosen) - len(matches)} missing/different.')
    return matches


def init_manifest(args, site):
    """Seed deployment state from existing identical remote files, without uploading."""
    with tempfile.TemporaryDirectory(prefix='website-deploy-') as staging:
        chosen = collect(site, args.component, staging)
        local_hashes = site.local_hashes(chosen)

        def init(client, sftp, server):
            mpath = site.manifest_path(server)
            existing, _ = load_manifest(sftp, mpath)
            by_path = remote_hashes(client, sftp, [site.remote_file(rel) for rel in chosen])
            matches = classify_initial_files(chosen, {rel: by_path[site.remote_file(rel)] for rel in chosen},
                                             local_hashes, args.verbose, site.tag)
            for rel in chosen:  # Drop stale entries for scanned files; keep other components.
                existing.pop(rel, None)
            existing.update(matches)
            if args.dry_run:
                print('DRY RUN: no manifest changes and no uploads.')
                return 0
            write_manifest(sftp, mpath, existing, site)
            print(f'Initialized manifest {mpath} for {site.target(server)} ({len(matches)} matching file(s)). '
                  f'No website files were changed.')
            return 0

        for_each_server(site, args, init)


def verify(args, site):
    with tempfile.TemporaryDirectory(prefix='website-deploy-') as staging:
        chosen = collect(site, args.component, staging)
        local_hashes = site.local_hashes(chosen)

        def check(client, sftp, server):
            by_path = remote_hashes(client, sftp, [site.remote_file(rel) for rel in chosen])
            failures = 0
            for rel in sorted(chosen):
                actual = by_path[site.remote_file(rel)]
                if actual is None:
                    print(f'MISSING {site.tag} {rel}')
                    failures += 1
                elif actual != local_hashes[rel]:
                    print(f'DIFF    {site.tag} {rel}')
                    failures += 1
                elif args.verbose:
                    print(f'OK      {site.tag} {rel}')
            print(f'{failures} of {len(chosen)} file(s) missing or different on {site.target(server)}.' if failures
                  else f'All {len(chosen)} selected files match on {site.target(server)}.')
            return failures

        failures = for_each_server(site, args, check)
    if failures:
        raise ValueError(f'{failures} remote file(s) missing or different')


def main(argv=None):
    p = argparse.ArgumentParser(description='Deploy website and PixInsight repository files over SSH/SFTP')
    p.add_argument('command', choices=['prepare', 'publish', 'status', 'verify', 'init', 'check-deps', 'new-package'])
    p.add_argument('--config', default=None, help=f'Site config: path, or name next to deploy.py (am -> am.json). Default {DEFAULT_CONFIG}')
    p.add_argument('--env', required=True, help='Environment from the config, e.g. product, test, debug')
    p.add_argument('--component', default=None, help='Component from the config, or all (not needed for prepare)')
    p.add_argument('--server', default=None, help='Limit to one configured server')
    p.add_argument('--dry-run', action='store_true', help='Preview only; no file changes')
    p.add_argument('--force', action='store_true', help='publish: upload selected files even if the manifest says unchanged')
    p.add_argument('-v', '--verbose', action='store_true', help='List every file, including unchanged/matching ones')
    p.add_argument('--no-hash-cache', action='store_true', help='Rehash all local files instead of using the local hash cache')
    p.add_argument('--pi-version', default=None, help='new-package: first PixInsight version and build, e.g. 1.9.6.1950 (asked if omitted)')
    args = p.parse_args(argv)
    try:
        site = Site(load_config(args.config), args.env, hash_cache=not args.no_hash_cache)
        if not site.root.is_dir():
            raise ValueError(f'Local directory not found: {site.root}')
        if args.command not in ('prepare', 'check-deps', 'new-package') and not args.component:
            raise ValueError(f'--component is required for {args.command}')
        print(f'Site: {site.name}\nEnvironment: {site.env_name}\nLocal: {site.root}\nRemote: {site.remote_root}'
              + (f'\nComponent: {args.component}' if args.component else ''))
        if args.command == 'prepare':
            prepare(site, args.dry_run)
        elif args.command == 'check-deps':
            check_deps_command(site)
        elif args.command == 'new-package':
            new_package(site, args.pi_version)
        elif args.command in ('publish', 'status'):
            args.dry_run = args.dry_run or args.command == 'status'
            deploy(args, site)
        elif args.command == 'init':
            init_manifest(args, site)
        else:
            verify(args, site)
        return 0
    except KeyboardInterrupt:
        print('Interrupted.', file=sys.stderr)
        return 130
    except (ValueError, RuntimeError, OSError, KeyError) as e:
        print(f'ERROR: {e}', file=sys.stderr)
        return 1
    except Exception as e:  # SSH/authentication errors from paramiko etc.
        print(f'ERROR: {type(e).__name__}: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
