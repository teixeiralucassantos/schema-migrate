"""Allows ``python -m schema_migrate`` alongside the installed script."""

from .cli import main

raise SystemExit(main())
