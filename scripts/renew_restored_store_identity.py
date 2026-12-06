"""Renew authority after an independent in-place restore; run with REST/workers stopped.

Usage: python scripts/renew_restored_store_identity.py /state/operations.db
New-file clones/restores are detected automatically at initialization. This
command covers a restore that overwrites the bytes of the existing inode.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from acessilia_toolbox.core.durable_operations import DurableOperationStore
from acessilia_toolbox.core.durable_operations_policy import DurableStoreConfig


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("restored database must already exist")
    with DurableOperationStore(DurableStoreConfig(db_path=args.database)) as store:
        store.initialize(independent_restore=True)
        print(store.operational_identity())


if __name__ == "__main__":
    main()
