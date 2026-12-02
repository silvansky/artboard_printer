#!/usr/bin/env python3
"""Move a five-cell worm around the late.sh artboard in a zmx session."""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import math
import os
import random
import re
from select import select
import signal
import subprocess
import sys
import termios
import time
import tty
from typing import TextIO
import unicodedata

from artboard_print import (
    BLOCK, CANVAS, CTRL_K, DOWN, ENTER, ESC, LEFT, RIGHT, UP,
    Board, Cell, Color, Pos, apply_sgr, chunks, display_width, paste_keys,
)

LENGTH = 5
MIN_RUN = 5
MAX_RUN = 12
LIGHT = Cell(BLOCK, (192, 192, 192), 1)
TRAIL = Cell(BLOCK, (80, 80, 80), 1)
DIRECTION_NAMES = {(1, 0): "right", (-1, 0): "left", (0, 1): "down", (0, -1): "up"}
DIRECTIONS = tuple(DIRECTION_NAMES)
ARROW = re.compile(rb"\x1b(?:\[|O)([ABCD])")
ARROW_DIRECTIONS = {b"A": (0, -1), b"B": (0, 1), b"C": (1, 0), b"D": (-1, 0)}
OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
CSI = re.compile(r"\x1b\[([0-?]*)[ -/]*([@-~])")
SWATCH_TOP = re.compile(r"┌─{6}(?:┬─{6})*┐│$")


class FeedbackTimeout(RuntimeError):
    """The Artboard did not confirm an input before the deadline."""


def offset(pos: Pos, direction: Pos, steps: int = 1) -> Pos:
    return pos[0] + direction[0] * steps, pos[1] + direction[1] * steps


def clearance(pos: Pos, direction: Pos) -> int:
    x, y = pos
    dx, dy = direction
    if dx:
        return CANVAS[0] - 1 - x if dx > 0 else x
    return CANVAS[1] - 1 - y if dy > 0 else y


def initial_body(start: Pos) -> tuple[list[Pos], Pos]:
    """Return the starting body, head first, and its direction of travel."""
    direction = random.choice([d for d in DIRECTIONS if clearance(start, d) >= MIN_RUN])
    backwards = (-direction[0], -direction[1])
    tail = backwards
    if clearance(start, tail) < LENGTH - 1:
        tail = random.choice([
            d for d in DIRECTIONS
            if d != direction and clearance(start, d) >= LENGTH - 1
        ])
    return [offset(start, tail, steps) for steps in range(LENGTH)], direction


def path(
    start: Pos, *, on_turn: Callable[[Pos], None] | None = None,
) -> tuple[list[Pos], Iterator[Pos]]:
    """Return the starting body, head first, and an iterator of new heads."""
    body, direction = initial_body(start)
    if on_turn is not None:
        on_turn(direction)

    def heads():
        head, heading = start, direction
        while True:
            run = random.randint(MIN_RUN, min(MAX_RUN, clearance(head, heading)))
            for _ in range(run):
                head = offset(head, heading)
                yield head
            heading = random.choice([
                d for d in DIRECTIONS
                if d[0] * heading[0] + d[1] * heading[1] == 0
                and clearance(head, d) >= MIN_RUN
            ])
            if on_turn is not None:
                on_turn(heading)

    return body, heads()


def paced_heads(heads: Iterator[Pos], interval: float,
                stopping: Callable[[], bool]) -> Iterator[Pos]:
    while not stopping():
        pos = next(heads, None)
        if pos is None:
            return
        deadline = time.monotonic() + interval
        while not stopping() and (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(remaining, 0.1))
        if stopping():
            return
        yield pos


def manual_heads(head: Pos, direction: Pos, interval: float,
                 stopping: Callable[[], bool],
                 steer: Callable[[float], Pos | None],
                 on_turn: Callable[[Pos], None]) -> Iterator[Pos]:
    deadline = time.monotonic() + interval
    while not stopping():
        remaining = max(0, deadline - time.monotonic())
        timeout = min(remaining, 0.1) if clearance(head, direction) else 0.1
        turn = steer(timeout)
        if turn is not None and turn != direction:
            direction = turn
            on_turn(direction)
        if not stopping() and time.monotonic() >= deadline and clearance(head, direction):
            head = offset(head, direction)
            yield head
            deadline = time.monotonic() + interval


