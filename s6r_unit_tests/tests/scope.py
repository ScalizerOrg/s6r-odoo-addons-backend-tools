# Copyright 2026 Scalizer (<https://www.scalizer.fr>)
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).
"""Restrict the unit tests to the modules impacted by the current branch.

The impacted modules are computed from ``git diff <base>...HEAD`` on the
project repository, then injected into ``config['test_tags']``. Odoo reads
this option each time it builds a test suite (``odoo.tests.loader.make_suite``),
so every test suite built after this module is imported is filtered natively,
before any ``setUpClass`` is executed.

Scope of a branch:

* the modules whose files changed (submodule bumps included);
* the repository modules depending on them, recursively (reverse dependencies);
* the ``depends`` of the changed modules that the diff actually overrides,
  except ``IGNORED_DEPENDS``: the modules of the views and templates inherited
  by the changed XML records, of the XML ids referenced by the changed lines,
  of the ``odoo.addons`` / ``@module`` imports, and the direct ``depends``
  defining or extending the models of the changed Python files. Translations,
  documentation, styles and a manifest without new ``depends`` override
  nothing. A file that cannot be analysed (unknown type, deleted, unparsable)
  falls back on all the direct ``depends``. Only their ``post_install`` tests
  run: their ``at_install`` tests run right after their own installation,
  before the modules depending on them are loaded, so they cannot catch a
  regression caused by an overriding module.

A module whose changes are limited to its ``tests/`` directory does not
propagate to its reverse dependencies nor to its ``depends``.

Activation (environment variables):

* ``S6R_UT_SCOPE``: ``1`` forces the targeted mode, ``0`` disables it.
  When unset, it is enabled on Odoo.sh development builds only
  (``ODOO_STAGE=dev``).
* ``S6R_UT_BASE_REF``: git reference to diff against. When unset, it is
  detected among the local and remote branches whose name matches
  ``BASE_BRANCH_RE`` (``staging``, ``Staging``, ``staging-migration-19``,
  ``16.0_staging``, ``main``...): the closest one to ``HEAD`` is used, i.e. the
  one ``HEAD`` is the fewest commits ahead of, then behind. Branches into
  which ``HEAD`` was already merged are ignored.
* ``S6R_UT_REPO``: path of the project repository. When unset, it is the git
  superproject of this module (or its own repository).
* ``S6R_UT_SCOPE_DEPENDS``: ``0`` to skip the ``depends`` of the changed
  modules, ``direct`` to test all their direct ``depends``, ``indirect`` to
  add their indirect ``depends`` too (read from the manifests of the Odoo
  addons paths: on Grant Alexander they cost 17 more minutes for a few percent
  of the known regressions, which the full suite catches anyway). By default,
  only the ``depends`` overridden by the diff are tested.

The full suite is run whenever the scope cannot be computed reliably (no git,
unknown base reference, changes in ``FULL_SUITE_FILES``), or when the last
commit message contains ``FULL_SUITE_MARKER``.
"""

import ast
import logging
import os
import re
import subprocess

_logger = logging.getLogger(__name__)

# Name of the branches a development branch can be created from, without the
# remote prefix. Matched case-insensitively.
BASE_BRANCH_RE = re.compile(r"^(\d+\.\d+[_-])?(staging|main|master)([_-].*)?$", re.IGNORECASE)
FULL_SUITE_MARKER = "[full-tests]"
FULL_SUITE_FILES = {"requirements.txt"}
SUBMODULE_MODE = "160000"
# Fallback scope when no module changed: keep a minimal sanity run.
EMPTY_SCOPE = {"s6r_unit_tests"}
# Framework modules nearly every module depends on, directly or not: testing
# them for each branch would cancel the benefit of the targeted mode, and their
# heavy post_install suites (HTTP cases, tours, JS) rarely relate to a custom
# module. They are still tested when they are themselves changed, and their
# regressions are caught by the full suite (staging, daily testing branch).
IGNORED_DEPENDS = {
    # core
    "base",
    "base_import",
    "base_setup",
    "bus",
    "http_routing",
    "web",
    # web client, editor and UI frameworks
    "html_editor",
    "web_cohort",
    "web_editor",
    "web_enterprise",
    "web_gantt",
    "web_map",
    "web_mobile",
    "web_studio",
    "web_tour",
    "web_unsplash",
    # communication and portal
    "auth_signup",
    "auth_totp",
    "digest",
    "iap",
    "mail",
    "mail_bot",
    "mail_enterprise",
    "onboarding",
    "partner_autocomplete",
    "phone_validation",
    "portal",
    "sms",
    "snailmail",
    "utm",
}


