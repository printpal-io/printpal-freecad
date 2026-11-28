# SPDX-License-Identifier: LGPL-2.1-or-later
"""PrintPal AI CAD: a command (and a small workbench) that opens the dock
panel. The panel stays open when you switch to Part Design or any other
workbench."""
import os

import FreeCADGui as Gui


class _OpenPanel:
    def GetResources(self):
        import printpal_freecad
        icon = os.path.join(os.path.dirname(os.path.dirname(printpal_freecad.__file__)), 'resources', 'printpal.png')
        return {'Pixmap': icon, 'MenuText': 'PrintPal AI CAD',
                'ToolTip': 'Describe a part and the PrintPal AI CAD agent designs it as an exact solid'}

    def Activated(self):
        from printpal_freecad import panel
        panel.show()

    def IsActive(self):
        return True


Gui.addCommand('PrintPal_OpenPanel', _OpenPanel())


class PrintPalWorkbench(Gui.Workbench):
    MenuText = 'PrintPal AI CAD'
    ToolTip = 'Design exact, printable parts by describing them'

    def __init__(self):
        import printpal_freecad
        self.__class__.Icon = os.path.join(os.path.dirname(os.path.dirname(printpal_freecad.__file__)),
                                           'resources', 'printpal.png')

    def Initialize(self):
        self.appendToolbar('PrintPal', ['PrintPal_OpenPanel'])
        self.appendMenu('PrintPal', ['PrintPal_OpenPanel'])

    def Activated(self):
        from printpal_freecad import panel
        panel.show()

    def GetClassName(self):
        return 'Gui::PythonWorkbench'


Gui.addWorkbench(PrintPalWorkbench())