@contextmanager
def arrow_keys(fd: int) -> Iterator[Callable[[float], Pos | None]]:
    settings = termios.tcgetattr(fd)
    pending = b""

    def steer(timeout: float) -> Pos | None:
        nonlocal pending
        if not select([fd], [], [], timeout)[0]:
            return None
        data = os.read(fd, 4096)
        if not data:
            raise RuntimeError("the manual control terminal was closed")
        data = pending + data
        direction = None
        for match in ARROW.finditer(data):
            direction = ARROW_DIRECTIONS[match[1]]
        if data.endswith((b"\x1b[", b"\x1bO")):
            pending = data[-2:]
        elif data.endswith(b"\x1b"):
            pending = data[-1:]
        else:
            pending = b""
        return direction

    try:
        tty.setcbreak(fd, termios.TCSANOW)
        yield steer
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, settings)


@contextmanager
def status_output(
    stream: TextIO, *, manual: bool, destructive: bool,
) -> Iterator[Callable[[Pos, Pos], None]]:
    steering = "manual" if manual else "auto"
    painting = "destructive" if destructive else "restore"
    mode_line = f"Mode  {steering} | {painting}"
    live = stream.isatty()
    last_line = None

    def report(head: Pos, direction: Pos) -> None:
        nonlocal last_line
        line = f"Direction  {DIRECTION_NAMES[direction]} | Head  {head[0]},{head[1]}"
        if live:
            prefix = f"{mode_line}\n" if last_line is None else "\r\x1b[2K"
            stream.write(prefix + line)
            stream.flush()
        last_line = line

    try:
        yield report
    finally:
        if last_line is not None:
            print("" if live else f"{mode_line}\n{last_line}", file=stream, flush=True)


@dataclass(frozen=True)
class Screen:
    """The cells and editor state in one zmx VT snapshot."""

    rows: list[list[Cell | None]]
    cursor: Pos | None
    mode: str | None
    paint: Color | None
    native_cursor: Pos | None
    picker_open: bool
    backgrounds: set[Pos]

    @property
    def preview_visible(self) -> bool:
        return self.native_cursor in self.backgrounds

    @property
    def ready(self) -> bool:
        return (self.mode == "active" and self.cursor is not None
                and not self.picker_open and not self.preview_visible)

    @classmethod
    def parse(cls, raw: str) -> Screen:
        rows: list[list[Cell | None]] = [[]]
        fg = bg = None
        backgrounds = set()
        visible = True
        native = None
        end = 0

        def append(fragment):
            for ch in fragment:
                if ch == "\n":
                    rows.append([])
                elif ch >= " " and unicodedata.category(ch) not in ("Mn", "Me", "Cf"):
                    # Older Python Unicode tables report all unassigned code
                    # points as fullwidth, including newer narrow glyphs.
                    width = 1 if unicodedata.category(ch) == "Cn" else display_width(ch)
                    if bg is not None:
                        backgrounds.add((len(rows[-1]), len(rows) - 1))
                    rows[-1].append(Cell(ch, fg, width))
                    rows[-1].extend([None] * (width - 1))

        raw = OSC.sub("", raw)
        for match in CSI.finditer(raw):
            append(raw[end:match.start()])
            params, command = match.groups()
            if command == "m" and ":" not in params:
                fg, bg = apply_sgr(params, fg, bg)
            elif command == "C":
                rows[-1].extend([Cell(" ", None, 1)] * int(params or "1"))
            elif command in ("H", "f"):
                y, x = (int(value or "1") for value in (params + ";").split(";")[:2])
                native = (x - 1, y - 1)
            elif params == "?25" and command in ("h", "l"):
                visible = command == "h"
            end = match.end()
        append(raw[end:])

        mode = cursor = paint = None
        picker_open = False
        for row in rows:
            line = cls.text(row)
            if "┌ Paint color ─" in line:
                picker_open = True
            # Info is right-aligned against the outer frame. Canvas text is
            # free-form, so a plain search for "Cursor" can match artwork.
            info = re.search(r"│(Mode|Cursor|Color)\s+(.*?)\s*││$", line)
            if info is None:
                continue
            label, value = info.groups()
            if label == "Mode":
                mode = value
            elif label == "Cursor" and re.fullmatch(r"\d+,\d+", value):
                cursor = tuple(map(int, value.split(",")))
            elif label == "Color" and re.fullmatch(r"#[\da-fA-F]{6}", value):
                paint = tuple(bytes.fromhex(value[1:]))
        return cls(rows, cursor, mode, paint, native if visible else None,
                   picker_open, backgrounds)

    @staticmethod
    def text(row: list[Cell | None]) -> str:
        return "".join(cell.ch if cell else " " for cell in row)

    def at(self, pos: Pos) -> Cell:
        x, y = pos
        if 0 < y < len(self.rows) - 1 and 0 < x < len(self.rows[y]) - 1:
            cell = self.rows[y][x]
            if cell is not None and (cell.ch == " " or cell.color is not None):
                return cell
        raise RuntimeError(f"could not read artboard glyph at terminal position {pos}")

    def clipboard(self) -> Cell:
        for y in range(len(self.rows) - 4, 0, -1):
            match = SWATCH_TOP.search(self.text(self.rows[y]))
            if match:
                x = match.start()
                if self.text(self.rows[y + 2][x + 5:x + 7]) == "CB":
                    return self.at((x + 1, y + 1))
        raise RuntimeError("could not read the Artboard clipboard swatch")


