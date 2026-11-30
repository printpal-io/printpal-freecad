# SPDX-License-Identifier: LGPL-2.1-or-later
"""PrintPal AI CAD: a command (and a small workbench) that opens the dock
panel. The panel stays open when you switch to Part Design or any other
workbench."""
import os

import FreeCADGui as Gui

ICONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'resources', 'icons')
ICON = os.path.join(ICONS, 'printpal.svg')

Gui.addIconPath(ICONS)


class _OpenPanel:
    def GetResources(self):
        return {'Pixmap': ICON, 'MenuText': 'PrintPal AI CAD', 'CmdType': 'ForEdit',
                'ToolTip': 'Describe a part and the PrintPal AI CAD agent designs it as an exact solid'}

    def Activated(self):
        from . import panel
        panel.show()

    def IsActive(self):
        return True


Gui.addCommand('PrintPal_OpenPanel', _OpenPanel())


class PrintPalWorkbench(Gui.Workbench):
    MenuText = 'PrintPal AI CAD'
    ToolTip = 'Design exact, printable parts by describing them'
    Icon = ICON

    def Initialize(self):
        self.appendToolbar('PrintPal', ['PrintPal_OpenPanel'])
        self.appendMenu('PrintPal', ['PrintPal_OpenPanel'])

    def Activated(self):
        from . import panel
        panel.show()

    def GetClassName(self):
        return 'Gui::PythonWorkbench'


Gui.addWorkbench(PrintPalWorkbench())
