"""On-demand C99 kernel loader via stdlib ctypes with automatic pure-Python fallback.

Compiles `_fast_kernels.c` once per `(platform, machine, source_sha256)` into
`<repo>/.cache/` (which is gitignored and excluded from `ds81_research_sync.sh`,
so Mac arm64 and ds81 x86_64 each maintain their own native binary cleanly).

If no C compiler is present (e.g. slim Docker images), or `FAST_KERNELS=0` is
set in the environment, `load_kernels()` returns `None` and callers silently
fall back to their pure-Python implementations.
"""
import ctypes
import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import numpy as np

_ROOT = Path(__file__).resolve().parent
_C_SOURCE = _ROOT / "_fast_kernels.c"
_LIB: Optional[ctypes.CDLL] = None
_TRIED = False

_c_dbl_p = ctypes.POINTER(ctypes.c_double)
_c_i64_p = ctypes.POINTER(ctypes.c_int64)


def _find_compiler() -> Optional[str]:
    for cand in (os.environ.get("CC"), "cc", "gcc", "clang"):
        if cand:
            path = shutil.which(cand)
            if path:
                return path
    return None


def _cache_dir() -> Path:
    d = _ROOT / ".cache"
    try:
        d.mkdir(parents=True, exist_ok=True)
        if os.access(d, os.W_OK):
            return d
    except OSError:
        pass
    fallback = Path(tempfile.gettempdir()) / "deepseek-trading-kernels"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def _configure_signatures(lib: ctypes.CDLL) -> None:
    lib.compute_returns_with_stop_c.argtypes = [
        ctypes.c_int64,
        _c_dbl_p, _c_dbl_p, _c_dbl_p, _c_dbl_p, _c_dbl_p,
        ctypes.c_double,
        _c_dbl_p, _c_dbl_p,
    ]
    lib.compute_returns_with_stop_c.restype = None

    lib.eval_stop_net_gt_c.argtypes = [
        ctypes.c_int64,
        _c_dbl_p, _c_dbl_p, _c_dbl_p, _c_dbl_p, _c_dbl_p,
        ctypes.c_double,
        ctypes.c_int, ctypes.c_double, ctypes.c_double, _c_dbl_p, _c_dbl_p,
        ctypes.c_int, ctypes.c_double, _c_dbl_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_double, _c_dbl_p,
        ctypes.c_double, ctypes.c_double, _c_dbl_p,
        ctypes.c_double, ctypes.c_double,
        _c_dbl_p,
    ]
    lib.eval_stop_net_gt_c.restype = ctypes.c_double

    lib.mc_guarded_replay_step_c.argtypes = [
        ctypes.c_int64, _c_i64_p,
        _c_dbl_p, _c_dbl_p, _c_dbl_p, _c_dbl_p, _c_dbl_p,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_int, ctypes.c_int,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_int64, ctypes.c_double, ctypes.c_double,
        ctypes.c_int64, ctypes.c_double, ctypes.c_double,
        _c_dbl_p, _c_i64_p,
    ]
    lib.mc_guarded_replay_step_c.restype = ctypes.c_int

    lib.mc_guarded_batch_c.argtypes = [
        ctypes.c_int64, _c_dbl_p, _c_dbl_p, _c_dbl_p,
        ctypes.c_int64, _c_dbl_p,
        ctypes.c_int64, ctypes.c_int64,
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_int64, ctypes.c_double, ctypes.c_double,
        ctypes.c_double, ctypes.c_int64, ctypes.c_double, ctypes.c_double,
        ctypes.c_uint64,
        _c_i64_p, _c_i64_p, _c_dbl_p, _c_dbl_p, _c_dbl_p,
    ]
    lib.mc_guarded_batch_c.restype = None

    lib.mc_realsim_batch_c.argtypes = [
        ctypes.c_int64, _c_dbl_p,
        ctypes.c_int64, ctypes.c_int64, ctypes.c_int64,
        ctypes.c_double, ctypes.c_double, ctypes.c_double,
        ctypes.c_uint64,
        _c_i64_p, _c_i64_p, _c_dbl_p,
    ]
    lib.mc_realsim_batch_c.restype = None


