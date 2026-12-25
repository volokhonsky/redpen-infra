"""Делает видимыми модули из scripts/: categories, page_html и прочие общие.

Скрипты этого каталога запускают по пути (`python3 scripts/api/import_remarks.py`),
а uvicorn — с `--app-dir scripts/api`, поэтому в sys.path попадает только он сам.
Это единственное место, где путь правится: импортируйте модуль первым."""

import os
import sys

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS not in sys.path:
    sys.path.append(_SCRIPTS)
