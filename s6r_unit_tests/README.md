Scalizer Unit Tests
===================

This module helps to manage unit tests on Odoo.sh platform.

This is a technical module. This requires a custom module to inherit it.

## Table of contents

* [Usage](#usage)
  * [Run only the tests impacted by the branch](#run-only-the-tests-impacted-by-the-branch)
  * [Run the full test suite](#run-the-full-test-suite)
  * [Skip failing python unit tests](skip-failing-python-unit-tests)
  * [Trim the always-invisible-fields whitelist](trim-the-always-invisible-fields-whitelist)
  * [Check code migrations without the OCA modules](#check-code-migrations-without-the-oca-modules)
  * [Avoid warnings on fields](avoid-warnings-on-fields)
* [Contributors](#contributors)
* [Maintainers](#maintainers)

## Usage

### Create a custom module

Create a custom module (s6r_my_project_unit_tests for example) add `s6r_unit_tests` in the dependencies. 

In the manifest, set `'auto_install': True`


### Run only the tests impacted by the branch

On Odoo.sh development builds, `s6r_unit_tests` runs only the tests of the modules impacted by the branch, instead of the whole test suite. Staging and production builds, and local runs, still run the full suite.

The impacted modules are computed from `git diff <base>...HEAD` on the project repository (`tests/scope.py`), then written into `config['test_tags']`. Odoo reads this option each time it builds a test suite, so the tests are filtered natively, before any `setUpClass` runs. Nothing has to be configured in the project.

Tests run for a branch:

| Modules | Tests run |
| --- | --- |
| Modules whose files changed, submodule bumps included | all their tests |
| Repository modules depending on them, recursively | all their tests |
| `depends` of the changed modules that the diff overrides (see below) | `post_install` tests only |

- **The overridden `depends`** are the modules of the views and templates inherited by the changed XML records, of the XML ids referenced by the changed lines, of the `odoo.addons` / `@module` imports, and the direct `depends` defining or extending the models of the changed Python files. Translations, documentation, images, styles and a manifest without new `depends` override nothing. A file that cannot be analysed falls back on all the direct `depends`.
- **Only their `post_install` tests run** (`-at_install/<module>` is added to `test_tags`): their `at_install` tests run right after their own installation, before the overriding module is loaded, so they cannot catch its regressions.
- **Framework modules are never added as `depends`** (`IGNORED_DEPENDS`: `base`, `web`, `mail`, `bus`, `portal`, `web_tour`, `html_editor`, `web_studio`...). They are still tested when they are changed themselves.
- **A module changed only in its `tests/` directory** does not propagate to its dependents nor to its `depends`.
- **A branch changing no module** runs the tests of `s6r_unit_tests` only.
- **The `--test-tags` passed by Odoo.sh** are kept: their exclusions stay, and an inclusion such as `+standard` becomes `standard/<module>`.

The base branch is detected automatically among the local and remote branches named `staging`, `main` or `master`, with or without a version prefix or a suffix (`Staging`, `staging-migration-19`, `16.0_staging`...): the one `HEAD` is the fewest commits ahead of, then behind, is used.

The build logs show the computed scope on lines starting with `UT scope:`:

```
UT scope: base branch candidates (ahead, behind): origin/staging (3, 0), ...
UT scope: 3 changed file(s) since origin/staging, 2 module(s) to test: ...; post_install only: account
UT scope: test_tags=standard/account,standard/...,-at_install/account,...
```

Environment variables, for local runs (Odoo.sh builds cannot set them):

| Variable | Effect |
| --- | --- |
| `S6R_UT_SCOPE` | `1` forces the targeted mode, `0` disables it. Default: enabled when `ODOO_STAGE=dev` only. |
| `S6R_UT_BASE_REF` | git reference to diff against, instead of the detected base branch. |
| `S6R_UT_REPO` | path of the project repository. Default: the git superproject of `s6r_unit_tests`. |
| `S6R_UT_SCOPE_DEPENDS` | `0`: no `depends`; `direct`: all the direct `depends`; `indirect`: the indirect `depends` too. Default: the `depends` overridden by the diff. |

Known limits:

- The `at_install` tests of `base` run before `s6r_unit_tests` is loaded, so they are not filtered.
- Rebuilding a branch already merged into its base branch diffs against an older base: more tests run, never fewer.


### Run the full test suite

The full suite runs, instead of the targeted tests:

- **on staging and production builds**, and on any build where `ODOO_STAGE` is not `dev`;
- **when the last commit message contains `[full-tests]`**. To run it on a development branch without changing any file, push an empty commit:

  ```bash
  git commit --allow-empty -m "[full-tests] Run the full test suite"
  git push
  ```

- **when `requirements.txt` changed** on the branch;
- **when the scope cannot be computed reliably**: no git repository, no base branch found, missing history. A `UT scope:` warning is logged.

Locally, run the full suite with `S6R_UT_SCOPE=0` (or simply without `S6R_UT_SCOPE`, since `ODOO_STAGE` is not set).

**Daily testing branch**: if it is an Odoo.sh development branch, it is targeted like any other one, and the daily merge of the default branch changes no module. To keep running the full suite on it, add the marker to the merge commit message in the GitHub workflow that updates it (`.github/workflows/ut-branch.yml`):

```bash
git merge origin/${{ github.event.repository.default_branch }} --no-ff -m "Merge default branch into DAILY-TESTING [full-tests]"
```


### Skip failing python unit tests

In the custom module, in `tests` directory, add a file `runner.py` and override the `get_excluded_tests` function like in the example bellow.

- `class` can take the value `all` to skip all the test classes of the module.
- `method` can take the value `all` to skip all the test methods of the class.

```python
from odoo.addons.s6r_unit_tests.tests.runner import OdooTestResult
def get_excluded_tests():
    return [
        {'module': 'auth_totp', 'class': 'TestTOTP', 'method': 'test_totp'},
        {'module': 'website', 'class': 'Crawler', 'method': 'all'},
    ]

OdooTestResult.get_excluded_tests = get_excluded_tests
```


### Trim the always-invisible-fields whitelist

`s6r_unit_tests` patches the standard `TestInvisibleField.test_uncommented_invisible_field` test (see `tests/test_patch_invisible_fields.py`). The patched test downgrades the standard / enterprise modules listed in the module-level `ONLY_LOG_MODULES` tuple from errors to log entries, and conversely raises an error for any whitelisted module that no longer has any uncommented always-invisible field:

```
Please remove this module names from the white list of this current test: [...]
```

`ONLY_LOG_MODULES` is intentionally exposed as a module-level constant so that project-specific overrides can shrink (or extend) it without touching the upstream module. In your custom module, in the `tests` directory, add a file `test_patch_invisible_fields.py` and reassign `ONLY_LOG_MODULES` like in the example below.

```python
from odoo.addons.s6r_unit_tests.tests import test_patch_invisible_fields

# Modules to drop from the upstream ONLY_LOG_MODULES whitelist for this
# project (e.g. modules that no longer have any uncommented always-invisible
# field in the target version).
REMOVE_FROM_WHITELIST = frozenset({
    'mrp_workorder_expiry',
    'mrp_workorder_iot',
})

test_patch_invisible_fields.ONLY_LOG_MODULES = tuple(
    module
    for module in test_patch_invisible_fields.ONLY_LOG_MODULES
    if module not in REMOVE_FROM_WHITELIST
)
```

To **add** project-specific modules to the whitelist instead, append to the tuple:

```python
test_patch_invisible_fields.ONLY_LOG_MODULES += (
    'my_project_module_with_legit_always_invisible_fields',
)
```

The override must be imported from the custom module's `tests/__init__.py` (guarded by `config["test_enable"]`) so that the reassignment happens before the test runs.


### Check code migrations without the OCA modules

Odoo 19's `base.TestCommand.test_upgrade_code_migrations` runs the `upgrade_code` scripts in dry-run over every addons path and fails if any file would be rewritten. OCA submodules often ship code not migrated yet (`tree` view modes, `context_today()` domains...), so projects exclude it, which also stops checking their own modules. It cannot be patched from `s6r_unit_tests`: it is an `at_install` test of `base`, run before this module is loaded.

`s6r_unit_tests` runs the same check as a `post_install` test, `TestUpgradeCodeWithoutOca.test_upgrade_code_migrations_without_oca` (`tests/test_upgrade_code_without_oca.py`), leaving out the files of the modules whose manifest `author` mentions `Odoo Community Association (OCA)`. Odoo, the custom modules and the other third-party modules are still checked. The excluded OCA modules are listed in the logs.

Keep the standard test excluded, for instance in the Odoo.sh custom test tags:

```
-/base:TestCommand.test_upgrade_code_migrations
```


### Avoid warnings on fields

In the custom module, in `models` directory, add a file `logging.py` and override the `get_fields_message_to_skip` function like in the example bellow.

`msg` must be contained in the warning message to skip. 

```python
from odoo.fields import _logger as fields_logger
def get_fields_message_to_skip():
    return [{
        'msg': "overrides existing selection; use selection_add instead",
        'fields': ['res.partner.my_selection_field',
                   'sale.order.other_selection_field']
    }]

fields_logger.get_fields_message_to_skip = get_fields_message_to_skip
```


### Avoid warning or error messages from Chrome browser tests

In the custom module, in `tests` directory, add a file `common.py` and override the `get_console_message_to_skip` function like in the example bellow.

`type` can be 'warning' or 'error'. 
`msg` must be contained in the browser message to skip. 

```python
from odoo.addons.s6r_unit_tests.tests.common import ChromeBrowser
def get_console_message_to_skip(self)::
    return [
        {'type': 'warning',
         'msg': 'Smartlook is stopped'}
    ]

ChromeBrowser.get_console_message_to_skip = get_console_message_to_skip
```

## Authors

* Scalizer

## Contributors

* Michel Perrocheau
* Mathieu Demaison

## Maintainers

This module is maintained by [Scalizer](https://www.scalizer.fr).

![Scalizer](./static/description/logo.png)


