from io import StringIO
import itertools
import random
import unittest
from unittest.mock import Mock, call, patch

from artboard_print import CANVAS, Cell
from worm import (
    LENGTH, LIGHT, MIN_RUN, TRAIL, Screen, Worm, WormBoard, negative, path, status_output,
)


class PathTests(unittest.TestCase):
    def test_runs_and_body_stay_on_the_board(self):
        rng = random.Random(18)
        edge = tuple(size - 1 for size in CANVAS)
        starts = [(0, 0), (edge[0], 0), (0, edge[1]), edge, (1, 2), (60, 60)]
        with patch("worm.random", rng):
            for start in starts:
                body, heads = path(start)
                self.assertEqual(len(body), LENGTH)
                self.assertEqual(body[0], start)
                directions = []
                previous = start
                for head in itertools.islice(heads, 1000):
                    self.assertTrue(all(0 <= p < size for p, size in zip(head, CANVAS)))
                    move = tuple(b - a for a, b in zip(previous, head))
                    self.assertEqual(sum(map(abs, move)), 1)
                    directions.append(move)
                    body = [head, *body[:-1]]
                    self.assertEqual(len(set(body)), LENGTH)
                    previous = head
                runs = [len(list(run)) for _, run in itertools.groupby(directions)]
                self.assertTrue(all(size >= 5 for size in runs[:-1]))


class ScreenTests(unittest.TestCase):
    def test_vt_cursor_and_rgb_after_a_wide_glyph_and_a_skip(self):
        raw = (
            "┌ Artboard ────────────────┐\r\n"
            "│界\x1b[2C\x1b[38;2;1;2;3m𜷞\x1b[0m │Mode active││\r\n"
            "│                       │Cursor 45,67││\r\n"
            "└──────────────────────────┘\x1b[2;6H"
        )
        screen = Screen.parse(raw)
        self.assertEqual((screen.cursor, screen.mode), ((45, 67), "active"))
        self.assertEqual(screen.at(screen.native_cursor), Cell("𜷞", (1, 2, 3), 1))

    def test_hidden_cursor_uses_color_preserving_clipboard_preview(self):
        raw = (
            "\x1b[?25l┌──┐\n"
            "│ ┌──────┐│\n"
            "│ │\x1b[38;2;11;22;33mA\x1b[m     ││\n"
            "│ │    CB││\n"
            "│ └──────┘│\n"
            "└─────────┘\x1b[2;2H"
        )
        screen = Screen.parse(raw)
        self.assertIsNone(screen.native_cursor)
        self.assertEqual(screen.clipboard(), Cell("A", (11, 22, 33), 1))

    def test_both_columns_resolve_to_one_wide_glyph(self):
        board = WormBoard("session", delay=0)
        glyph = Cell("界", (11, 33, 99), 2)
        board.sample = lambda pos: glyph if pos[0] in (5, 6, 7, 8) else None
        self.assertEqual(board.read((6, 9)), ((5, 9), glyph))
        self.assertEqual(board.read((7, 9)), ((7, 9), glyph))


class StatusTests(unittest.TestCase):
    def test_terminal_updates_the_second_line_in_place(self):
        stream = StringIO()
        with patch.object(stream, "isatty", return_value=True):
            with status_output(stream, manual=True, destructive=True) as report:
                report((12, 4), (1, 0))
                report((12, 3), (0, -1))
        self.assertEqual(stream.getvalue(),
                         "Mode  manual | destructive\nDirection  right | Head  12,4"
                         "\r\x1b[2KDirection  up | Head  12,3\n")

    def test_redirected_output_prints_the_final_status(self):
        stream = StringIO()
        with status_output(stream, manual=False, destructive=False) as report:
            report((12, 4), (1, 0))
            report((13, 4), (1, 0))
        self.assertEqual(stream.getvalue(), "Mode  auto | restore\nDirection  right | Head  13,4\n")


