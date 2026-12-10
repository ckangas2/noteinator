"""Seal a test run off from the machine it runs on.  Import this first in every test.

The tools read their settings from the environment and then from the first
noteinator.env they find (NOTEINATOR_ENV_FILE, ~/noteinator.env, or one next to
the code). On a machine that runs Noteinator for real, those hold the real model
and the real notebook, so a test that doesn't shut them out will quietly use them.

This clears every Noteinator, Ollama and OpenClaw setting, points HOME at an empty
folder, and points NOTEINATOR_ENV_FILE at an empty file. An empty file still counts
as "found", so the search stops there and never reaches a real one. Tests then set
exactly what they need. Child processes inherit all of this through os.environ.
"""
import os, tempfile

HOME = tempfile.mkdtemp(prefix="noteinator-test-home-")
ENV_FILE = os.path.join(HOME, "noteinator.env")
open(ENV_FILE, "w").close()

for key in list(os.environ):
    if key.startswith(("OLLAMA", "OPENCLAW", "NOTEINATOR", "NOTES_DIR")):
        del os.environ[key]
os.environ.update(HOME=HOME, NOTEINATOR_ENV_FILE=ENV_FILE)