class WormBoard(Board):
    def snapshot(self) -> Screen:
        raw = subprocess.run(
            ["zmx", "history", self.session, "--vt"], capture_output=True, check=True,
        ).stdout.decode("utf-8")
        return Screen.parse(raw)

    def wait_for(self, condition: Callable[[Screen], bool], message: str) -> Screen:
        deadline = time.monotonic() + 4
        while True:
            frame = self.snapshot()
            if condition(frame):
                return frame
            if time.monotonic() >= deadline:
                raise FeedbackTimeout(message)
            time.sleep(0.10)

    def go(self, target: Pos) -> Screen:
        frame = self.editing_frame()
        for _ in range(6):
            if frame.cursor == target:
                return frame
            dx, dy = target[0] - frame.cursor[0], target[1] - frame.cursor[1]
            keys = (RIGHT if dx > 0 else LEFT) * abs(dx) + (DOWN if dy > 0 else UP) * abs(dy)
            for batch in chunks(keys, 60):
                self.send(batch)
                time.sleep(self.delay)
            # Give a partial move time to settle before calculating a correction.
            try:
                return self.wait_for(lambda s: s.ready and s.cursor == target,
                                     f"cursor did not reach {target}")
            except FeedbackTimeout:
                frame = self.editing_frame()
        if frame.cursor == target:
            return frame
        raise RuntimeError(f"could not move cursor to {target}; reached {frame.cursor}")

    def editing_frame(self, *, hidden_brush_at: Pos | None = None) -> Screen:
        """Return a frame ready for editing, recovering from a previous input if needed."""
        message = "could not return the Artboard to active mode"

        def recoverable(frame: Screen) -> bool:
            return (frame.picker_open or frame.mode == "swatch"
                    or (frame.cursor is not None and frame.mode in ("active", "view")))

        frame = self.wait_for(recoverable, message)
        if frame.ready and frame.cursor == hidden_brush_at and frame.native_cursor is None:
            self.send(ESC)
            time.sleep(self.settle)
            frame = self.wait_for(recoverable, message)

        for _ in range(3):
            if frame.ready:
                return frame
            # A dropped paste can leave Escape to exit edit mode. Confirm
            # view mode before sending Enter, which moves down in active mode.
            self.send(ENTER if frame.mode == "view" and not frame.picker_open else ESC)
            try:
                return self.wait_for(lambda s: s.ready, message)
            except FeedbackTimeout:
                frame = self.wait_for(recoverable, message)
        if frame.ready:
            return frame
        raise FeedbackTimeout(message)

    def sample(self, pos: Pos) -> Cell | None:
        message = f"could not arm the clipboard brush at {pos}"
        for attempt in range(3):
            frame = self.go(pos)
            if frame.native_cursor is not None:
                cell = frame.at(frame.native_cursor)
                break
            # Panels can hide the native cursor and the underlying glyph.
            # Copy the cell into the Artboard's own color-preserving swatch.
            hidden_brush_at = None
            try:
                self.send("\x03")
                frame = self.wait_for(lambda s: s.mode == "swatch" and s.cursor == pos, message)
                cell = frame.clipboard()
                break
            except FeedbackTimeout:
                # A floating paste hidden by a panel can swallow Ctrl+C.
                # Clear it before trying the copy again.
                hidden_brush_at = pos
                if attempt == 2:
                    raise
            finally:
                self.editing_frame(hidden_brush_at=hidden_brush_at)
        return cell if cell.ch != " " else None

    def read(self, pos: Pos) -> tuple[Pos, Cell | None]:
        cell = self.sample(pos)
        if cell is None or cell.width == 1:
            return pos, cell
        # Both halves display the same glyph under the native cursor. A run
        # of matching wide cells is paired from its leftmost column.
        x, y = pos
        left = x
        while left > 0 and self.sample((left - 1, y)) == cell:
            left -= 1
        return (x - (x - left) % 2, y), cell

    def set_paint(self, pos: Pos, color: Color) -> None:
        message = f"could not set the paint color at {pos}"
        for attempt in range(3):
            frame = self.go(pos)
            if frame.paint == color:
                return
            try:
                self.send(CTRL_K)
                self.wait_for(lambda s: s.picker_open, "could not open the paint color picker")
                self.send("%02X%02X%02X" % color + ENTER)
                self.wait_for(lambda s: s.ready and s.cursor == pos and s.paint == color, message)
                return
            except FeedbackTimeout:
                if attempt == 2:
                    raise
            finally:
                self.editing_frame()

    def write(self, pos: Pos, cell: Cell) -> None:
        self.set_paint(pos, cell.color)
        # Give the editor time to arm the pasted brush and stamp it before
        # dismissing it. Enter only moves the cursor if the paste is dropped.
        try:
            self.send(paste_keys(cell.ch))
            time.sleep(self.delay)
            self.send(ENTER)
            time.sleep(self.delay)
            self.send(ESC)
            time.sleep(self.settle)
        finally:
            self.editing_frame()