class WormTests(unittest.TestCase):
    def setUp(self):
        self.glyph = Cell("A", (25, 100, 175), 1)
        self.canvas = {(0, 0): self.glyph}
        self.board = Mock()
        self.board.sample.side_effect = self.canvas.get
        self.board.read.side_effect = lambda pos: (pos, self.canvas.get(pos))
        self.board.write.side_effect = self.canvas.__setitem__
        self.worm = Worm(self.board)

    def test_paints_five_cells_and_restores_the_tail(self):
        for x in range(LENGTH):
            self.worm.enter((x, 0))
        self.assertEqual(self.canvas[(0, 0)], Cell("A", (230, 155, 80), 1))
        self.assertEqual(self.canvas[(1, 0)], LIGHT)
        self.worm.step((5, 0))
        self.worm.step((6, 0))
        self.assertEqual(len(self.worm.body), LENGTH)
        self.assertEqual(self.canvas[(0, 0)], self.glyph)
        self.assertEqual(self.canvas[(1, 0)], TRAIL)
        self.assertEqual(self.canvas[(6, 0)], LIGHT)

    def test_wide_glyph_stays_inverted_until_both_segments_leave(self):
        glyph = Cell("界", (70, 50, 20), 2)
        self.canvas[(0, 0)] = glyph
        self.board.read.side_effect = lambda pos: (
            ((0, 0), self.canvas[(0, 0)]) if pos[0] < 2 else (pos, self.canvas.get(pos))
        )
        for x in range(LENGTH):
            self.worm.enter((x, 0))
        self.worm.step((5, 0))
        self.assertEqual(self.canvas[(0, 0)], negative(glyph))
        self.worm.step((6, 0))
        self.assertEqual(self.canvas[(0, 0)], glyph)

    def test_manual_worm_waits_at_an_edge_until_steered_into_the_canvas(self):
        edge = CANVAS[0] - 1
        start = (edge - 1, 0)
        body = [(start[0] - i, 0) for i in range(LENGTH)]
        steer = Mock(side_effect=[None, None, (0, -1), None, (0, 1), None])
        report = Mock()
        with patch("worm.initial_body", return_value=(body, (1, 0))):
            self.worm.run(start, (5, 6, 7), 0, lambda: steer.call_count == 6,
                          steer=steer, report=report)

        self.assertEqual(self.board.go.call_args_list, [call(start), call((edge, 0)), call((edge, 1))])
        self.assertEqual(steer.call_args_list, [call(0), *([call(0.1)] * 4), call(0)])
        self.assertEqual(report.call_args_list, [
            call(start, (1, 0)), call((edge, 0), (1, 0)), call((edge, 0), (0, -1)),
            call((edge, 0), (0, 1)), call((edge, 1), (0, 1)),
        ])
        self.board.set_paint.assert_called_once_with((edge, 1), (5, 6, 7))
        self.assertFalse(self.worm.originals)

    def test_auto_reports_initial_direction_and_turns(self):
        report = Mock()
        with (
            patch("worm.random.choice", side_effect=lambda choices: choices[0]),
            patch("worm.random.randint", return_value=MIN_RUN),
        ):
            self.worm.run((5, 5), (5, 6, 7), 0,
                          lambda: self.board.go.call_count == MIN_RUN + 2, report=report)

        self.assertEqual(report.call_args_list, [
            *(call((5 + i, 5), (1, 0)) for i in range(MIN_RUN + 1)),
            call((5 + MIN_RUN, 5), (0, 1)), call((5 + MIN_RUN, 6), (0, 1)),
        ])

    def test_destructive_mode_leaves_glyphs_inverted_after_steps_and_cleanup(self):
        self.canvas[(4, 0)] = self.glyph
        worm = Worm(self.board, destructive=True)
        body = [(x, 0) for x in range(LENGTH - 1, -1, -1)]
        with patch("worm.path", return_value=(body, iter([(5, 0), (6, 0)]))):
            worm.run((4, 0), (5, 6, 7), 0, lambda: False)

        inverted = negative(self.glyph)
        self.assertEqual(self.canvas, {
            (0, 0): inverted, (1, 0): TRAIL, (2, 0): TRAIL, (3, 0): TRAIL,
            (4, 0): inverted, (5, 0): TRAIL, (6, 0): TRAIL,
        })
        self.assertFalse(worm.originals)
        self.board.set_paint.assert_called_once_with((6, 0), (5, 6, 7))

    def test_cleanup_restores_art_and_preserves_a_concurrent_change(self):
        changed = Cell("B", (10, 20, 30), 1)

        def stop_after_startup():
            if len(self.worm.body) == LENGTH:
                self.canvas[(4, 0)] = changed
                return True
            return False

        with patch("worm.path", return_value=(
            [(x, 0) for x in range(LENGTH)], iter([(0, 1)]),
        )):
            self.worm.run((0, 0), (5, 6, 7), 0, stop_after_startup)
        self.assertEqual(self.canvas, {
            (0, 0): self.glyph, (1, 0): TRAIL, (2, 0): TRAIL, (3, 0): TRAIL, (4, 0): changed,
        })
        self.assertFalse(self.worm.originals)
        self.board.set_paint.assert_called_once_with((0, 0), (5, 6, 7))


if __name__ == "__main__":
    unittest.main()