# Files overriding nothing in the depends: translations, documentation, images
# and styles.
NEUTRAL_FILE_RE = re.compile(
    r"(^|/)(i18n|i18n_extra|readme|static/description)/"
    r"|(^|/)README[^/]*$"
    r"|\.(po|pot|md|rst|png|jpe?g|gif|svg|ico|webp|css|scss|less)$",
    re.IGNORECASE,
)
# XML attributes holding the XML id of a record or a template of another module
XML_REF_ATTRS = ("ref", "inherit_id", "t-call", "t-inherit", "t-extend")
# XML ids referenced in expressions: %(module.xml_id)d, ref('module.xml_id')
XML_ID_EXPR_RE = re.compile(r"(?:%\(|ref\(\s*['\"])([a-z0-9_]+)\.")
# JavaScript imports of another module: @module/...
JS_IMPORT_RE = re.compile(r"""["'`]@([a-z0-9_]+)/""")
# XML ids in a CSV line: module.xml_id
CSV_XML_ID_RE = re.compile(r"\b([a-z][a-z0-9_]*)\.[a-z0-9_]+")
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


class ScopeUnavailable(Exception):
    """Raised when the targeted scope cannot be computed reliably."""


def _git(repo, *args, strip=True):
    """Run a git command in ``repo`` and return its output.

    :param str repo: path of the git working tree
    :param args: git arguments
    :param bool strip: strip the leading and trailing whitespaces
    :return: command output
    :rtype: str
    :raises ScopeUnavailable: if git fails
    """
    try:
        output = subprocess.check_output(["git", "-C", repo, *args], text=True, stderr=subprocess.DEVNULL, timeout=60)
        return output.strip() if strip else output
    except (OSError, subprocess.SubprocessError) as error:
        raise ScopeUnavailable(f"git {' '.join(args)} failed in {repo}: {error}") from error


def find_repo_root(start):
    """Return the project repository containing ``start``.

    When ``start`` lives in a git submodule, the superproject is returned.

    :param str start: path inside the repository
    :return: absolute path of the repository root
    :rtype: str
    """
    superproject = _git(start, "rev-parse", "--show-superproject-working-tree")
    return superproject or _git(start, "rev-parse", "--show-toplevel")


def verify_ref(repo, ref):
    """Check that ``ref`` is a commit of ``repo``.

    :param str repo: path of the git working tree
    :param str ref: git reference
    :return: ``ref``
    :rtype: str
    :raises ScopeUnavailable: if the reference does not exist
    """
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    except ScopeUnavailable as error:
        raise ScopeUnavailable(f"the base reference {ref} does not exist in {repo}") from error
    return ref


def base_branch_candidates(repo):
    """Return the local and remote branches that may be the base of ``HEAD``.

    :param str repo: path of the git working tree
    :return: short reference names (``staging``, ``origin/staging``...)
    :rtype: list[str]
    """
    refs = _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads", "refs/remotes")
    candidates = []
    for ref in refs.splitlines():
        name = ref.split("/", 1)[1] if ref.startswith(("origin/", "upstream/")) else ref
        if name != "HEAD" and BASE_BRANCH_RE.match(name):
            candidates.append(ref)
    return candidates


def detect_base_ref(repo, candidates=None):
    """Return the base branch ``HEAD`` was most likely created from.

    For each candidate, count the commits ``HEAD`` is ahead and behind. The
    candidate with the fewest commits ahead, then behind, wins. A candidate
    pointing exactly to ``HEAD`` (new branch without own commit) is returned
    immediately. Candidates already containing ``HEAD`` with additional
    commits (branch already merged into them) are ignored.

    :param str repo: path of the git working tree
    :param list[str] candidates: references to rank, :func:`base_branch_candidates` by default
    :return: the selected reference
    :rtype: str
    :raises ScopeUnavailable: if no candidate is found
    """
    if candidates is None:
        candidates = base_branch_candidates(repo)
    ranked = []
    for ref in candidates:
        try:
            behind, ahead = map(int, _git(repo, "rev-list", "--left-right", "--count", f"{ref}...HEAD").split())
        except (ScopeUnavailable, ValueError):
            continue
        if not ahead and not behind:
            # HEAD is the base branch itself: new branch without own commit
            _logger.info("UT scope: HEAD is at %s, no own commit", ref)
            return ref
        if ahead:
            ranked.append((ahead, behind, ref))
    if not ranked:
        raise ScopeUnavailable(f"no base branch found among {candidates} in {repo}")
    ranked.sort()
    _logger.info(
        "UT scope: base branch candidates (ahead, behind): %s",
        ", ".join(f"{ref} ({ahead}, {behind})" for ahead, behind, ref in ranked[:5]),
    )
    return ranked[0][2]


