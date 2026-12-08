# The replay demo

A static page: three files and a recording. No build step, no dependencies, no framework.

- `index.html`, `styles.css`, `app.js`: the page.
- `data/session.json`: 19 seconds of frames recorded from the simulator by
  `python -m rigcan.record`, plus the samples and events the page draws.

The page decodes the frames using the signal layout in `can/motor_rig.dbc` and drives the
gauge, the PLC state machine, both watchdog bars and the event log from what those frames
say. Change the recording and the page changes. Nothing is hand-animated.

## Run it locally

```bash
python -m http.server 8899 --directory demo
```

Then open <http://127.0.0.1:8899/>. Opening `index.html` directly from the filesystem does
not work: the page fetches `data/session.json`, and browsers block that over `file://`.

## Regenerate the recording

```bash
PYTHONPATH=src python -m rigcan.record
```

`tests/test_record.py` checks that the committed recording still parses, still references
only messages that exist in the DBC, and still contains the latching stop and the command
timeout the page is meant to show.

## Live

Published from this folder by `.github/workflows/pages.yml` to
[dwijjoshi14.github.io/plc-can-motor-rig](https://dwijjoshi14.github.io/plc-can-motor-rig/).