def negative(cell: Cell | None) -> Cell:
    if cell is None:
        return LIGHT
    return Cell(cell.ch, tuple(255 - channel for channel in cell.color), cell.width)


class Worm:
    def __init__(self, board: WormBoard, *, destructive: bool = False):
        self.board = board
        self.destructive = destructive
        self.body: deque[tuple[Pos, Pos]] = deque()
        self.originals: dict[Pos, Cell | None] = {}

    def enter(self, pos: Pos) -> None:
        origin, cell = self.board.read(pos)
        self.body.append((pos, origin))
        if origin not in self.originals:
            self.originals[origin] = cell
            self.paint(origin, cell, negative(cell))

    def paint(self, pos: Pos, before: Cell | None, cell: Cell) -> None:
        for _ in range(3):
            self.board.write(pos, cell)
            # The editor can report active mode before the new glyph is visible.
            deadline = time.monotonic() + 1
            while True:
                actual = self.board.sample(pos)
                if actual == cell:
                    return
                if actual != before:
                    raise RuntimeError(f"artboard cell changed while painting at {pos}")
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.10)
        raise RuntimeError(f"could not verify the paint at {pos}; expected {cell!r}, saw {actual!r}")

    def restore(self, origin: Pos) -> None:
        original = self.originals[origin]
        painted = negative(original)
        if (original is None or not self.destructive) and self.board.sample(origin) == painted:
            self.paint(origin, painted, original or TRAIL)
        del self.originals[origin]

    def step(self, pos: Pos) -> None:
        _, tail = self.body.popleft()
        self.enter(pos)
        if all(origin != tail for _, origin in self.body):
            self.restore(tail)
        self.board.go(pos)

    def run(self, start: Pos, paint: Color | None, interval: float,
            stopping: Callable[[], bool], *,
            steer: Callable[[float], Pos | None] | None = None,
            report: Callable[[Pos, Pos], None] | None = None) -> None:
        head = start
        direction: Pos | None = None

        def face(heading: Pos) -> None:
            nonlocal direction
            direction = heading
            if report is not None:
                report(head, heading)

        if steer is None:
            body, heads = path(start, on_turn=face)
            heads = paced_heads(heads, interval, stopping)
        else:
            body, heading = initial_body(start)
            face(heading)
            heads = manual_heads(start, heading, interval, stopping, steer, face)
        try:
            for pos in body:
                if stopping():
                    return
                self.enter(pos)
            self.body.reverse()
            self.board.go(head)
            for pos in heads:
                self.step(pos)
                head = pos
                if report is not None and direction is not None:
                    report(head, direction)
        finally:
            run_error = sys.exc_info()[1]
            failures = []
            for origin in list(self.originals):
                try:
                    self.restore(origin)
                except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                    failures.append(str(error))
            if failures:
                cleanup_error = f"could not clean up the worm ({len(failures)} cells): "
                cleanup_error += ", ".join(dict.fromkeys(failures))
            else:
                try:
                    if paint is not None:
                        self.board.set_paint(head, paint)
                    else:
                        self.board.go(head)
                except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                    cleanup_error = f"could not restore the Artboard settings: {error}"
                else:
                    cleanup_error = None
            if cleanup_error is not None:
                if run_error is not None:
                    cleanup_error = f"{run_error}\n{cleanup_error}"
                raise RuntimeError(cleanup_error) from run_error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", help="zmx session running ssh late.sh in active Artboard mode")
    parser.add_argument("--speed", type=float, default=2.0,
                        help="steps per second before artboard feedback time (default: 2)")
    parser.add_argument("--destructive", action="store_true",
                        help="leave existing glyphs inverted as the worm moves on or stops")
    parser.add_argument("--manual", action="store_true",
                        help="steer with arrow keys and wait at canvas edges")
    args = parser.parse_args(argv)
    if not math.isfinite(args.speed) or args.speed <= 0:
        parser.error("--speed must be a positive, finite number")
    interval = 1 / args.speed
    if not math.isfinite(interval):
        parser.error("--speed is too small")
    if args.manual and not sys.stdin.isatty():
        parser.error("--manual requires an interactive terminal")
    board = WormBoard(args.session, delay=0.015)
    frame = board.snapshot()
    if not frame.ready:
        raise RuntimeError("open the Artboard in active mode with no picker or brush")
    if not (0 <= frame.cursor[0] < CANVAS[0] and 0 <= frame.cursor[1] < CANVAS[1]):
        raise RuntimeError(f"artboard cursor is out of bounds: {frame.cursor}")
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    previous_handlers = {
        signum: signal.signal(signum, stop)
        for signum in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        controls = arrow_keys(sys.stdin.fileno()) if args.manual else nullcontext()
        with controls as steer, status_output(
            sys.stdout, manual=args.manual, destructive=args.destructive,
        ) as report:
            Worm(board, destructive=args.destructive).run(
                frame.cursor, frame.paint, interval, lambda: stopping, steer=steer, report=report,
            )
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
    except (RuntimeError, OSError, subprocess.SubprocessError, UnicodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(1)