def find_manifests(root):
    """Return the modules found under ``root`` with their dependencies.

    Modules are searched at any depth (submodules included), without
    descending into a module directory.

    :param str root: directory to scan
    :return: ``{module_name: (relative_path, [depends])}``
    :rtype: dict
    """
    modules = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith((".", "__"))]
        if "__manifest__.py" not in filenames:
            continue
        dirnames[:] = []
        try:
            with open(os.path.join(dirpath, "__manifest__.py"), encoding="utf-8") as manifest_file:
                manifest = ast.literal_eval(manifest_file.read())
        except (OSError, SyntaxError, ValueError):
            _logger.warning("UT scope: cannot parse the manifest of %s", dirpath)
            continue
        modules[os.path.basename(dirpath)] = (
            os.path.relpath(dirpath, root),
            list(manifest.get("depends", [])),
        )
    return modules


def changed_files(repo, base_ref, head="HEAD", sources=None):
    """Return the files changed between the merge base of ``base_ref`` and ``head``.

    Submodule bumps are expanded into the files changed inside the submodule.
    If the submodule commits are not available, the submodule directory itself
    is returned so that all its modules are considered as changed.

    :param str repo: path of the git working tree
    :param str base_ref: reference to diff against
    :param str head: reference of the branch
    :param dict sources: filled with ``{path: (git_repo, old_rev, new_rev, path_in_git_repo)}``
        for each returned file, to read its diff (:func:`read_change`)
    :return: paths relative to ``repo``
    :rtype: set[str]
    """
    files = set()
    sources = {} if sources is None else sources
    merge_base = _git(repo, "merge-base", base_ref, head)
    raw = _git(repo, "diff", "--raw", "--no-abbrev", "--no-renames", f"{base_ref}...{head}")
    for line in raw.splitlines():
        meta, path = line.split("\t", 1)
        old_mode, new_mode, old_sha, new_sha = meta.lstrip(":").split()[:4]
        if SUBMODULE_MODE not in (old_mode, new_mode):
            files.add(path)
            sources[path] = (repo, merge_base, head, path)
            continue
        sub_repo = os.path.join(repo, path)
        try:
            if old_mode != SUBMODULE_MODE or new_mode != SUBMODULE_MODE:
                raise ScopeUnavailable("submodule added or removed")
            sub_files = _git(sub_repo, "diff", "--name-only", "--no-renames", old_sha, new_sha)
            for sub_file in sub_files.splitlines():
                files.add(os.path.join(path, sub_file))
                sources[os.path.join(path, sub_file)] = (sub_repo, old_sha, new_sha, sub_file)
        except ScopeUnavailable:
            files.add(os.path.join(path, ""))
    return files


def find_all_manifests(paths, dirs=None):
    """Return the dependencies of the modules found in the given addons paths.

    The first path containing a module wins, as in Odoo's addons path.

    :param list[str] paths: addons paths
    :param dict dirs: filled with ``{module_name: absolute_path}``
    :return: ``{module_name: (relative_path, [depends])}``
    :rtype: dict
    """
    modules = {}
    dirs = {} if dirs is None else dirs
    for path in paths:
        if os.path.isdir(path):
            for name, value in find_manifests(path).items():
                if name not in modules:
                    modules[name] = value
                    dirs[name] = os.path.join(os.path.abspath(path), value[0])
    return modules


