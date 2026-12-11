"""Typed batch staging for national builds."""

from collections import defaultdict
from pathlib import Path

import pyarrow as pa

from .schema import TABLES, columns

TYPES = dict(T=pa.string(), B=pa.bool_(), I=pa.int64(), D=pa.date32())


def arrow_schema(name):
    return pa.schema([pa.field(n, TYPES[t[0]], nullable=t.endswith("?")) for n,t in columns(name)])


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


class Writer:
    def __init__(self, db):
        self.db = db
        self.buffers = defaultdict(list)
        self.schemas = {name: arrow_schema(name) for name in TABLES}

    def add(self, table, **row):
        buf = self.buffers[table]
        buf.append(row)
        if len(buf) >= 8192:
            self.flush(table)

    def flush(self, table=None):
        for name in ([table] if table else list(self.buffers)):
            buf = self.buffers[name]
            if buf:
                batch = pa.Table.from_pylist(buf, schema=self.schemas[name])
                self.db.register("incoming_batch", batch)
                self.db.execute(f"insert into {name} select * from incoming_batch")
                self.db.unregister("incoming_batch")
                buf.clear()


def rows(db, sql):
    cursor = db.cursor().execute(sql)
    names = [c[0] for c in cursor.description]
    while batch := cursor.fetchmany(4096):
        for row in batch:
            yield dict(zip(names, row))
    cursor.close()
