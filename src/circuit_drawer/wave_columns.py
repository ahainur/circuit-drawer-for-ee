"""Bounded CSV ingestion for acceptance runs; large numeric records are backed by a temporary file."""
import math
import tempfile
from bisect import bisect_left
from collections.abc import Sequence

# Keep at most this many Python floats while decoding CSV (independent of its width).
BUFFER_VALUES = 512 * 1024


class MappedColumn(Sequence):
    """A mapped column with the few interpolated window endpoints of a private grading view."""
    def __init__(self, data, inserts=(), sign=1):
        self.data, self.inserts, self.sign = data, inserts, sign
        self.positions = tuple(pos for pos, _ in inserts)

    def __len__(self):
        return len(self.data) + len(self.inserts)

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(len(self))
            if step == 1:
                stop = max(start, stop)
                a, b = bisect_left(self.positions, start), bisect_left(self.positions, stop)
                entries = tuple((i - start, v) for i, v in self.inserts[a:b])
                return MappedColumn(self.data[start-a:stop-b], entries, self.sign)
            return [self[i] for i in range(start, stop, step)]
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        k = bisect_left(self.positions, index)
        if k < len(self.inserts) and self.positions[k] == index:
            return self.inserts[k][1] * self.sign
        return float(self.data[index - k]) * self.sign

    def inserted(self, index, value):
        entries = [(i if i < index else i + 1, v) for i, v in self.inserts]
        entries.insert(bisect_left(self.positions, index), (index, self.sign * value))
        return MappedColumn(self.data, tuple(entries), self.sign)

    def negated(self):
        return MappedColumn(self.data, self.inserts, -self.sign)


def columns(reader, header, selected):
    from .spec_run import SpecRunError
    if not selected:
        raise SpecRunError("波形需要非空、严格递增的时间轴")
    width = len(selected)
    chunk_rows = max(1, BUFFER_VALUES // width)
    cols = [[] for _ in selected]
    previous = -math.inf
    total = 0
    scratch = None
    try:
        for row in reader:
            if len(row) != len(header):
                raise SpecRunError("波形行的列数与表头不符")
            for col, j in zip(cols, selected):
                value = float(row[j])
                if not math.isfinite(value):
                    raise SpecRunError("波形含非有限数值")
                col.append(value)
            if cols[0][-1] <= previous:
                raise SpecRunError("波形需要非空、严格递增的时间轴")
            previous = cols[0][-1]
            total += 1
            if len(cols[0]) == chunk_rows:
                import numpy as np
                if scratch is None:
                    scratch = tempfile.TemporaryFile()
                scratch.write(np.asarray(cols).T.tobytes())
                cols = [[] for _ in selected]
        if total == 0:
            raise SpecRunError("波形需要非空、严格递增的时间轴")
        if scratch is None:
            return cols
        scratch.write(np.asarray(cols).T.tobytes())
        scratch.flush()
        mapped = np.memmap(scratch, dtype="=f8", mode="r", shape=(total, width))
        return [MappedColumn(mapped[:, i]) for i in range(width)]
    finally:
        if scratch is not None:
            scratch.close()