def collect_depends(names, modules, transitive=True):
    """Return the ``depends`` of ``names``, recursively when ``transitive``.

    ``IGNORED_DEPENDS`` are left out of the result but still traversed.

    :param set[str] names: module names
    :param dict modules: ``{module_name: (path, [depends])}``
    :param bool transitive: follow the ``depends`` of the ``depends``
    :return: module names
    :rtype: set[str]
    """
    found = set()
    todo = [dep for name in names for dep in modules.get(name, ("", []))[1]]
    while todo:
        name = todo.pop()
        if name in found:
            continue
        found.add(name)
        if transitive:
            todo.extend(modules.get(name, ("", []))[1])
    return found - IGNORED_DEPENDS


def read_change(source):
    """Return the old content, the new content and the diff of a changed file.

    :param tuple source: ``(git_repo, old_rev, new_rev, path)``, see :func:`changed_files`
    :return: ``(old_text, new_text, diff)``, a content being ``None`` when the
        file does not exist in the revision
    :rtype: tuple
    """
    repo, old_rev, new_rev, path = source

    def show(rev):
        try:
            return _git(repo, "show", f"{rev}:{path}", strip=False)
        except ScopeUnavailable:
            return None

    diff = _git(repo, "diff", "-U0", "--no-renames", old_rev, new_rev, "--", path, strip=False)
    return show(old_rev), show(new_rev), diff


def changed_lines(diff):
    """Return the line numbers of the new file touched by a ``-U0`` diff.

    A deletion touches the lines around it.

    :param str diff: output of ``git diff -U0``
    :rtype: set[int]
    """
    lines = set()
    for start, count in HUNK_RE.findall(diff):
        start, count = int(start), int(count or 1)
        lines.update(range(start, start + count) if count else (start, start + 1))
    return lines