def load_kernels() -> Optional[ctypes.CDLL]:
    """Return the loaded ctypes CDLL, compiling once if needed, or None."""
    global _LIB, _TRIED
    if os.environ.get("FAST_KERNELS", "1").lower() in ("0", "false", "off"):
        return None
    if _TRIED:
        return _LIB
    _TRIED = True

    if not _C_SOURCE.is_file():
        return None

    src_hash = hashlib.sha256(_C_SOURCE.read_bytes()).hexdigest()[:12]
    ext = ".dylib" if sys.platform == "darwin" else ".so"
    arch = platform.machine() or "unknown"
    target = _cache_dir() / f"fast_kernels_{sys.platform}_{arch}_{src_hash}{ext}"

    if not target.is_file():
        cc = _find_compiler()
        if not cc:
            return None
        tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}")
        cmd = [cc, "-O3", "-std=c99", "-fPIC", "-shared", str(_C_SOURCE), "-o", str(tmp), "-lm"]
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            if proc.returncode != 0 or not tmp.is_file():
                tmp.unlink(missing_ok=True)
                return None
            os.replace(tmp, target)
        except Exception:
            tmp.unlink(missing_ok=True)
            return None

    try:
        lib = ctypes.CDLL(str(target))
        _configure_signatures(lib)
        _LIB = lib
    except OSError:
        _LIB = None
    return _LIB


def compute_returns_with_stop_fast(
    s: np.ndarray,
    close: np.ndarray,
    low: np.ndarray,
    high: np.ndarray,
    atr: np.ndarray,
    stop_mult: float,
):
    """Run C ATR stop-loss loop; returns (out, held) arrays or None if unavailable."""
    lib = load_kernels()
    if lib is None:
        return None
    n = len(close)
    s_c = np.ascontiguousarray(s, dtype=np.float64)
    close_c = np.ascontiguousarray(close, dtype=np.float64)
    low_c = np.ascontiguousarray(low, dtype=np.float64)
    high_c = np.ascontiguousarray(high, dtype=np.float64)
    atr_c = np.ascontiguousarray(atr, dtype=np.float64)
    out = np.zeros(n, dtype=np.float64)
    held = np.zeros(n, dtype=np.float64)
    lib.compute_returns_with_stop_c(
        n,
        s_c.ctypes.data_as(_c_dbl_p),
        close_c.ctypes.data_as(_c_dbl_p),
        low_c.ctypes.data_as(_c_dbl_p),
        high_c.ctypes.data_as(_c_dbl_p),
        atr_c.ctypes.data_as(_c_dbl_p),
        float(stop_mult),
        out.ctypes.data_as(_c_dbl_p),
        held.ctypes.data_as(_c_dbl_p),
    )
    return out, held


def eval_stop_net_gt_fast(
    s_c: np.ndarray,
    close_c: np.ndarray,
    low_c: np.ndarray,
    high_c: np.ndarray,
    atr_c: np.ndarray,
    stop_mult: float,
    half_spread,
    full_spread,
    commission_pct,
    in_roll_flat: bool,
    rt,
    daily_swap: float,
    short_swap: float,
    gaps_c: Optional[np.ndarray],
    sortino_cap: float,
    net_buf: np.ndarray,
    bars_per_year: float = 252.0,
) -> Optional[float]:
    """Fused ATR stop + trading costs + GT-Score in one allocation-free C call.

    Populates `net_buf` (len n-1) in place and returns GT-Score, or None if C
    kernels are unavailable. All array inputs must be C-contiguous float64.
    """
    lib = load_kernels()
    if lib is None:
        return None
    n = len(close_c)
    if n < 3 or len(s_c) != n or len(net_buf) != n - 1:
        return None

    spread_is_arr = isinstance(half_spread, np.ndarray)
    comm_is_arr = isinstance(commission_pct, np.ndarray)
    rt_is_arr = in_roll_flat and isinstance(rt, np.ndarray)

    null_p = _c_dbl_p()
    return float(lib.eval_stop_net_gt_c(
        n,
        s_c.ctypes.data_as(_c_dbl_p),
        close_c.ctypes.data_as(_c_dbl_p),
        low_c.ctypes.data_as(_c_dbl_p),
        high_c.ctypes.data_as(_c_dbl_p),
        atr_c.ctypes.data_as(_c_dbl_p),
        float(stop_mult),
        1 if spread_is_arr else 0,
        0.0 if spread_is_arr else float(half_spread),
        0.0 if spread_is_arr else float(full_spread),
        half_spread.ctypes.data_as(_c_dbl_p) if spread_is_arr else null_p,
        full_spread.ctypes.data_as(_c_dbl_p) if spread_is_arr else null_p,
        1 if comm_is_arr else 0,
        0.0 if comm_is_arr else float(commission_pct),
        commission_pct.ctypes.data_as(_c_dbl_p) if comm_is_arr else null_p,
        1 if in_roll_flat else 0,
        1 if rt_is_arr else 0,
        (0.0 if (not in_roll_flat or rt_is_arr) else float(rt)),
        rt.ctypes.data_as(_c_dbl_p) if rt_is_arr else null_p,
        float(daily_swap),
        float(short_swap),
        gaps_c.ctypes.data_as(_c_dbl_p) if gaps_c is not None else null_p,
        float(sortino_cap),
        float(bars_per_year),
        net_buf.ctypes.data_as(_c_dbl_p),
    ))


