"""PrintPal CAD agent client for desktop CAD plugins.

Standard library only, so Fusion 360, Blender and FreeCAD can vendor it as is
(each embeds a different Python). It installs and updates the local engine
runtime, signs in to PrintPal, and drives the engine process that runs the
agent and executes its programs on this computer.
"""
VERSION = '1.0.0'
PROTOCOL = 1