def diff_lines(diff):
    """Return the added and removed lines of a diff.

    :param str diff: output of ``git diff``
    :rtype: list[str]
    """
    return [line[1:] for line in diff.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---"))]


def xml_ids_modules(values):
    """Return the module prefixes of the XML ids found in ``values``.

    :param values: attribute values or texts
    :rtype: set[str]
    """
    found = set()
    for value in values:
        if value:
            found.update(XML_ID_EXPR_RE.findall(value))
    return found


def xml_targets(content, lines):
    """Return the modules referenced by the XML records touching ``lines``.

    The top level elements of the file (and of its ``<data>`` nodes) are
    considered: a record spans from its first line to the line before the next
    node. The inherited views and templates and the XML ids referenced in the
    touched records give the modules.

    :param str content: XML file content
    :param set[int] lines: changed line numbers
    :return: module names, ``None`` if the file cannot be parsed
    :rtype: set[str] | None
    """
    from lxml import etree  # noqa: PLC0415

    try:
        root = etree.fromstring(content.encode(), parser=etree.XMLParser(remove_blank_text=False))
    except (etree.XMLSyntaxError, ValueError):
        return None
    nodes = []
    for node in root:
        if isinstance(node.tag, str) and node.tag in ("data", "openerp"):
            nodes.extend(node)
        else:
            nodes.append(node)
    found = set()
    for index, node in enumerate(nodes):
        if not isinstance(node.tag, str):
            continue
        start = node.sourceline
        end = nodes[index + 1].sourceline - 1 if index + 1 < len(nodes) else float("inf")
        if not any(start <= line <= end for line in lines):
            continue
        for element in node.iter():
            if not isinstance(element.tag, str):
                continue
            for attr in XML_REF_ATTRS:
                value = element.get(attr) or ""
                if "." in value:
                    found.add(value.split(".", 1)[0])
            found |= xml_ids_modules([*element.attrib.values(), element.text])
    return found


def python_targets(content):
    """Return the modules imported and the models declared by a Python file.

    :param str content: Python file content
    :return: ``(modules, models)``, ``None`` if the file cannot be parsed
    :rtype: tuple[set[str], set[str]] | None
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return None
    modules, models = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            parts = node.module.split(".")
            if parts[:2] == ["odoo", "addons"]:
                if len(parts) > 2:
                    modules.add(parts[2])
                else:
                    modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[:2] == ["odoo", "addons"] and len(parts) > 2:
                    modules.add(parts[2])
        elif isinstance(node, ast.ClassDef):
            models |= class_models(node)
    return modules, models


def class_models(node):
    """Return the models named by the ``_name`` and ``_inherit`` of a class.

    :param ast.ClassDef node: class definition
    :rtype: set[str]
    """
    models = set()
    for stmt in node.body:
        if not isinstance(stmt, ast.Assign):
            continue
        if not any(isinstance(target, ast.Name) and target.id in ("_name", "_inherit") for target in stmt.targets):
            continue
        values = stmt.value.elts if isinstance(stmt.value, (ast.List, ast.Tuple)) else [stmt.value]
        models.update(v.value for v in values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return models


def manifest_targets(old_content, new_content):
    """Return the ``depends`` added to a manifest.

    :param str old_content: manifest before the change, ``None`` for a new module
    :param str new_content: manifest after the change
    :return: added module names, ``None`` for a new module or an unparsable manifest
    :rtype: set[str] | None
    """
    try:
        old_depends = set(ast.literal_eval(old_content).get("depends", []))
        new_depends = set(ast.literal_eval(new_content).get("depends", []))
    except (SyntaxError, ValueError, AttributeError):
        return None
    return new_depends - old_depends


def file_targets(path, old_content, new_content, diff):
    """Return what a changed file of a module may override in its ``depends``.

    :param str path: file path
    :param str old_content: content before the change, ``None`` if added
    :param str new_content: content after the change, ``None`` if deleted
    :param str diff: ``-U0`` diff of the file
    :return: ``(modules, models)``: the modules referenced and the models
        declared, ``None`` when all the ``depends`` must be tested
    :rtype: tuple[set[str], set[str]] | None
    """
    if NEUTRAL_FILE_RE.search(path):
        return set(), set()
    if new_content is None:
        return None
    basename = os.path.basename(path)
    extension = os.path.splitext(basename)[1].lower()
    if basename == "__manifest__.py":
        added = manifest_targets(old_content, new_content)
        return None if added is None else (added, set())
    if extension == ".py":
        return python_targets(new_content)
    if extension == ".xml":
        modules = xml_targets(new_content, changed_lines(diff))
        return None if modules is None else (modules, set())
    if extension == ".js":
        return set(JS_IMPORT_RE.findall(new_content)), set()
    if extension == ".csv":
        return {m for line in diff_lines(diff) for m in CSV_XML_ID_RE.findall(line)}, set()
    return None


def module_models(module_dir, cache):
    """Return the models declared or extended by the Python files of a module.

    :param str module_dir: absolute path of the module
    :param dict cache: ``{module_dir: models}``, filled
    :rtype: set[str]
    """
    if module_dir not in cache:
        models = set()
        for dirpath, dirnames, filenames in os.walk(module_dir):
            dirnames[:] = [d for d in dirnames if d not in ("tests", "static", "migrations", "upgrades")]
            for filename in filenames:
                if not filename.endswith(".py"):
                    continue
                try:
                    with open(os.path.join(dirpath, filename), encoding="utf-8") as py_file:
                        tree = ast.parse(py_file.read())
                except (OSError, SyntaxError, ValueError):
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.ClassDef):
                        models |= class_models(node)
        cache[module_dir] = models
    return cache[module_dir]


def overridden_depends(name, files, graph, sources, module_dirs, models_cache=None):
    """Return the ``depends`` of ``name`` overridden by its changed files.

    The modules referenced by the changed files are kept when ``name`` depends
    on them, directly or not. The direct ``depends`` declaring or extending a
    model of the changed Python files are added. A direct ``depends`` that
    cannot be found in the addons paths is kept when models changed.

    :param str name: changed module
    :param set[str] files: its changed files, outside ``tests/``
    :param dict graph: ``{module_name: (path, [depends])}`` of every module
    :param dict sources: diff sources of the files, see :func:`changed_files`
    :param dict module_dirs: ``{module_name: absolute_path}``
    :param dict models_cache: cache of :func:`module_models`
    :return: module names, ``None`` when all the direct ``depends`` must be tested
    :rtype: set[str] | None
    """
    models_cache = {} if models_cache is None else models_cache
    direct = set(graph.get(name, ("", []))[1])
    ancestors = collect_depends({name}, graph, transitive=True) | direct
    referenced, models = set(), set()
    for path in sorted(files):
        if path not in sources:
            _logger.info("UT scope: %s: no diff for %s, all its depends are tested", name, path)
            return None
        targets = file_targets(path, *read_change(sources[path]))
        if targets is None:
            _logger.info("UT scope: %s: %s cannot be analysed, all its depends are tested", name, path)
            return None
        referenced |= targets[0]
        models |= targets[1]
    found = referenced & ancestors
    if models:
        for depend in direct - IGNORED_DEPENDS - found:
            if depend not in module_dirs or models & module_models(module_dirs[depend], models_cache):
                found.add(depend)
    return found - IGNORED_DEPENDS


def compute_scope(files, modules, with_depends=True, all_modules=None, transitive=False, overridden=None):
    """Return the modules whose tests must run for the given changed files.

    :param set[str] files: changed paths, relative to the repository root
    :param dict modules: result of :func:`find_manifests` on the repository
    :param bool with_depends: include the ``depends`` of the changed modules
    :param dict all_modules: manifests of every available module, used to follow
        the indirect ``depends`` (:func:`find_all_manifests`); ``modules`` by default
    :param bool transitive: include the indirect ``depends`` too
    :param overridden: ``overridden(name, files)`` returning the ``depends`` of a
        changed module overridden by its changed files, or ``None`` to test all
        its direct ``depends`` (see :func:`overridden_depends`); when not
        given, all the ``depends`` are tested
    :return: ``(scope, post_install_only)``: the modules whose tests all run,
        and the ``depends`` whose ``post_install`` tests only run
    :rtype: tuple[set[str], set[str]]
    :raises ScopeUnavailable: if a file requires the full suite
    """
    if FULL_SUITE_FILES & {os.path.basename(f) for f in files}:
        raise ScopeUnavailable(f"changes in {FULL_SUITE_FILES} require the full suite")

    touched = set()  # any change in the module
    propagating = {}  # change outside tests/: impacts dependents, with its files
    for name, (path, _depends) in modules.items():
        prefix = path.rstrip("/") + "/"
        for changed in files:
            if changed.startswith(prefix):
                touched.add(name)
                if not changed[len(prefix) :].startswith("tests/"):
                    propagating.setdefault(name, set()).add(changed)
            elif prefix.startswith(changed) and changed.endswith("/"):
                # whole directory changed (unavailable submodule bump)
                touched.add(name)
                propagating.setdefault(name, set()).add(changed)

    scope = set(touched)
    impacted = set(propagating)
    while True:
        dependents = {name for name, (_path, depends) in modules.items() if impacted & set(depends)} - impacted
        if not dependents:
            break
        impacted |= dependents
    scope |= impacted
    post_install_only = set()
    if with_depends:
        graph = dict(all_modules or {})
        graph.update(modules)
        if overridden is None:
            post_install_only = collect_depends(set(propagating), graph, transitive)
        else:
            for name, module_files in sorted(propagating.items()):
                depends = overridden(name, module_files)
                if depends is None:
                    depends = collect_depends({name}, graph, transitive=False)
                post_install_only |= depends
    return scope, post_install_only - scope


def split_test_tags(spec):
    """Split a ``test_tags`` value into its filter specs.

    Like ``odoo.tests.tag_selector.TagsSelector``, commas inside ``[...]``
    parameters or escaped with ``\\`` do not separate specs. The specs are
    returned as written (escapes kept), so that joining them back with commas
    gives an equivalent value.

    :param str spec: ``test_tags`` value
    :return: stripped, non-empty filter specs
    :rtype: list[str]
    """
    parts = [""]
    bracket_level = 0
    escape_next = False
    for char in spec or "":
        if escape_next:
            escape_next = False
        elif char == "\\":
            escape_next = True
        elif char == "[":
            bracket_level += 1
        elif char == "]":
            bracket_level = max(bracket_level - 1, 0)
        elif char == "," and not bracket_level:
            parts.append("")
            continue
        parts[-1] += char
    return [part.strip() for part in parts if part.strip()]


def build_test_tags(scope, existing=None, post_install_only=()):
    """Combine ``scope`` with the existing ``test_tags`` option.

    Exclusions are kept. Inclusions without module are restricted to the
    scope (``tag`` becomes ``tag/module``), inclusions with a module are kept
    when the module is in the scope. The ``at_install`` tests of the
    ``post_install_only`` modules are excluded (``-at_install/module``).

    :param set[str] scope: module names whose tests all run
    :param str existing: current value of ``test_tags``
    :param set[str] post_install_only: module names whose ``post_install`` tests only run
    :return: the new ``test_tags`` value
    :rtype: str
    """
    modules = set(scope) | set(post_install_only)
    specs = split_test_tags(existing)
    excludes = [s for s in specs if s.startswith("-")]
    includes = [s.lstrip("+") for s in specs if not s.startswith("-")]
    if not includes:
        includes = ["standard"]
    result = []
    for spec in includes:
        if "/" in spec:
            module = spec.split("/", 1)[1].split(":", 1)[0].split(".", 1)[0]
            if module in modules:
                result.append(spec)
            continue
        tag, sep, rest = spec.partition(":")
        result.extend(f"{tag}/{module}{sep}{rest}" for module in sorted(modules))
    excludes = [f"-at_install/{module}" for module in sorted(post_install_only)] + excludes
    return ",".join(result + excludes)


def is_enabled(environ=None):
    """Tell whether the targeted mode must be used.

    :param dict environ: environment, ``os.environ`` by default
    :rtype: bool
    """
    environ = os.environ if environ is None else environ
    forced = environ.get("S6R_UT_SCOPE")
    if forced is not None:
        return forced.strip().lower() in ("1", "true", "yes")
    return environ.get("ODOO_STAGE") == "dev"


def default_addons_paths():
    """Return the addons paths of the running Odoo, or an empty list.

    :rtype: list[str]
    """
    try:
        import odoo.addons  # noqa: PLC0415

        return list(odoo.addons.__path__)
    except ImportError:
        return []


def apply_scope(config, environ=None, addons_paths=None):
    """Restrict ``config['test_tags']`` to the modules impacted by the branch.

    Does nothing (full suite) when the targeted mode is disabled or the scope
    cannot be computed.

    :param config: Odoo configuration manager
    :param dict environ: environment, ``os.environ`` by default
    :param list[str] addons_paths: addons paths to read the indirect ``depends``
        from, those of the running Odoo by default
    :return: the applied ``test_tags``, or ``None`` when the full suite runs
    :rtype: str | None
    """
    environ = os.environ if environ is None else environ
    if not is_enabled(environ):
        return None
    try:
        repo = environ.get("S6R_UT_REPO") or find_repo_root(os.path.dirname(os.path.abspath(__file__)))
        if FULL_SUITE_MARKER in _git(repo, "log", "-1", "--format=%B"):
            _logger.info("UT scope: %s found in the last commit, running the full suite", FULL_SUITE_MARKER)
            return None
        base_ref = environ.get("S6R_UT_BASE_REF")
        base_ref = verify_ref(repo, base_ref) if base_ref else detect_base_ref(repo)
        sources = {}
        files = changed_files(repo, base_ref, sources=sources)
        repo_modules = find_manifests(repo)
        depends_mode = environ.get("S6R_UT_SCOPE_DEPENDS", "diff")
        transitive = depends_mode == "indirect"
        all_modules, overridden = None, None
        if depends_mode not in ("0", "direct"):
            module_dirs = {}
            all_modules = find_all_manifests(
                default_addons_paths() if addons_paths is None else addons_paths, module_dirs
            )
            module_dirs.update({name: os.path.join(repo, path) for name, (path, _depends) in repo_modules.items()})
        if depends_mode not in ("0", "direct", "indirect"):
            graph = {**all_modules, **repo_modules}
            models_cache = {}

            def overridden(name, module_files):
                depends = overridden_depends(name, module_files, graph, sources, module_dirs, models_cache)
                _logger.info(
                    "UT scope: depends of %s overridden by the diff: %s",
                    name,
                    "all direct ones" if depends is None else ", ".join(sorted(depends)) or "none",
                )
                return depends

        scope, post_install_only = compute_scope(
            files,
            repo_modules,
            with_depends=depends_mode != "0",
            all_modules=all_modules,
            transitive=transitive,
            overridden=overridden,
        )
    except ScopeUnavailable as error:
        _logger.warning("UT scope: %s, running the full suite", error)
        return None
    if not scope:
        scope = set(EMPTY_SCOPE)
    test_tags = build_test_tags(scope, config["test_tags"], post_install_only)
    config["test_tags"] = test_tags
    _logger.info(
        "UT scope: %d changed file(s) since %s, %d module(s) to test: %s; post_install only: %s",
        len(files),
        base_ref,
        len(scope),
        ", ".join(sorted(scope)),
        ", ".join(sorted(post_install_only)) or "none",
    )
    _logger.info("UT scope: test_tags=%s", test_tags)
    return test_tags