_BOOTSTRAP_MAP = {"moving": 0, "circular": 1, "stationary": 2}
_TOTAL_MODE_MAP = {"underwater": 0, "static": 1, "step": 2}
_GUARD_MODE_MAP = {"none": 0, "perfect": 1, "slipped": 2, "leaky": 3}


def mc_guarded_batch_fast(
    returns: np.ndarray,
    targets,
    paths: int,
    block: int,
    bootstrap: str,
    total_mode: str,
    guard_mode: str,
    halt: float,
    slip: float,
    p_miss: float,
    post_halt_flat: int,
    daily: float,
    total: float,
    consistency: float,
    max_days: int,
    shock_p: float,
    shock_mult: float,
    seed: int,
    intraday: Optional[np.ndarray] = None,
    intraday_eq: Optional[np.ndarray] = None,
):
    """Run guarded multi-step MC batch in C. Returns dict or None if unavailable."""
    lib = load_kernels()
    if lib is None:
        return None
    ret_c = np.ascontiguousarray(returns, dtype=np.float64)
    intra_c = np.ascontiguousarray(intraday, dtype=np.float64) if intraday is not None else None
    intra_eq_c = (
        np.ascontiguousarray(intraday_eq, dtype=np.float64) if intraday_eq is not None
        else intra_c
    )
    tgt_c = np.ascontiguousarray(targets, dtype=np.float64)

    counts = np.zeros(4, dtype=np.int64)
    pass_days = np.empty(paths, dtype=np.int64)
    dds = np.empty(paths, dtype=np.float64)
    lows = np.empty(paths, dtype=np.float64)
    pfs = np.empty(paths, dtype=np.float64)

    lib.mc_guarded_batch_c(
        len(ret_c),
        ret_c.ctypes.data_as(_c_dbl_p),
        intra_c.ctypes.data_as(_c_dbl_p) if intra_c is not None else _c_dbl_p(),
        intra_eq_c.ctypes.data_as(_c_dbl_p) if intra_eq_c is not None else _c_dbl_p(),
        len(tgt_c),
        tgt_c.ctypes.data_as(_c_dbl_p),
        int(paths),
        int(block),
        _BOOTSTRAP_MAP.get(bootstrap, 0),
        _TOTAL_MODE_MAP[total_mode],
        _GUARD_MODE_MAP[guard_mode],
        float(halt),
        float(slip),
        float(p_miss),
        int(post_halt_flat),
        float(daily),
        float(total),
        float(consistency),
        int(max_days),
        float(shock_p),
        float(shock_mult),
        int(seed) & 0xFFFFFFFFFFFFFFFF,
        counts.ctypes.data_as(_c_i64_p),
        pass_days.ctypes.data_as(_c_i64_p),
        dds.ctypes.data_as(_c_dbl_p),
        lows.ctypes.data_as(_c_dbl_p),
        pfs.ctypes.data_as(_c_dbl_p),
    )
    return {
        "counts": {
            "pass": int(counts[0]),
            "daily": int(counts[1]),
            "total": int(counts[2]),
            "timeout": int(counts[3]),
        },
        "pass_days": pass_days[: int(counts[0])],
        "dds": dds,
        "lows": lows,
        "pfs": pfs[np.isfinite(pfs)],
    }


def mc_realsim_batch_fast(
    arr: np.ndarray,
    n_sim: int,
    horizon: int,
    block: int,
    daily: float,
    total: float,
    profit: float,
    seed: int,
):
    """Run single-step realsim MC cell in C. Returns dict or None if unavailable."""
    lib = load_kernels()
    if lib is None:
        return None
    arr_c = np.ascontiguousarray(arr, dtype=np.float64)
    counts = np.zeros(4, dtype=np.int64)
    pass_days = np.empty(n_sim, dtype=np.int64)
    ends = np.empty(n_sim, dtype=np.float64)

    lib.mc_realsim_batch_c(
        len(arr_c),
        arr_c.ctypes.data_as(_c_dbl_p),
        int(n_sim),
        int(horizon),
        int(block),
        float(daily),
        float(total),
        float(profit),
        int(seed) & 0xFFFFFFFFFFFFFFFF,
        counts.ctypes.data_as(_c_i64_p),
        pass_days.ctypes.data_as(_c_i64_p),
        ends.ctypes.data_as(_c_dbl_p),
    )
    return {
        "counts": {
            "pass": int(counts[0]),
            "daily": int(counts[1]),
            "total": int(counts[2]),
            "timeout": int(counts[3]),
        },
        "pass_days": pass_days[: int(counts[0])],
        "ends": ends,
    }
