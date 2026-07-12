---
name: Standalone Python projects in pnpm/Nix workspace
description: Notes on building a non-Node deliverable (e.g. a Python Telegram bot meant for VPS deployment) inside this pnpm monorepo workspace.
---

When a request explicitly asks for a portable, non-Replit, non-Node deliverable (e.g. "must run with `python3 x.py` on a fresh Ubuntu VPS, no Flask/webhooks/Replit deployment"), it does not fit the `artifacts` system (all artifact types are Node/TS or mobile). Create it as a plain top-level directory instead of registering an artifact — it has no preview pane and needs no workflow.

Installing a Python runtime/packages via the package-management tool (`installProgrammingLanguage`, `installLanguagePackages`) creates workspace-root `pyproject.toml`, `uv.lock`, and `.pythonlibs/` as a Nix-managed venv for testing inside the Replit workspace.

**Why:** These root files are Replit-workspace testing scaffolding, not part of the actual portable project (which ships its own `requirements.txt` + venv instructions for the VPS). Leaving them tracked would confuse the deliverable and could look like an accidental Node/Python mix in the monorepo.

**How to apply:** Add `/pyproject.toml`, `/uv.lock`, `/.pythonlibs` to the root `.gitignore` after installing Python this way. Keep the actual deliverable self-contained in its own folder with its own `requirements.txt`, `.env.example`, and README VPS instructions.
