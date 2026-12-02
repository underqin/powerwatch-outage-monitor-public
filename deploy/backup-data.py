#!/usr/bin/env python3
"""Consistent SQLite backup plus private runtime configuration, owner-only."""
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

os.umask(0o077)
source = Path('/opt/powerwatch/data')
root = Path('/opt/powerwatch/backups')
target = root / datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
target.mkdir(parents=True, mode=0o700)
reader = sqlite3.connect('file:' + str(source / 'monitor.sqlite3') + '?mode=ro', uri=True)
writer = sqlite3.connect(target / 'monitor.sqlite3')
reader.backup(writer)
writer.close()
reader.close()
for item in source.glob('*.json'):
    shutil.copyfile(item, target / item.name)
    os.chmod(target / item.name, 0o600)
for old in sorted(root.iterdir(), reverse=True)[14:]:
    if old.is_dir() and len(old.name) == 16 and old.name.endswith('Z'):
        shutil.rmtree(old)
print('PowerWatch consistent backup complete')
