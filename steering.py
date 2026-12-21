"""Hand-editable generation steering, loaded from steering.md.

WHY THIS EXISTS (2026-08-03). meta_review writes a prose directive into
thesis.md and the thesis model reads it, but prose CANNOT move instrument or
timeframe selection: both are decided in Python, in _build_batch_schedule,
before the model is ever called. Measured over 922 generations on 2026-08-03,
the live directive said "Focus on XAU_USD and NZD_USD" and XAU_USD came out the
SECOND-LOWEST of 31 instruments (26 gens against a 30 mean); it also said "avoid
H1/H4" while _TIMEFRAME_ROTATION forced them onto 40% of every batch. A feedback
loop whose instruction the scheduler structurally ignores is not a feedback
loop. Knobs the SCHEDULER obeys therefore live here; advice for the MODEL stays
in thesis.md.

FAIL-SOFT IS THE POINT. This runs unattended overnight, so every failure path
returns defaults and warns rather than raising: a missing file, an unreadable
file, a malformed YAML block, a bad type, an unknown timeframe. Generation
running on defaults is always better than generation not running.

NOT CACHED, deliberately: load() re-reads on every call so an edit takes effect
on the NEXT batch without restarting the loop. It is called once per batch, so
the read costs nothing.
"""
import json
import os
from pathlib import Path
from typing import Dict, List, Optional

STEERING_PATH = Path(__file__).parent / 'steering.md'

# Kept in sync with auto_research._VALID_TIMEFRAMES. Duplicated rather than
# imported to keep this module free of an auto_research import (auto_research
# imports THIS, and a cycle would be resolvable but pointless).
_VALID_TIMEFRAMES = {'M30', 'H1', 'H4', 'D', 'W'}

# Built-in fallbacks. These are the values used when steering.md is absent,
# empty or malformed, so they must stand alone as a sane configuration.
DEFAULT_TIMEFRAME_ROTATION = ['D', 'H4', 'D', 'D', 'D', 'H4', 'D', 'D', 'D', 'W']
DEFAULT_FOCUS_SLOT_EVERY = 10

# category bucket -> relative slot weight for the per-batch deal. Kept in sync
# with auto_research._EQUAL_BUCKETS by hand (same reason as _VALID_TIMEFRAMES:
# no auto_research import from here). All-equal weights reproduce the equal deal
# byte-for-byte. The baseline is 4, not 1, so a saturation divisor (up to 4x)
# can actually damp a category before the weight-1 floor clamps it back.
KNOWN_BUCKETS = ('academic', 'asset', 'event', 'macro', 'standard', 'pair',
                 'nnfx', 'gap', 'calendar', 'wild')
DEFAULT_BUCKET_WEIGHTS = {b: 4 for b in KNOWN_BUCKETS}
BUCKET_WEIGHTS_MODES = ('baseline', 'target')
DEFAULT_BUCKET_WEIGHTS_MODE = 'baseline'

# Written by meta_review.write_saturation() at the end of every batch. Read at
# CALL time so tests and .env take effect without a reimport. Missing file =>
# no damping, exactly the pre-saturation behaviour.
def _saturation_path() -> Path:
    return Path(os.getenv(
        'SATURATION_PATH',
        str(Path(__file__).parent / '.auto-research-logs' / 'saturation.json')))


class Steering:
    """Resolved, validated steering knobs. Always constructible."""

    __slots__ = ('focus_instruments', 'avoid_instruments',
                 'focus_slot_every', 'timeframe_rotation', 'bucket_weights',
                 'bucket_weights_mode', 'bucket_weights_raw', 'bucket_divisors',
                 'instrument_divisors')

    def __init__(self, focus_instruments=None, avoid_instruments=None,
                 focus_slot_every=DEFAULT_FOCUS_SLOT_EVERY,
                 timeframe_rotation=None, bucket_weights=None,
                 instrument_divisors=None,
                 bucket_weights_mode=DEFAULT_BUCKET_WEIGHTS_MODE):
        self.focus_instruments = list(focus_instruments or [])
        self.avoid_instruments = list(avoid_instruments or [])
        self.focus_slot_every = focus_slot_every
        self.timeframe_rotation = list(timeframe_rotation
                                       or DEFAULT_TIMEFRAME_ROTATION)
        self.bucket_weights_mode = bucket_weights_mode
        self.bucket_weights = dict(bucket_weights or DEFAULT_BUCKET_WEIGHTS)
        # Snapshot the hand-edited baseline and the saturation divisors so the
        # batch log can show raw -> divisor -> effective without guessing.
        self.bucket_weights_raw = dict(self.bucket_weights)
        self.bucket_divisors = {}
        # {INSTRUMENT: d} — keep 1-in-d normal rotation slots; empty == plain
        # round-robin. Written from the saturation file, never hand-edited.
        self.instrument_divisors = dict(instrument_divisors or {})

    def __repr__(self):
        return (f'Steering(focus={self.focus_instruments}, '
                f'avoid={self.avoid_instruments}, '
                f'every={self.focus_slot_every}, '
                f'tf={self.timeframe_rotation}, '
                f'weights={self.bucket_weights}, '
                f'mode={self.bucket_weights_mode}, '
                f'instrument_divisors={self.instrument_divisors})')


