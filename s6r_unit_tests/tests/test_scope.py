# Copyright 2026 Scalizer (<https://www.scalizer.fr>)
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl.html).

import os
import tempfile
from unittest.mock import patch

from odoo.tests import BaseCase, tagged

from . import scope

VIEWS = """<?xml version="1.0" encoding="UTF-8" ?>
<odoo>
    <record id="view_partner_form" model="ir.ui.view">
        <field name="model">res.partner</field>
        <field name="inherit_id" ref="base_partner_sequence.view_partner_form" />
        <field name="arch" type="xml">
            <field name="ref" position="attributes" />
        </field>
    </record>

    <record id="view_partner_form_job" model="ir.ui.view">
        <field name="model">res.partner</field>
        <field name="inherit_id" ref="partner_contact_job_position.view_partner_form_job_position" />
        <field name="arch" type="xml">
            <field name="function" position="after">
                <field name="is_primary" />
            </field>
        </field>
    </record>
    <data noupdate="1">
        <record id="action_sale" model="ir.actions.act_window">
            <field name="domain" eval="[('tag_ids', 'in', [ref('sale.tag_vip')])]" />
        </record>
    </data>
</odoo>
"""

MODEL = """from odoo import fields, models
from odoo.addons.sale.models.sale_order import SaleOrder


class ResPartner(models.Model):
    _inherit = ["res.partner", "mail.thread"]

    is_primary = fields.Boolean()


class Interest(models.Model):
    _name = "crm.lead.interest"
"""


@tagged("post_install", "-at_install")
class TestScope(BaseCase):
    """Unit tests of the targeted scope of the unit tests."""

    def test_changed_lines(self):
        """Hunks of a ``-U0`` diff give the touched lines of the new file."""
        diff = "@@ -10,0 +11,3 @@\n+a\n+b\n+c\n@@ -20 +23 @@\n-d\n+e\n@@ -30,2 +32,0 @@\n-f\n-g\n"
        self.assertEqual(scope.changed_lines(diff), {11, 12, 13, 23, 32, 33})

    def test_xml_targets(self):
        """Only the records touching the changed lines give their references."""
        self.assertEqual(scope.xml_targets(VIEWS, {16}), {"partner_contact_job_position"})
        self.assertEqual(scope.xml_targets(VIEWS, {5, 16}), {"base_partner_sequence", "partner_contact_job_position"})
        self.assertEqual(scope.xml_targets(VIEWS, {22}), {"sale"})
        self.assertEqual(scope.xml_targets(VIEWS, {1}), set())
        self.assertIsNone(scope.xml_targets("<odoo><record>", {1}))

    def test_python_targets(self):
        """A Python file gives its ``odoo.addons`` imports and its models."""
        self.assertEqual(
            scope.python_targets(MODEL),
            ({"sale"}, {"res.partner", "mail.thread", "crm.lead.interest"}),
        )
        self.assertIsNone(scope.python_targets("def broken(:"))

    def test_file_targets(self):
        """Each kind of file is analysed, or falls back on all the depends."""
        self.assertEqual(scope.file_targets("mod/i18n/fr.po", "a", "b", ""), (set(), set()))
        self.assertEqual(scope.file_targets("mod/static/src/scss/a.scss", "a", "b", ""), (set(), set()))
        self.assertEqual(scope.file_targets("mod/README.md", "a", "b", ""), (set(), set()))
        self.assertEqual(
            scope.file_targets(
                "mod/__manifest__.py",
                "{'version': '1.0', 'depends': ['sale']}",
                "{'version': '1.1', 'depends': ['sale', 'stock']}",
                "",
            ),
            ({"stock"}, set()),
        )
        self.assertIsNone(scope.file_targets("mod/__manifest__.py", None, "{'depends': ['sale']}", ""))
        self.assertEqual(
            scope.file_targets("mod/static/src/a.js", None, 'import { x } from "@sale/js/y";', ""),
            ({"sale"}, set()),
        )
        self.assertEqual(
            scope.file_targets(
                "mod/security/ir.model.access.csv",
                None,
                "",
                "@@ -1,0 +2 @@\n+access_x,x,model_x,sales_team.group_sale_salesman,1,0,0,0\n",
            ),
            ({"sales_team"}, set()),
        )
        self.assertIsNone(scope.file_targets("mod/models/res_partner.py", "a", None, ""))
        self.assertIsNone(scope.file_targets("mod/data/file.bin", "a", "b", ""))

    def test_overridden_depends(self):
        """The referenced modules and the depends extending the changed models are kept."""
        graph = {
            "my_module": ("my_module", ["sale", "project", "partner_stage", "mail"]),
            "sale": ("sale", ["sales_team"]),
            "sales_team": ("sales_team", ["base"]),
            "project": ("project", ["mail"]),
            "partner_stage": ("partner_stage", ["base"]),
        }
        changes = {
            "my_module/views/views.xml": (None, VIEWS, "@@ -0,0 +22 @@\n+x\n"),
            "my_module/models/res_partner.py": (None, MODEL, ""),
            "my_module/i18n/fr.po": ("a", "b", ""),
        }
        sources = {path: path for path in changes}
        with tempfile.TemporaryDirectory() as tmp:
            module_dirs = {}
            for name, content in (("project", "class P:\n    _inherit = 'res.partner'\n"), ("partner_stage", "")):
                os.makedirs(os.path.join(tmp, name, "models"))
                with open(os.path.join(tmp, name, "models", "a.py"), "w", encoding="utf-8") as py_file:
                    py_file.write(content)
                module_dirs[name] = os.path.join(tmp, name)
            with patch.object(scope, "read_change", side_effect=lambda source: changes[source]):
                self.assertEqual(
                    scope.overridden_depends("my_module", set(changes), graph, sources, module_dirs),
                    # sale: referenced by the views and imported; project: extends res.partner
                    {"sale", "project"},
                )
                self.assertEqual(
                    scope.overridden_depends("my_module", {"my_module/i18n/fr.po"}, graph, sources, module_dirs),
                    set(),
                )
                self.assertIsNone(
                    scope.overridden_depends("my_module", {"my_module/unknown"}, graph, sources, module_dirs)
                )

    def test_compute_scope_overridden(self):
        """Only the overridden depends run their post_install tests."""
        modules = {
            "mod_a": ("mod_a", ["sale", "stock"]),
            "mod_b": ("mod_b", ["mod_a"]),
            "mod_c": ("mod_c", ["purchase"]),
        }
        files = {"mod_a/views/a.xml", "mod_b/tests/test_b.py", "mod_c/models/c.py"}
        overridden = {"mod_a": {"sale"}, "mod_c": None}
        scope_modules, post_install_only = scope.compute_scope(
            files, modules, overridden=lambda name, module_files: overridden[name]
        )
        self.assertEqual(scope_modules, {"mod_a", "mod_b", "mod_c"})
        self.assertEqual(post_install_only, {"sale", "purchase"})
