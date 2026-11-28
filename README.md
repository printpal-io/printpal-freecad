# PrintPal AI CAD for FreeCAD

Describe a part in plain words and the [PrintPal](https://printpal.io) AI CAD agent designs it, checks it for 3D printing and adds it to your FreeCAD document as an exact solid with editable parameters.

![PrintPal AI CAD](resources/icon.png)

## Features

- A **PrintPal AI CAD** workbench with a task panel: describe the part with the measurements you know ("a wall hook for a 12 mm rod, 3 mm thick") and optionally attach up to four photos or drawings.
- The result is added to the active document as an exact solid (a `Part::Feature` built from STEP). Ask for follow-up changes in the same conversation.
- Named parameters (lengths, wall thickness, hole sizes and so on) appear in the panel; changing them and pressing **Rebuild** costs no credits.
- Every result is checked for printing: size, wall thickness, overhangs and hole census.
- Export the design as STEP, 3MF or STL.

## Requirements

- FreeCAD 1.0 or newer on Windows, macOS or Linux.
- A PrintPal account. Sign in from the panel; new designs and AI changes use credits from your account.

## How it works

Parts are built on your computer. On first use the panel shows the download size and, when you confirm, installs a private CadQuery runtime: Python 3.12 plus the hash-locked packages in `engine/requirements.lock`, installed with [uv](https://github.com/astral-sh/uv) into PrintPal's user data folder. Nothing is installed into FreeCAD's own Python, and the runtime is shared with PrintPal's Fusion 360 and Blender plugins.

The language model that writes the CAD code runs on printpal.io; the generated code runs in a sandboxed local worker.

## Install

- **Addon Manager:** search for *PrintPal AI CAD* (once indexed), or add `https://github.com/printpal-io/printpal-freecad` (branch `main`) as a custom repository.
- **Manually:** download this repository as a ZIP and extract it into your FreeCAD `Mod` folder as `PrintPalCAD`.

## Support

- Help: https://printpal.io/help
- Issues: https://github.com/printpal-io/printpal-freecad/issues
- Email: support@printpal.io

## License

LGPL-2.1-or-later. See [LICENSE](LICENSE).