def _warn(msg: str) -> None:
    print(f'  [steering] {msg}', flush=True)


def _extract_yaml_block(text: str) -> Optional[str]:
    """Return the first ```yaml fenced block, or None.

    The fence must start a LINE. A naive text.find('```yaml') matches the same
    marker written inline in prose — which is not hypothetical: the first draft
    of steering.md described its own format in a sentence, so the extractor
    started mid-prose and every edit to the file was silently ignored (the load
    warned and fell back to defaults, so the file LOOKED fine and did nothing).

    Only the FIRST block is read, so examples further down can never become
    config.
    """
    lines = text.splitlines()
    start = None
    for idx, line in enumerate(lines):
        if start is None:
            if line.strip().lower() in ('```yaml', '```yml'):
                start = idx + 1
        elif line.strip().startswith('```'):
            return '\n'.join(lines[start:idx])
    return None   # no opening fence, or an unterminated one


def _clean_symbols(raw, field: str) -> List[str]:
    """Coerce a YAML list into a list of upper-case instrument symbols."""
    if raw is None:
        return []
    if isinstance(raw, str):          # tolerate `focus_instruments: XAU_USD`
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        _warn(f'{field} must be a list — ignoring it')
        return []
    out = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            _warn(f'{field}: dropping non-symbol entry {item!r}')
            continue
        out.append(item.strip().upper())
    return out


def _read_saturation() -> dict:
    """Read meta_review's saturation file. Fail-soft: any problem == no damping."""
    try:
        p = _saturation_path()
        if not p.exists():
            return {}
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _apply_saturation(s: Steering) -> Steering:
    """Apply saturation divisors to bucket/instrument weights (see docs above).

    `bucket_weights_mode` owns the bucket conflict:
      - 'baseline': hand weights are pre-saturation baselines; divide by the
        recent-pass divisor (historical behavior, floor 1).
      - 'target': hand weights are final effective weights; record divisors and
        the effective report, but never divide them. One owner per allocation.

    Instrument divisors still apply in both modes; they damp instruments, not
    bucket shares, and are logged by effective_weights(). Unknown names ignored.
    """
    sat = _read_saturation()
    s.bucket_weights_raw = dict(s.bucket_weights)
    s.bucket_divisors = {}
    for bucket, div in (sat.get('bucket_divisor') or {}).items():
        if bucket not in s.bucket_weights:
            continue
        try:
            div = max(1, int(round(float(div))))
        except (TypeError, ValueError):
            continue
        s.bucket_divisors[bucket] = div
        if s.bucket_weights_mode == 'target':
            continue
        s.bucket_weights[bucket] = max(1, int(round(s.bucket_weights[bucket] / div)))
    for inst, div in (sat.get('instrument_divisor') or {}).items():
        if not isinstance(inst, str):
            continue
        try:
            s.instrument_divisors[inst.strip().upper()] = max(1, int(round(float(div))))
        except (TypeError, ValueError):
            continue
    return s

