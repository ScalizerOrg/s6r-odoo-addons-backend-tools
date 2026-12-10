# Copyright 2026 Scalizer (<https://www.scalizer.fr>)
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).
"""Check the code migrations of Odoo on every module but the OCA ones.

The standard ``base.TestCommand.test_upgrade_code_migrations`` runs Odoo's
``upgrade_code`` scripts in dry-run over every addons path and fails if any file
would be rewritten. OCA submodules often ship code not migrated yet (``tree``
view modes, ``context_today()`` domains...), so projects exclude this test
(Odoo.sh custom test tags ``-/base:TestCommand.test_upgrade_code_migrations``),
which also stops checking their own modules. It cannot be patched from here: it
is an ``at_install`` test of ``base``, run before this module is loaded.

This test runs the same check after every module is installed, leaving out the
files of the OCA modules: Odoo, the custom modules and the other third-party
modules are still checked.
"""

import ast
import logging
import os
from pathlib import Path

from odoo.tests import BaseCase, tagged

_logger = logging.getLogger(__name__)

OCA_AUTHOR = "Odoo Community Association (OCA)"


def find_oca_module_dirs(paths):
    """Return the directories of the OCA modules found under the given paths.

    A module is an OCA one when its manifest ``author`` mentions
    ``OCA_AUTHOR``, whatever the name of the submodule holding it.

    :param list[str] paths: addons paths to scan, recursively
    :return: resolved module directories
    :rtype: set[pathlib.Path]
    """
    module_dirs = set()
    for root in paths:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if not name.startswith((".", "__"))]
            if "__manifest__.py" not in filenames:
                continue
            dirnames[:] = []
            try:
                manifest = ast.literal_eval(Path(dirpath, "__manifest__.py").read_text(encoding="utf-8"))
            except (OSError, SyntaxError, ValueError):
                continue
            if OCA_AUTHOR in str(manifest.get("author", "")):
                module_dirs.add(Path(dirpath).resolve())
    return module_dirs


def is_in_dirs(path, dirs):
    """Tell whether ``path`` is inside one of ``dirs``.

    :param str path: file path
    :param set[pathlib.Path] dirs: resolved directories
    :rtype: bool
    """
    resolved = Path(path).resolve()
    return any(resolved.is_relative_to(directory) for directory in dirs)


@tagged("post_install", "-at_install")
class TestUpgradeCodeWithoutOca(BaseCase):
    def test_upgrade_code_migrations_without_oca(self):
        """Fail if an ``upgrade_code`` script would rewrite a non-OCA file."""
        from odoo import addons
        from odoo.cli.upgrade_code import UPGRADE, FileManager, migrate

        paths = list(addons.__path__)
        oca_dirs = find_oca_module_dirs(paths)
        _logger.info(
            "upgrade_code check without the %d OCA module(s): %s",
            len(oca_dirs),
            ", ".join(sorted(directory.name for directory in oca_dirs)) or "none",
        )
        file_manager = FileManager(paths)
        file_manager.print_progress = lambda *args, **kwargs: None
        # FileManager has no filter: drop the OCA files from its index
        file_manager._files = {
            path: accessor for path, accessor in file_manager._files.items() if not is_in_dirs(path, oca_dirs)
        }
        for script in sorted(UPGRADE.iterdir()):
            if script.suffix != ".py":
                continue
            content = script.read_text()
            # Same markers as the standard test
            if "# test: skip" in content:
                continue
            accept_changes = "# test: false" in content
            file_manager.reset()
            with self.subTest(script.name, accept_changes=accept_changes):
                if migrate(file_manager, glob=None, script=script.name, dry_run=True) and not accept_changes:
                    changed = sorted(str(accessor.path) for accessor in file_manager if accessor.dirty)
                    self.fail("files should not be changed:\n%s" % "\n".join(changed))
