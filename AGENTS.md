# artboard_printer

- `python3 artboard_print.py <zmx-session> <file>` paints an ANSI-coloured text
  file starting at the Artboard cursor. Use `--at X,Y` to set the origin.
- `python3 worm.py <zmx-session> [--speed 2]` starts a five-cell worm at the
  cursor. It follows straight runs of 5–12 cells and turns within the canvas.
  Occupied cells keep their glyphs and get inverted RGB colours while covered.
  Empty cells get light grey blocks that turn dark grey after the tail passes.

Both tools use only the Python standard library. Run the full suite with
`python3 -m unittest -q`.

## The target

The upstream Artboard page lives in `late-ssh/src/app/artboard/`. Its
`CONTEXT.md` documents the editor. [mpiorowski/late-sh](https://github.com/mpiorowski/late-sh)

Open the Artboard in active mode in a zmx session running `ssh late.sh`.
The 384 × 192 canvas stores one foreground colour per cell. The printer converts
an input blank with a background colour to a `█` in that colour.

## Terminal protocol

- Send bytes over stdin with `zmx send <session>` and read terminal snapshots
  with `zmx history <session> --vt`. The Info panel reports `Mode`, `Color`,
  and absolute `Cursor x,y` coordinates. The VT snapshot also includes rendered
  glyphs, SGR colours, and the native terminal cursor.
- `Ctrl+K` opens the colour picker. Six hex digits fill the field, Enter
  applies the colour, and Esc discards it.
- Bracketed paste (`ESC[200~…ESC[201~`) supports Unicode and arms a floating
  brush. The printer stamps with Ctrl+V, dismisses with Space, and advances by
  display width. The worm uses Enter to stamp and Esc to dismiss. With no
  brush armed, Enter moves down and Ctrl+V can stamp the primary swatch.
- Arrow keys move the cursor. Home and End jump to the canvas edges.

## Feedback and retries

- The board can drop keys and the Info panel can lag by about half a second.
  Verify both cursor coordinates after movement or painting. A dropped Ctrl+K
  can let Enter move down while the expected column still matches.
- The printer waits for the cursor to move off its previous reading and settle.
  It anchors each row at an absolute position and retries failed chunks from
  their starting coordinates. Exhausted retries signal a drawing error.
- The worm confirms the picker and selected colour before pasting, then
  samples the stamped glyph and colour. A paste preview can still report
  `active` in the Info panel. Its background style distinguishes it from
  the underlying glyph when the native cursor is visible.

## Shape of the code

- In `artboard_print.py`, `parse_art` turns SGR text into `Cell(ch, color, width)`
  objects, `row_ops` builds `Op(keys, advance)` batches, and `Board` handles
  cursor feedback. `build_steps` generates the keystroke stream for `--dry-run`.
  Use `--rows A,B-C` to redraw selected rows.
- In `worm.py`, `path` generates the initial body and subsequent head positions.
  `Screen` parses the VT snapshot and `WormBoard` handles sampling and stamping.
  When an overlay hides the native cursor, sampling uses the Artboard clipboard
  swatch, which may rotate unpinned swatches.
- `Worm` tracks original colours by glyph origin so a wide glyph stays inverted
  until both of its columns are clear of the body. It restores covered glyphs
  and leaves dark grey trails on Ctrl+C or SIGTERM. Restoration skips a glyph
  if its current appearance differs from the worm's paint.

## Working on the live board

The public canvas is shared. Check placement against `CANVAS` before drawing
and verify the result from a VT snapshot. Run the worm with the ownership
overlay, pickers, and existing brushes closed so it can sample the artwork.
Repainting existing glyphs can change their ownership attribution. Use a
mock board or an isolated zmx session for tests that stamp cells.