def load(path: Path = None) -> Steering:
    """Read steering.md and return validated knobs. Never raises."""
    path = path or STEERING_PATH
    try:
        if not path.exists():
            return _apply_saturation(Steering())
        block = _extract_yaml_block(path.read_text())
        if block is None:
            _warn(f'{path.name} has no ```yaml block — using defaults')
            return _apply_saturation(Steering())
        import yaml
        data = yaml.safe_load(block)
        if data is None:
            return _apply_saturation(Steering())
        if not isinstance(data, dict):
            _warn(f'{path.name} yaml block is not a mapping — using defaults')
            return _apply_saturation(Steering())
    except Exception as e:
        # Covers a missing pyyaml, unreadable file and malformed yaml alike.
        _warn(f'could not read {getattr(path, "name", path)} ({e}) — using defaults')
        return _apply_saturation(Steering())

    focus = _clean_symbols(data.get('focus_instruments'), 'focus_instruments')
    avoid = _clean_symbols(data.get('avoid_instruments'), 'avoid_instruments')

    # AVOID WINS over focus. An instrument in both is a contradiction, and
    # honouring focus would over-sample something the user asked to remove —
    # the risk-increasing reading of an ambiguous config, which is the one to
    # refuse.
    both = [i for i in focus if i in avoid]
    if both:
        _warn(f'{both} listed in BOTH focus and avoid — avoid wins')
        focus = [i for i in focus if i not in avoid]

    every = data.get('focus_slot_every', DEFAULT_FOCUS_SLOT_EVERY)
    # bool is an int subclass; exclude it so `focus_slot_every: true` is caught.
    if isinstance(every, bool) or not isinstance(every, int) or every < 1:
        _warn(f'focus_slot_every must be an integer >= 1 (got {every!r}) — '
              f'using {DEFAULT_FOCUS_SLOT_EVERY}')
        every = DEFAULT_FOCUS_SLOT_EVERY

    rotation = data.get('timeframe_rotation')
    if rotation is None:
        rotation = list(DEFAULT_TIMEFRAME_ROTATION)
    else:
        if isinstance(rotation, str):
            rotation = [rotation]
        if not isinstance(rotation, (list, tuple)):
            _warn('timeframe_rotation must be a list — using the default')
            rotation = list(DEFAULT_TIMEFRAME_ROTATION)
        else:
            cleaned = []
            for tf in rotation:
                tf_u = str(tf).strip().upper()
                if tf_u in _VALID_TIMEFRAMES:
                    cleaned.append(tf_u)
                else:
                    _warn(f'dropping unknown timeframe {tf!r} '
                          f'(valid: {sorted(_VALID_TIMEFRAMES)})')
            if not cleaned:
                _warn('timeframe_rotation has no valid entries — using the default')
                cleaned = list(DEFAULT_TIMEFRAME_ROTATION)
            rotation = cleaned

    weights = _clean_bucket_weights(data.get('bucket_weights'))
    mode = data.get('bucket_weights_mode', DEFAULT_BUCKET_WEIGHTS_MODE)
    if isinstance(mode, str):
        mode = mode.strip().lower()
    if mode not in BUCKET_WEIGHTS_MODES:
        _warn(f'bucket_weights_mode={mode!r} is not one of '
              f'{BUCKET_WEIGHTS_MODES} — using {DEFAULT_BUCKET_WEIGHTS_MODE!r}')
        mode = DEFAULT_BUCKET_WEIGHTS_MODE

    return _apply_saturation(Steering(
        focus_instruments=focus, avoid_instruments=avoid,
        focus_slot_every=every, timeframe_rotation=rotation,
        bucket_weights=weights, bucket_weights_mode=mode))


def effective_weights(s: Steering = None, path: Path = None) -> Dict[str, Dict[str, int]]:
    """{bucket: {raw, divisor, effective}} — the allocation actually used.

    `s.bucket_weights` remains the effective dict consumed by the scheduler (and
    by tests); this helper only makes the raw/divisor/effective arithmetic
    inspectable for the per-batch log and A/B diagnostics.
    """
    if s is None:
        s = load(path)
    raw = getattr(s, 'bucket_weights_raw', s.bucket_weights)
    divs = getattr(s, 'bucket_divisors', {})
    return {
        b: {
            'raw': int(raw.get(b, DEFAULT_BUCKET_WEIGHTS.get(b, 4))),
            'divisor': int(divs.get(b, 1)),
            'effective': int(s.bucket_weights.get(b, 1)),
        }
        for b in KNOWN_BUCKETS
    }

def _clean_bucket_weights(raw) -> Dict[str, int]:
    """Coerce `bucket_weights` into {bucket: int weight >= 1}.

    Relative weights, not slot counts: the scheduler apportions the batch by
    largest remainder over their sum. Fail-soft in the same spirit as the other
    knobs — an unknown bucket name or a bad number is dropped with a warning and
    the remaining weights apply, so a typo costs share, never the batch.

    EVERY known bucket is kept with weight >= 1 even when the user omits it, and
    a weight of 0 is raised to 1. That is deliberate: a bucket at zero slots
    stops producing the per-family pass RATE that the equal deal exists to
    measure (auto_research._EQUAL_BUCKETS comment), so dropping one silently
    would destroy the evidence needed to justify dropping it.
    """
    out = dict(DEFAULT_BUCKET_WEIGHTS)
    if raw is None:
        return out
    if not isinstance(raw, dict):
        _warn('bucket_weights must be a mapping — using the equal deal')
        return out
    for key, val in raw.items():
        name = str(key).strip().lower()
        if name not in KNOWN_BUCKETS:
            _warn(f'bucket_weights: unknown bucket {key!r} — ignored')
            continue
        # bool is an int subclass; exclude it so `true` cannot mean weight 1.
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            _warn(f'bucket_weights[{name}]: {val!r} is not a number — ignored')
            continue
        if val < 1:
            _warn(f'bucket_weights[{name}]: {val!r} < 1 — raised to 1 so the '
                  f'family keeps being measured')
            val = 1
        out[name] = int(val)
    return out
