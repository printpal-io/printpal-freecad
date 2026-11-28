"""PrintPal CAD engine: runs the AI CAD agent for the desktop plugins.

Started by a plugin (printpal_cad_client.engine) in the managed runtime. The
agent loop is apps/ai_cad/agent.py, copied in by the build; model calls go to
printpal.io (backend.py) and programs run here under the sandbox
(local_runner.py).
"""
VERSION = '1.0.0'
PROTOCOL = 1
